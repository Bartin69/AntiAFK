from __future__ import annotations

import ctypes
import html
import json
import logging
import os
import random
import struct
import subprocess
import sys
import threading
import time
import zipfile
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Callable

from .config import (
    SPECIAL_KEY_NAMES,
    Config,
    discover_launcher_path,
    is_launcher_executable,
)
from .detection import (
    chevron_is_expanded,
    is_current_map_pattern,
    is_disconnected_screen_pattern,
    is_hospital_modal_pattern,
    is_pause_menu_pattern,
    is_phone_panel_pattern,
    is_shutdown_notice_pattern,
)
from .ocr import (
    OcrSnapshot,
    OcrUnavailable,
    PlayerVitals,
    find_text_center,
    parse_payday_snapshot,
    parse_vitals_bars_image,
    parse_vitals_snapshot,
    recognize_image,
)
from .paths import (
    CONFIG_PATH,
    CUSTOM_PROFILE_PATH,
    DIAGNOSTICS_DIR,
    LOG_PATH,
    PROJECT_DIR,
    TELEGRAM_BINDING_PATH,
)
from .profiles import UiProfile
from .spawn import SpawnTemplateStore, sample_signature
from .telegram import BotResult, TelegramController


APP_NAME = "Anti-AFK Universal"
GAME_PROCESS_EXECUTABLES = frozenset({"gta5.exe"})
TABLET_VIRTUAL_KEY = 0x2D  # Insert in the current Majestic key bindings.
NAMED_VIRTUAL_KEYS = {
    "BACKSPACE": 0x08,
    "TAB": 0x09,
    "ENTER": 0x0D,
    "SHIFT": 0x10,
    "CTRL": 0x11,
    "ALT": 0x12,
    "PAUSE": 0x13,
    "CAPSLOCK": 0x14,
    "ESCAPE": 0x1B,
    "SPACE": 0x20,
    "PAGEUP": 0x21,
    "PAGEDOWN": 0x22,
    "END": 0x23,
    "HOME": 0x24,
    "LEFT": 0x25,
    "UP": 0x26,
    "RIGHT": 0x27,
    "DOWN": 0x28,
    "PRINTSCREEN": 0x2C,
    "INSERT": 0x2D,
    "DELETE": 0x2E,
    "LWIN": 0x5B,
    "RWIN": 0x5C,
    "MENU": 0x5D,
    **{f"NUMPAD{number}": 0x60 + number for number in range(10)},
    "MULTIPLY": 0x6A,
    "ADD": 0x6B,
    "SUBTRACT": 0x6D,
    "DECIMAL": 0x6E,
    "DIVIDE": 0x6F,
    **{f"F{number}": 0x6F + number for number in range(1, 13)},
    "NUMLOCK": 0x90,
    "SCROLLLOCK": 0x91,
}
INVENTORY_KEY_CHOICES = (
    tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789") + SPECIAL_KEY_NAMES)
VK_W = 0x57
VK_A = 0x41
VK_S = 0x53
VK_C = 0x43
MOVEMENT_KEYS = (VK_W, VK_A, VK_S, VK_C)
EXTENDED_VIRTUAL_KEYS = frozenset({
    0x21, 0x22, 0x23, 0x24,  # PageUp, PageDown, End, Home
    0x25, 0x26, 0x27, 0x28,  # Left, Up, Right, Down
    0x2D, 0x2E,              # Insert, Delete
    0x2C,                    # PrintScreen
    0x5B, 0x5C, 0x5D,        # Windows keys and context menu
    0x90,                    # NumLock
    0x6F,                    # Numpad Divide
    0xA3, 0xA5,              # Right Ctrl, Right Alt
})
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_SCANCODE = 0x0008


def keyboard_input_flags(virtual_key: int, key_up: bool = False) -> int:
    flags = KEYEVENTF_SCANCODE
    if virtual_key in EXTENDED_VIRTUAL_KEYS:
        flags |= KEYEVENTF_EXTENDEDKEY
    if key_up:
        flags |= KEYEVENTF_KEYUP
    return flags


def virtual_key_from_name(name: str) -> int:
    """Convert a user-facing key name into a Windows virtual-key code."""
    normalized = name.strip().upper()
    if normalized in NAMED_VIRTUAL_KEYS:
        return NAMED_VIRTUAL_KEYS[normalized]
    if len(normalized) == 1 and normalized.isascii() and normalized.isalnum():
        return ord(normalized)
    raise ValueError(f"Неподдерживаемая клавиша: {name}")


def key_name_from_tk_event(keysym: str, char: str = "") -> str | None:
    """Normalize a Tk key event so Tab and other navigation keys are usable."""
    aliases = {
        "Tab": "TAB", "ISO_Left_Tab": "TAB", "space": "SPACE",
        "Return": "ENTER", "KP_Enter": "ENTER", "BackSpace": "BACKSPACE",
        "Shift_L": "SHIFT", "Shift_R": "SHIFT",
        "Control_L": "CTRL", "Control_R": "CTRL",
        "Alt_L": "ALT", "Alt_R": "ALT", "Meta_L": "ALT", "Meta_R": "ALT",
        "Caps_Lock": "CAPSLOCK", "Escape": "ESCAPE", "Pause": "PAUSE",
        "Prior": "PAGEUP", "Next": "PAGEDOWN", "End": "END", "Home": "HOME",
        "Left": "LEFT", "Up": "UP", "Right": "RIGHT", "Down": "DOWN",
        "Print": "PRINTSCREEN", "Insert": "INSERT", "Delete": "DELETE",
        "Super_L": "LWIN", "Super_R": "RWIN", "Menu": "MENU",
        "KP_Multiply": "MULTIPLY", "KP_Add": "ADD", "KP_Subtract": "SUBTRACT",
        "KP_Decimal": "DECIMAL", "KP_Divide": "DIVIDE",
        "Num_Lock": "NUMLOCK", "Scroll_Lock": "SCROLLLOCK",
    }
    if keysym in aliases:
        return aliases[keysym]
    if keysym.startswith("KP_") and keysym[3:].isdigit():
        number = int(keysym[3:])
        if 0 <= number <= 9:
            return f"NUMPAD{number}"
    normalized = keysym.upper()
    if normalized in NAMED_VIRTUAL_KEYS:
        return normalized
    for candidate in (keysym, char):
        if len(candidate) == 1 and candidate.isascii() and candidate.isalnum():
            return candidate.upper()
    return None


class HospitalSafetyStop(RuntimeError):
    """Raised after the hospital modal has triggered a safety stop."""


class EngineState(str, Enum):
    STOPPED = "остановлено"
    WAITING_LAUNCHER = "ожидание лаунчера"
    WAITING_GAME = "ожидание игры"
    LOADING = "загрузка"
    PRE_START = "стартовый экран"
    CHARACTER_SELECT = "выбор персонажа"
    SPAWN_SELECT = "выбор точки появления"
    MARKETPLACE = "маркетплейс"
    ACTIVE_CYCLE = "активный цикл"
    SLEEPING = "ожидание следующего цикла"
    SAFETY_STOP = "защитная остановка"
    ERROR = "ошибка"


def is_four_by_three(width: int, height: int, tolerance: float = 0.025) -> bool:
    return width > 0 and height > 0 and abs(width / height - 4 / 3) <= tolerance


def scale_point(x: int, y: int, width: int, height: int) -> tuple[int, int]:
    """Scale a point measured on the original 1920×1080 UI to a game client."""
    return round(x * width / 1920), round(y * height / 1080)


def format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    minutes, remaining_seconds = divmod(total, 60)
    if minutes:
        return f"{minutes} мин {remaining_seconds:02d} с"
    return f"{remaining_seconds} с"


def is_game_process_executable(value: str) -> bool:
    """Return whether a process path/name belongs to the GTA game client."""
    executable = value.strip().replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return executable in GAME_PROCESS_EXECUTABLES


if sys.platform == "win32":
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    SW_RESTORE = 9
    GWL_STYLE = -16
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    MONITOR_DEFAULTTONEAREST = 2
    INPUT_KEYBOARD = 1
    MAPVK_VK_TO_VSC = 0
    WM_MOUSEMOVE = 0x0200
    WM_LBUTTONDOWN = 0x0201
    WM_LBUTTONUP = 0x0202
    MK_LBUTTON = 0x0001

    VK_ESCAPE = 0x1B
    VK_F2 = 0x71
    VK_I = 0x49
    VK_F8 = 0x77
    VK_F9 = 0x78
    VK_F12 = 0x7B
    SRCCOPY = 0x00CC0020
    DIB_RGB_COLORS = 0
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_TERMINATE = 0x0001
    SYNCHRONIZE = 0x00100000

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT),
                    ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                    ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                    ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                    ("time", wintypes.DWORD),
                    ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong))]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD),
                    ("wParamH", wintypes.WORD)]

    class INPUT_UNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT),
                    ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", INPUT_UNION)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", BITMAPINFOHEADER),
            ("bmiColors", wintypes.DWORD * 3),
        ]

    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.SendMessageW.restype = wintypes.LPARAM
    gdi32.GetPixel.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.GetPixel.restype = wintypes.DWORD
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HANDLE
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi32.SelectObject.restype = wintypes.HANDLE
    gdi32.BitBlt.argtypes = [
        wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC, wintypes.HANDLE, wintypes.UINT, wintypes.UINT,
        ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wintypes.UINT]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD


@dataclass(frozen=True)
class WindowInfo:
    handle: int
    title: str
    width: int
    height: int
    left: int
    top: int
    borderless_fullscreen: bool


class WindowsController:
    def __init__(self, title_fragment: str):
        if sys.platform != "win32":
            raise RuntimeError("Программа работает только в Windows 10/11")
        self.title_fragment = title_fragment.casefold()
        self._pressed: set[int] = set()
        try:
            user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            user32.SetProcessDPIAware()

    def find_game(self) -> WindowInfo | None:
        # Majestic has changed the window caption more than once. Keep the
        # configurable title as the preferred match, then use the GTA process
        # owner as a stable fallback (the same strategy as the upstream app).
        return (self.find_window(self.title_fragment)
                or self.find_process_window(GAME_PROCESS_EXECUTABLES))

    def find_window(self, title_fragment: str) -> WindowInfo | None:
        wanted = title_fragment.casefold()

        return self._find_windows(
            lambda _hwnd, title: wanted in title.casefold())

    def find_process_window(
            self, executable_names: frozenset[str]) -> WindowInfo | None:
        wanted = {name.casefold() for name in executable_names}
        return self._find_windows(
            lambda hwnd, _title: self._window_process_executable(hwnd) in wanted,
            minimum_size=200,
        )

    def _find_windows(
            self,
            accepts: Callable[[int, str], bool],
            minimum_size: int = 1,
    ) -> WindowInfo | None:
        matches: list[WindowInfo] = []

        @EnumWindowsProc
        def visitor(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            buffer = ctypes.create_unicode_buffer(length + 1)
            if length > 0:
                user32.GetWindowTextW(hwnd, buffer, length + 1)
            title = buffer.value
            if not accepts(int(hwnd), title):
                return True
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            rect = RECT()
            if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
                return True
            width, height = rect.right - rect.left, rect.bottom - rect.top
            if width < minimum_size or height < minimum_size:
                return True
            origin = POINT(0, 0)
            user32.ClientToScreen(hwnd, ctypes.byref(origin))
            matches.append(WindowInfo(
                handle=int(hwnd), title=title, width=width, height=height,
                left=origin.x, top=origin.y,
                borderless_fullscreen=self._is_borderless_fullscreen(hwnd),
            ))
            return True

        user32.EnumWindows(visitor, 0)
        return max(matches, key=lambda item: item.width * item.height, default=None)

    @staticmethod
    def _window_process_executable(hwnd: int) -> str:
        process_id = wintypes.DWORD()
        if not user32.GetWindowThreadProcessId(
                hwnd, ctypes.byref(process_id)) or not process_id.value:
            return ""
        process = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, process_id.value)
        if not process:
            return ""
        try:
            capacity = wintypes.DWORD(32768)
            buffer = ctypes.create_unicode_buffer(capacity.value)
            if not kernel32.QueryFullProcessImageNameW(
                    process, 0, buffer, ctypes.byref(capacity)):
                return ""
            return buffer.value.replace("\\", "/").rsplit("/", 1)[-1].casefold()
        finally:
            kernel32.CloseHandle(process)

    def _is_borderless_fullscreen(self, hwnd: int) -> bool:
        window_rect = RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(window_rect)):
            return False
        monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        info = MONITORINFO(cbSize=ctypes.sizeof(MONITORINFO))
        if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            return False
        style = user32.GetWindowLongW(hwnd, GWL_STYLE)
        fills_monitor = all(abs(a - b) <= 2 for a, b in (
            (window_rect.left, info.rcMonitor.left),
            (window_rect.top, info.rcMonitor.top),
            (window_rect.right, info.rcMonitor.right),
            (window_rect.bottom, info.rcMonitor.bottom),
        ))
        return fills_monitor and not (style & (WS_CAPTION | WS_THICKFRAME))

    def focus(self, hwnd: int) -> bool:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)
        previous = user32.GetForegroundWindow()
        current_thread = kernel32.GetCurrentThreadId()
        target_thread = user32.GetWindowThreadProcessId(hwnd, None)
        attached = bool(target_thread and target_thread != current_thread)
        if attached:
            user32.AttachThreadInput(current_thread, target_thread, True)
        try:
            user32.BringWindowToTop(hwnd)
            return bool(user32.SetForegroundWindow(hwnd))
        finally:
            if attached:
                user32.AttachThreadInput(current_thread, target_thread, False)

    @staticmethod
    def foreground_window() -> int:
        return int(user32.GetForegroundWindow())

    @staticmethod
    def restore_window(hwnd: int) -> None:
        if hwnd and user32.IsWindow(hwnd):
            user32.SetForegroundWindow(hwnd)

    def key_down(self, virtual_key: int) -> None:
        self._send_key(virtual_key, key_up=False)
        self._pressed.add(virtual_key)

    def key_up(self, virtual_key: int) -> None:
        self._send_key(virtual_key, key_up=True)
        self._pressed.discard(virtual_key)

    def release_all(self) -> None:
        for virtual_key in tuple(self._pressed):
            self.key_up(virtual_key)

    @staticmethod
    def terminate_window_process(hwnd: int) -> None:
        """Terminate exactly the process that owns the supplied game window."""
        process_id = wintypes.DWORD()
        if not user32.GetWindowThreadProcessId(
                hwnd, ctypes.byref(process_id)) or not process_id.value:
            raise OSError("Не удалось определить процесс Majestic")
        process = kernel32.OpenProcess(
            PROCESS_TERMINATE | SYNCHRONIZE, False, process_id.value)
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel32.TerminateProcess(process, 0):
                raise ctypes.WinError(ctypes.get_last_error())
            kernel32.WaitForSingleObject(process, 5000)
        finally:
            kernel32.CloseHandle(process)

    def press(self, virtual_key: int, seconds: float = 0.1) -> None:
        self.key_down(virtual_key)
        try:
            time.sleep(seconds)
        finally:
            self.key_up(virtual_key)

    @staticmethod
    def background_click(hwnd: int, client_x: int, client_y: int) -> None:
        packed = (client_y << 16) | (client_x & 0xFFFF)
        user32.SendMessageW(hwnd, WM_MOUSEMOVE, 0, packed)
        time.sleep(0.15)
        user32.SendMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, packed)
        time.sleep(random.uniform(0.07, 0.15))
        user32.SendMessageW(hwnd, WM_LBUTTONUP, 0, packed)

    @staticmethod
    def click_client(hwnd: int, client_x: int, client_y: int) -> None:
        point = POINT(client_x, client_y)
        if not user32.ClientToScreen(hwnd, ctypes.byref(point)):
            raise ctypes.WinError(ctypes.get_last_error())
        user32.SetCursorPos(point.x, point.y)
        time.sleep(0.2)
        user32.mouse_event(0x0002, 0, 0, 0, None)
        time.sleep(0.1)
        user32.mouse_event(0x0004, 0, 0, 0, None)

    @staticmethod
    def pixel(screen_x: int, screen_y: int) -> tuple[int, int, int]:
        dc = user32.GetDC(0)
        if not dc:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            color = gdi32.GetPixel(dc, screen_x, screen_y)
            if color == 0xFFFFFFFF:
                raise ctypes.WinError(ctypes.get_last_error())
            return color & 0xFF, (color >> 8) & 0xFF, (color >> 16) & 0xFF
        finally:
            user32.ReleaseDC(0, dc)

    @staticmethod
    def capture_client(game: WindowInfo, path: Path) -> None:
        """Capture the game client into a dependency-free 32-bit BMP file."""
        if game.width <= 0 or game.height <= 0:
            raise ValueError("Невозможно снять окно с пустым размером")
        screen_dc = user32.GetDC(0)
        memory_dc = gdi32.CreateCompatibleDC(screen_dc) if screen_dc else 0
        bitmap = (
            gdi32.CreateCompatibleBitmap(screen_dc, game.width, game.height)
            if screen_dc else 0)
        previous = 0
        try:
            if not screen_dc or not memory_dc or not bitmap:
                raise ctypes.WinError(ctypes.get_last_error())
            previous = gdi32.SelectObject(memory_dc, bitmap)
            if not gdi32.BitBlt(
                    memory_dc, 0, 0, game.width, game.height,
                    screen_dc, game.left, game.top, SRCCOPY):
                raise ctypes.WinError(ctypes.get_last_error())
            image_size = game.width * game.height * 4
            pixels = ctypes.create_string_buffer(image_size)
            info = BITMAPINFO(BITMAPINFOHEADER(
                ctypes.sizeof(BITMAPINFOHEADER),
                game.width,
                -game.height,
                1,
                32,
                0,
                image_size,
                0,
                0,
                0,
                0,
            ))
            rows = gdi32.GetDIBits(
                memory_dc, bitmap, 0, game.height, pixels,
                ctypes.byref(info), DIB_RGB_COLORS)
            if rows != game.height:
                raise ctypes.WinError(ctypes.get_last_error())
            path.parent.mkdir(parents=True, exist_ok=True)
            file_header = struct.pack(
                "<2sIHHI", b"BM", 14 + 40 + image_size, 0, 0, 54)
            dib_header = struct.pack(
                "<IiiHHIIiiII", 40, game.width, -game.height,
                1, 32, 0, image_size, 0, 0, 0, 0)
            with path.open("wb") as output:
                output.write(file_header)
                output.write(dib_header)
                output.write(pixels.raw)
        finally:
            if previous and memory_dc:
                gdi32.SelectObject(memory_dc, previous)
            if bitmap:
                gdi32.DeleteObject(bitmap)
            if memory_dc:
                gdi32.DeleteDC(memory_dc)
            if screen_dc:
                user32.ReleaseDC(0, screen_dc)

    @staticmethod
    def _send_key(virtual_key: int, key_up: bool) -> None:
        scan_code = user32.MapVirtualKeyW(virtual_key, MAPVK_VK_TO_VSC)
        flags = keyboard_input_flags(virtual_key, key_up)
        keyboard = KEYBDINPUT(0, scan_code, flags, 0, None)
        event = INPUT(INPUT_KEYBOARD, INPUT_UNION(ki=keyboard))
        if user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT)) != 1:
            raise ctypes.WinError(ctypes.get_last_error())


class AntiAfkEngine:
    def __init__(self, config: Config, status: Callable[[str], None]):
        self.config = config
        self.status = status
        self.stop_event = threading.Event()
        self.controller = WindowsController(config.window_title)
        self.builtin_profile = UiProfile.majestic()
        self.profile = UiProfile.load(
            "" if config.ui_profile_mode == "builtin" else config.ui_profile_path)
        self.spawn_templates = SpawnTemplateStore(
            Path(config.spawn_template_path).expanduser())
        self.marketplace_ready = False
        self.marketplace_failure_streak = 0
        self.last_category = -1
        self.launcher_process_started = False
        self.launcher_login_sent = False
        self.force_cycle_event = threading.Event()
        self.force_payday_event = threading.Event()
        self.state = EngineState.STOPPED
        self.current_step = ""
        self.next_cycle_at: float | None = None
        self.last_error = ""
        self.unknown_since: float | None = None
        self.last_diagnostic_capture = 0.0
        self.latest_screenshot: Path | None = None
        self.next_payday_check_at = time.monotonic()
        self.last_payday_minutes: int | None = None
        self.payday_status = "проверка ещё не выполнялась"
        self.payday_ocr_disabled = False
        self.last_vitals = PlayerVitals()
        self.vitals_checked_at: float | None = None
        self.vitals_status = "ещё не проверялись"
        self.exit_application_requested = False

    def stop(self) -> None:
        self.stop_event.set()
        self.force_cycle_event.set()
        self.controller.release_all()

    def force_cycle(self) -> None:
        self.force_cycle_event.set()

    def request_payday_check(self) -> None:
        self.force_payday_event.set()
        # Wake the engine from its cycle countdown. The check itself runs in
        # the engine thread, so Telegram/UI commands cannot race Win32 input.
        self.force_cycle_event.set()

    def snapshot(self) -> str:
        message = f"Состояние: {self.state.value}"
        if self.state == EngineState.ACTIVE_CYCLE and self.current_step:
            message += f"\nШаг цикла: {self.current_step}"
        if self.state == EngineState.SLEEPING and self.next_cycle_at is not None:
            message += (
                "\nДо следующего цикла: "
                f"{format_duration(self.next_cycle_at - time.monotonic())}")
        if (self.config.payday_check_enabled
                or self.payday_status != "проверка ещё не выполнялась"):
            message += f"\nПроверка PayDay: {self.payday_status}"
        vitals = self.vitals_status
        if self.vitals_checked_at is not None:
            vitals += (
                f" ({format_duration(time.monotonic() - self.vitals_checked_at)} "
                "назад)")
        message += f"\nЗдоровье / еда / вода: {vitals}"
        if self.last_error:
            message += f"\nПоследняя ошибка: {self.last_error}"
        return message

    def telegram_snapshot(self) -> str:
        """Return a compact HTML dashboard for Telegram."""
        state_icons = {
            EngineState.STOPPED: "⚪️",
            EngineState.ACTIVE_CYCLE: "🟢",
            EngineState.SLEEPING: "🟢",
            EngineState.MARKETPLACE: "🟢",
            EngineState.SAFETY_STOP: "🔴",
            EngineState.ERROR: "🔴",
        }
        icon = state_icons.get(self.state, "🟡")
        lines = [
            "🛡 <b>AntiAFK · контроль</b>",
            "",
            f"{icon} <b>Состояние:</b> {html.escape(self.state.value)}",
        ]
        if self.state == EngineState.ACTIVE_CYCLE and self.current_step:
            lines.append(f"🔄 <b>Шаг:</b> {html.escape(self.current_step)}")
        if self.state == EngineState.SLEEPING and self.next_cycle_at is not None:
            remaining = format_duration(self.next_cycle_at - time.monotonic())
            lines.append(f"⏳ <b>Следующий цикл:</b> через {remaining}")
        if (self.config.payday_check_enabled
                or self.payday_status != "проверка ещё не выполнялась"):
            lines.append(
                f"💰 <b>PayDay:</b> {html.escape(self.payday_status)}")

        lines.append("")
        if self.last_vitals.complete:
            lines.extend((
                f"❤️ <b>Здоровье:</b> {self.last_vitals.health}",
                f"🍔 <b>Еда:</b> {self.last_vitals.food}",
                f"💧 <b>Вода:</b> {self.last_vitals.water}",
            ))
            if self.vitals_checked_at is not None:
                age = format_duration(
                    time.monotonic() - self.vitals_checked_at)
                lines.append(f"🕒 <i>Замер выполнен {age} назад</i>")
        else:
            lines.append(
                "❤️🍔💧 <b>Показатели:</b> "
                + html.escape(self.vitals_status))
        if self.last_error:
            lines.extend((
                "",
                f"⚠️ <b>Последняя ошибка:</b> {html.escape(self.last_error)}",
            ))
        return "\n".join(lines)

    def _set_state(self, state: EngineState, message: str) -> None:
        self.state = state
        self.status(message)

    def _set_cycle_step(self, step: str) -> None:
        self.next_cycle_at = None
        self.current_step = step
        self._set_state(EngineState.ACTIVE_CYCLE, f"Активный цикл: {step}")

    def run(self) -> None:
        self._set_state(EngineState.WAITING_GAME, "Ожидание окна игры")
        while not self.stop_event.is_set():
            game = self.controller.find_game()
            if game is None:
                self._start_or_drive_launcher()
                self.stop_event.wait(3)
                continue
            problem = self._validate_window(game)
            if problem:
                self.status(problem)
                self.stop_event.wait(3)
                continue
            try:
                if self._is_hospital_modal(game):
                    self._stop_for_hospital(game)
                    break
                if self._is_disconnected_screen(game):
                    self._stop_for_disconnect(game)
                    break
                if self._is_shutdown_notice(game):
                    # Closing this notification does not cancel the user's
                    # scheduled shutdown; it only removes the modal overlay.
                    self.unknown_since = None
                    self._set_state(
                        EngineState.LOADING,
                        "Обнаружено уведомление выключения Windows; закрываю "
                        "только окно, таймер не отменяю")
                    self._dismiss_shutdown_notice(game)
                    self.stop_event.wait(1)
                    continue
                if self._is_phone_panel_open(game):
                    self.unknown_since = None
                    self._set_state(
                        EngineState.LOADING,
                        "Обнаружен открытый телефон/чат; закрываю клавишей "
                        f"{self.config.phone_close_key.upper()}")
                    self._close_phone_panel(game)
                    self.stop_event.wait(1)
                    continue
                danger = self._matched_safety_probe(game)
                if danger:
                    self._stop_for_safety_probe(game, danger)
                    break
                if self._is_profile_color(game, "pre_start_probe", "pre_start"):
                    self._set_state(
                        EngineState.PRE_START,
                        "Продолжаю со стартового экрана")
                    self.controller.focus(game.handle)
                    self.controller.click_client(
                        game.handle,
                        *self.profile.point("screen_center", game.width, game.height))
                    self.stop_event.wait(3)
                    continue
                if (self.config.auto_login
                        and self._is_profile_color(
                            game, "character_select_probe", "character_select")):
                    self.state = EngineState.CHARACTER_SELECT
                    self._auto_login(game)
                    continue
                if self._is_pause_menu_open(game):
                    # Every pause tab is recoverable, never an unknown screen.
                    # Press Esc only while the map detector remains positive so
                    # we cannot toggle it open again when the HUD probe is weak.
                    self.unknown_since = None
                    self._set_state(
                        EngineState.LOADING,
                        "Обнаружено меню паузы; закрываю его")
                    if self._close_detected_pause_menu(game):
                        self.marketplace_ready = self._recover_marketplace(game)
                        if not self.marketplace_ready:
                            self._wait_for_restricted_interface()
                    self.stop_event.wait(1)
                    continue
                if not self._is_in_world(game) and not self._is_marketplace(game):
                    centers = self._find_spawn_centers(game)
                    if centers:
                        self.unknown_since = None
                        self.state = EngineState.SPAWN_SELECT
                        self._select_spawn_choice(game, centers)
                        continue
                    self._set_state(
                        EngineState.LOADING,
                        "Игра загружается или экран пока не распознан")
                    if self._handle_unknown_state(game):
                        break
                    self.stop_event.wait(2)
                    continue
                self.unknown_since = None
                if not self.marketplace_ready:
                    self.marketplace_ready = (
                        self._is_marketplace(game)
                        or self._recover_marketplace(game)
                    )
                    if not self.marketplace_ready:
                        self._wait_for_restricted_interface()
                        continue
                    self.marketplace_failure_streak = 0
                self.state = EngineState.MARKETPLACE
                self._perform_cycle(game)
            except HospitalSafetyStop:
                break
            except OSError as error:
                logging.exception("Ошибка Win32")
                self.last_error = str(error)
                self._set_state(EngineState.ERROR, f"Ошибка ввода: {error}")
                self.controller.release_all()
                self.stop_event.wait(3)
        if self.state not in (EngineState.ERROR, EngineState.SAFETY_STOP):
            self._set_state(EngineState.STOPPED, "Остановлено")

    def _matched_safety_probe(self, game: WindowInfo) -> str:
        for probe in self.config.safety_probes or []:
            point = probe["point"]
            color = probe["color"]
            assert isinstance(point, list) and isinstance(color, list)
            x, y = scale_point(
                int(point[0]), int(point[1]), game.width, game.height)
            actual = self.controller.pixel(game.left + x, game.top + y)
            tolerance = int(probe.get("tolerance", 25))
            expected = tuple(int(value) for value in color)
            if all(abs(value - target) <= tolerance
                   for value, target in zip(actual, expected)):
                return str(probe["label"])
        return ""

    def _stop_for_safety_probe(self, game: WindowInfo, label: str) -> None:
        DIAGNOSTICS_DIR.mkdir(exist_ok=True)
        screenshot = DIAGNOSTICS_DIR / (
            "safety-stop-" + time.strftime("%Y%m%d-%H%M%S") + ".bmp")
        try:
            self.controller.capture_client(game, screenshot)
            self.latest_screenshot = screenshot
        except (OSError, ValueError):
            logging.exception("Safety screenshot failed")
        self.last_error = f"Обнаружено защитное состояние: {label}"
        self._set_state(EngineState.ERROR, self.last_error)
        self.stop_event.set()

    def _handle_unknown_state(self, game: WindowInfo) -> bool:
        now = time.monotonic()
        if self.unknown_since is None:
            self.unknown_since = now
        if (now - self.last_diagnostic_capture
                >= self.config.diagnostic_capture_interval_seconds):
            self.last_diagnostic_capture = now
            stamp = time.strftime("%Y%m%d-%H%M%S")
            screenshot = DIAGNOSTICS_DIR / f"unknown-screen-{stamp}.bmp"
            try:
                self.controller.capture_client(game, screenshot)
                self.latest_screenshot = screenshot
                self._trim_diagnostic_screenshots()
                logging.warning("Unknown screen captured: %s", screenshot)
            except (OSError, ValueError) as error:
                logging.warning("Could not capture unknown screen: %s", error)
        elapsed = now - self.unknown_since
        if elapsed < self.config.unknown_state_timeout_seconds:
            return False
        self.last_error = (
            f"Экран не распознан {elapsed:.0f} секунд; автоматизация остановлена")
        self._set_state(EngineState.ERROR, self.last_error)
        self.stop_event.set()
        return True

    @staticmethod
    def _trim_diagnostic_screenshots() -> None:
        screenshots = sorted(
            DIAGNOSTICS_DIR.glob("unknown-screen-*.bmp"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for old in screenshots[5:]:
            old.unlink(missing_ok=True)

    def _start_or_drive_launcher(self) -> None:
        launcher = self.controller.find_window(self.config.launcher_title)
        if launcher is None:
            if not self.config.launcher_path:
                self._set_state(
                    EngineState.WAITING_GAME,
                    "Ожидание игры; launcher_path не задан")
                return
            if not self.launcher_process_started:
                path = Path(self.config.launcher_path).expanduser()
                if not path.is_file():
                    self.status(f"Лаунчер не найден: {path}")
                    return
                subprocess.Popen([str(path)], cwd=str(path.parent))
                self.launcher_process_started = True
                self._set_state(
                    EngineState.WAITING_LAUNCHER,
                    "Лаунчер запущен, ожидаю окно")
            return
        if self.launcher_login_sent:
            return
        self.status("Выполняю вход через лаунчер")
        if not self.controller.focus(launcher.handle) or self.stop_event.wait(5):
            return
        self.controller.click_client(
            launcher.handle,
            *self.profile.launcher_point(
                "project", launcher.width, launcher.height),
        )
        if self.stop_event.wait(2):
            return
        self.controller.click_client(
            launcher.handle,
            *self.profile.launcher_point(
                "login", launcher.width, launcher.height),
        )
        self.launcher_login_sent = True
        self.status("Команда входа отправлена, ожидаю GTA")

    def _validate_window(self, game: WindowInfo) -> str | None:
        if (not self.config.accept_any_aspect_ratio
                and not is_four_by_three(
                    game.width, game.height, self.config.aspect_tolerance)):
            return f"Нужно 4:3, сейчас {game.width}×{game.height}"
        if self.config.require_borderless_fullscreen and not game.borderless_fullscreen:
            return "Включите режим «Полноэкранный в окне»"
        return None

    def _is_in_world(self, game: WindowInfo) -> bool:
        return self._is_profile_color(game, "hud_probe", "hud")

    def _is_pause_menu_open(self, game: WindowInfo) -> bool:
        colors: list[tuple[int, int, int]] = []
        for name in (
            "map_selected_left_probe",
            "map_selected_right_probe",
            "pause_information_left_probe",
            "pause_information_right_probe",
            "pause_settings_left_probe",
            "pause_settings_right_probe",
            "map_canvas_probe",
        ):
            x, y = self.profile.point(name, game.width, game.height)
            colors.append(self.controller.pixel(game.left + x, game.top + y))
        return is_pause_menu_pattern(*colors)

    def _is_shutdown_notice(self, game: WindowInfo) -> bool:
        colors: list[tuple[int, int, int]] = []
        for name in (
            "shutdown_notice_left_probe",
            "shutdown_notice_center_probe",
            "shutdown_notice_right_probe",
            "shutdown_notice_button_probe",
        ):
            x, y = self.profile.point(name, game.width, game.height)
            colors.append(self.controller.pixel(game.left + x, game.top + y))
        return is_shutdown_notice_pattern(*colors)

    def _is_hospital_modal(self, game: WindowInfo) -> bool:
        colors: list[tuple[int, int, int]] = []
        for name in (
            "hospital_background_top_probe",
            "hospital_background_center_probe",
            "hospital_left_button_probe",
            "hospital_right_button_probe",
            "hospital_outside_left_probe",
            "hospital_outside_right_probe",
        ):
            x, y = self.profile.point(name, game.width, game.height)
            colors.append(self.controller.pixel(game.left + x, game.top + y))
        return is_hospital_modal_pattern(*colors)

    def _is_phone_panel_open(self, game: WindowInfo) -> bool:
        colors: list[tuple[int, int, int]] = []
        for name in (
            "phone_left_border_probe",
            "phone_right_border_probe",
            "phone_screen_top_probe",
            "phone_screen_center_probe",
            "phone_screen_bottom_probe",
        ):
            x, y = self.profile.point(name, game.width, game.height)
            colors.append(self.controller.pixel(game.left + x, game.top + y))
        return is_phone_panel_pattern(*colors)

    def _is_disconnected_screen(self, game: WindowInfo) -> bool:
        colors: list[tuple[int, int, int]] = []
        for name in (
            "disconnect_modal_probe",
            "disconnect_button_probe",
            "disconnect_icon_probe",
            "disconnect_outside_left_probe",
            "disconnect_outside_right_probe",
        ):
            x, y = self.profile.point(name, game.width, game.height)
            colors.append(self.controller.pixel(game.left + x, game.top + y))
        return is_disconnected_screen_pattern(*colors)

    def _stop_for_hospital(self, game: WindowInfo) -> None:
        DIAGNOSTICS_DIR.mkdir(exist_ok=True)
        screenshot = DIAGNOSTICS_DIR / (
            "hospital-stop-" + time.strftime("%Y%m%d-%H%M%S") + ".bmp")
        try:
            self.controller.capture_client(game, screenshot)
            self.latest_screenshot = screenshot
        except (OSError, ValueError):
            logging.exception("Hospital safety screenshot failed")
        self.last_error = (
            "Обнаружено окно больницы. AntiAFK остановлен для защиты от бана.")
        self._set_state(EngineState.SAFETY_STOP, self.last_error)
        self.controller.release_all()
        self.stop_event.set()

    def _stop_for_disconnect(self, game: WindowInfo) -> None:
        DIAGNOSTICS_DIR.mkdir(exist_ok=True)
        screenshot = DIAGNOSTICS_DIR / (
            "disconnect-stop-" + time.strftime("%Y%m%d-%H%M%S") + ".bmp")
        try:
            self.controller.capture_client(game, screenshot)
            self.latest_screenshot = screenshot
        except (OSError, ValueError):
            logging.exception("Disconnect safety screenshot failed")
        self.last_error = (
            "Обнаружен Restart server / разрыв соединения. "
            "Majestic и AntiAFK полностью завершены.")
        self._set_state(EngineState.SAFETY_STOP, self.last_error)
        self.controller.release_all()
        try:
            self.controller.terminate_window_process(game.handle)
            logging.info("Majestic process terminated after server restart")
        except OSError:
            logging.exception("Could not terminate Majestic after server restart")
        self.exit_application_requested = True
        self.stop_event.set()

    def _close_phone_panel(self, game: WindowInfo) -> bool:
        if not self.controller.focus(game.handle):
            self.status("Не удалось активировать игру для закрытия телефона")
            return False
        phone_key = virtual_key_from_name(self.config.phone_close_key)
        self._press(phone_key)
        if self.stop_event.wait(self._jitter(0.8)):
            return False
        if self._is_phone_panel_open(game):
            self.status("Телефон/чат пока открыт; повторю без лишних нажатий")
            return False
        self.status("Телефон/чат закрыт")
        return True

    def _raise_if_hospital(self, game: WindowInfo) -> None:
        """Stop immediately when the explicit hospital dialog is visible."""
        if self._is_hospital_modal(game):
            self._stop_for_hospital(game)
            raise HospitalSafetyStop(self.last_error)

    def _dismiss_shutdown_notice(self, game: WindowInfo) -> bool:
        for _ in range(2):
            if not self._is_shutdown_notice(game):
                self.status("Уведомление Windows закрыто; продолжаю работу")
                return True
            self.controller.click_client(
                game.handle,
                *self.profile.point(
                    "shutdown_notice_close", game.width, game.height),
            )
            if self.stop_event.wait(self._jitter(0.8)):
                return False
        if self._is_shutdown_notice(game):
            self.status("Уведомление Windows пока открыто; повторю без остановки")
            return False
        self.status("Уведомление Windows закрыто; продолжаю работу")
        return True

    def _is_marketplace(self, game: WindowInfo) -> bool:
        x, y = self.profile.point("marketplace_probe", game.width, game.height)
        r, g, b = self.controller.pixel(game.left + x, game.top + y)
        return ((40 <= r <= 85 and 110 <= g <= 160 and 190 <= b <= 245)
                or (15 <= r <= 50 and 45 <= g <= 90 and 85 <= b <= 130))

    def _perform_cycle(self, game: WindowInfo) -> None:
        categories = (
            (133, 133), (153, 183), (156, 227), (130, 273), (136, 318),
            (114, 365), (120, 410), (133, 452), (121, 496), (150, 544),
            (170, 590),
        )
        available = [index for index in range(len(categories))
                     if index != self.last_category]
        self.last_category = random.choice(available)
        category = scale_point(*categories[self.last_category], game.width, game.height)
        self.status(f"Маркетплейс: категория {self.last_category + 1}")
        self.controller.background_click(game.handle, *category)
        if self._wait_background():
            return

        # Click only the product-image centers. The former full-screen random
        # rectangle included the advert's phone/message buttons and could open
        # a call or chat instead of a listing.
        safe_ad_centers = tuple(
            (x, y)
            for y in (210, 510, 810)
            for x in (465, 780, 1095, 1410, 1725)
        )
        center_x, center_y = random.choice(safe_ad_centers)
        ad_x, ad_y = scale_point(
            center_x + random.randint(-35, 35),
            center_y + random.randint(-20, 20),
            game.width,
            game.height,
        )
        self.status("Маркетплейс: просмотр объявления")
        self.controller.background_click(game.handle, ad_x, ad_y)
        if self._wait_background():
            return

        self.force_cycle_event.clear()
        previous = self.controller.foreground_window()
        self._set_cycle_step("активация окна игры")
        if not self.controller.focus(game.handle):
            self.status("Windows не разрешила активировать игру")
            self.stop_event.wait(3)
            return
        # Upstream FocusSwitchDelay default.
        if self.stop_event.wait(self._jitter(0.8)):
            return
        try:
            self._set_cycle_step("возврат из маркетплейса в игровой мир")
            if not self._return_to_world(game):
                self.marketplace_ready = False
                self.status(
                    "Не удалось вернуться из карты/меню в игровой мир")
                return
            self._raise_if_hospital(game)
            if self._payday_check_due():
                self._set_cycle_step("проверка PayDay и показателей персонажа")
                if not self._check_payday_health(game):
                    self.marketplace_ready = False
                    self.status(
                        "Не удалось закрыть меню проверки PayDay; цикл прерван")
                    return
            if not self._walk_sequence():
                return
            self._set_cycle_step("возврат в маркетплейс")
            self.marketplace_ready = self._recover_marketplace(game)
        finally:
            self.controller.release_all()
            if previous != game.handle:
                self.controller.restore_window(previous)
        if not self.marketplace_ready:
            self._wait_for_restricted_interface()
            return
        self.marketplace_failure_streak = 0
        delay = random.uniform(
            self.config.cycle_min_seconds, self.config.cycle_max_seconds)
        deadline = time.monotonic() + delay
        self.next_cycle_at = deadline
        self.current_step = ""
        self._set_state(
            EngineState.SLEEPING,
            f"Ожидание следующего цикла: {format_duration(delay)}")
        next_status_update = time.monotonic() + 10
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            wait = max(0.0, min(1.0, deadline - time.monotonic()))
            if self.force_cycle_event.wait(wait):
                self.force_cycle_event.clear()
                break
            if time.monotonic() >= next_status_update:
                self.status(
                    "Ожидание следующего цикла: "
                    f"{format_duration(deadline - time.monotonic())}")
                next_status_update = time.monotonic() + 10
        self.next_cycle_at = None

    def _return_to_world(self, game: WindowInfo) -> bool:
        if self._is_pause_menu_open(game):
            return self._close_detected_pause_menu(game)
        if self._is_phone_panel_open(game):
            return self._close_phone_panel(game)

        # Esc closes either the advert or marketplace. Once marketplace is no
        # longer visible, the remaining tablet must be toggled by Insert; Esc
        # leaves it open and opens GTA's Information tab below. A phone/chat
        # panel is handled separately with the user-configured phone key.
        self._raise_if_hospital(game)
        self._press(VK_ESCAPE)
        if self.stop_event.wait(self._jitter(0.65)):
            return False
        self._raise_if_hospital(game)
        if self._is_pause_menu_open(game):
            return self._close_detected_pause_menu(game)
        if self._is_phone_panel_open(game):
            return self._close_phone_panel(game)

        if self._is_marketplace(game):
            self.status("Объявление закрыто: закрываю маркетплейс")
            self._press(VK_ESCAPE)
            if self.stop_event.wait(self._jitter(0.65)):
                return False
            self._raise_if_hospital(game)
            if self._is_pause_menu_open(game):
                return self._close_detected_pause_menu(game)
            if self._is_marketplace(game):
                # Rendering often needs a little longer after Esc. Wait once
                # without sending another key before declaring failure.
                if self.stop_event.wait(self._jitter(0.8)):
                    return False
            if self._is_marketplace(game):
                self.status("Маркетплейс не закрылся; повторю цикл позже")
                return False
        self.status("Закрываю планшет клавишей INSERT")
        self._press(TABLET_VIRTUAL_KEY)
        if self.stop_event.wait(self._jitter(0.8)):
            return False
        return not self._is_marketplace(game) and not self._is_phone_panel_open(game)

    def _close_detected_pause_menu(self, game: WindowInfo) -> bool:
        if not self.controller.focus(game.handle):
            self.status("Не удалось активировать игру для закрытия меню паузы")
            return False
        for _ in range(4):
            if not self._is_pause_menu_open(game):
                self.status("Меню паузы закрыто")
                return True
            self.status("Меню паузы открыто: нажимаю Esc")
            self._press(VK_ESCAPE)
            if self.stop_event.wait(self._jitter(0.75)):
                return False
        if self._is_pause_menu_open(game):
            self.status(
                "Меню паузы пока не закрылось; повторю без остановки программы")
            return False
        self.status("Меню паузы закрыто")
        return True

    def _payday_check_due(self) -> bool:
        return (not self.payday_ocr_disabled and (
            self.force_payday_event.is_set()
            or (self.config.payday_check_enabled
                and time.monotonic() >= self.next_payday_check_at)))

    def _schedule_next_payday_check(self) -> None:
        interval = self.config.payday_check_interval_seconds
        # A nominal ten-minute check happens in an 8–12 minute window so it
        # does not become a second perfectly periodic automation signature.
        self.next_payday_check_at = (
            time.monotonic() + random.uniform(interval * 0.8, interval * 1.2))

    def _check_payday_health(self, game: WindowInfo) -> bool:
        self.force_payday_event.clear()
        if self.config.payday_check_enabled:
            self._schedule_next_payday_check()
        self.status("Проверяю работу AntiAFK по таймеру PayDay")
        menu_was_requested = False
        menu_closed = True
        try:
            if not self.controller.focus(game.handle):
                self.payday_status = "не удалось активировать окно игры"
                return True
            if self.stop_event.wait(self._jitter(0.35)):
                return False
            menu_was_requested = True
            menu_snapshot = self._open_payday_menu(game)
            menu_snapshot = self._expand_payday_character(
                game, menu_snapshot)
            minutes = self._open_and_read_payday_main(game, menu_snapshot)
            self._record_payday_minutes(minutes)
        except HospitalSafetyStop:
            menu_was_requested = False
            menu_closed = False
        except OcrUnavailable as error:
            self.payday_ocr_disabled = True
            self.payday_status = str(error)
            logging.warning("PayDay check disabled: %s", error)
        except (OSError, RuntimeError, ValueError) as error:
            self.payday_status = f"ошибка проверки: {error}"
            logging.warning("PayDay check failed: %s", error)
            self._capture_payday_failure(game)
        finally:
            if menu_was_requested:
                menu_closed = self._close_payday_menu(game)
        if menu_closed and not self.stop_event.is_set():
            self._read_player_vitals(game)
        return menu_closed

    def _open_payday_menu(self, game: WindowInfo) -> OcrSnapshot:
        last_error = "меню F2 не распознано"
        for attempt in range(1, 4):
            self._raise_if_hospital(game)
            if attempt > 1:
                # Never press Esc merely because OCR missed F2: if the menu did
                # not open, that Esc opens GTA's Information/pause screen.
                if self._is_pause_menu_open(game):
                    if not self._close_detected_pause_menu(game):
                        raise RuntimeError("не удалось закрыть меню паузы")
            self.status(f"Открываю меню F2, попытка {attempt}/3")
            self._press(VK_F2)
            wait = self.config.payday_menu_open_seconds + (attempt - 1) * 0.45
            if self.stop_event.wait(self._jitter(wait)):
                raise RuntimeError("проверка остановлена")
            self._raise_if_hospital(game)
            screenshot = self._capture_payday_screen(
                game, "payday-menu-latest.bmp")
            snapshot = recognize_image(screenshot)
            character = find_text_center(snapshot, ("Персонаж",))
            expanded = self._payday_character_expanded(game)
            if character is not None or expanded is not None:
                return snapshot
            last_error = (
                f"после попытки {attempt} меню F2 не отрисовалось полностью")
        raise ValueError(last_error)

    def _expand_payday_character(
            self, game: WindowInfo, snapshot: OcrSnapshot) -> OcrSnapshot:
        for attempt in range(1, 4):
            if (find_text_center(snapshot, ("Основное",)) is not None
                    or self._payday_character_expanded(game) is True):
                return snapshot
            self.status(
                f"Открываю F2 → Персонаж, попытка {attempt}/3")
            character_point = (
                find_text_center(snapshot, ("Персонаж",))
                or self.profile.point(
                    "payday_character", game.width, game.height))
            self.controller.click_client(game.handle, *character_point)
            if self.stop_event.wait(self._jitter(0.9 + attempt * 0.25)):
                raise RuntimeError("проверка остановлена")
            screenshot = self._capture_payday_screen(
                game, "payday-menu-latest.bmp")
            snapshot = recognize_image(screenshot)
        raise ValueError(
            "не удалось раскрыть раздел «Персонаж» после трёх попыток")

    def _open_and_read_payday_main(
            self, game: WindowInfo, snapshot: OcrSnapshot) -> int:
        for attempt in range(1, 4):
            self.status(
                f"Открываю F2 → Персонаж → Основное, попытка {attempt}/3")
            main_point = (
                find_text_center(snapshot, ("Основное",))
                or self.profile.point("payday_main", game.width, game.height))
            self.controller.click_client(game.handle, *main_point)
            if self.stop_event.wait(self._jitter(1.1 + attempt * 0.25)):
                raise RuntimeError("проверка остановлена")
            self._raise_if_hospital(game)
            screenshot = self._capture_payday_screen(
                game, "payday-check-latest.bmp")
            # Russian Windows OCR occasionally turns the digit 3 into the
            # Cyrillic letter З or U+FFFD. English OCR reliably reads that
            # same glyph as 3, so use it as a bounded second pass.
            for language in ("ru-RU", "en-US"):
                snapshot = recognize_image(screenshot, language)
                minutes = parse_payday_snapshot(snapshot)
                if minutes is not None:
                    return minutes
        raise ValueError(
            "страница «Основное» не открылась или OCR не прочитал поле "
            "«Время до зарплаты» после трёх попыток")

    def _capture_payday_failure(self, game: WindowInfo) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        try:
            self._capture_payday_screen(
                game, f"payday-failure-{stamp}.bmp")
            failures = sorted(
                DIAGNOSTICS_DIR.glob("payday-failure-*.bmp"),
                key=lambda path: path.stat().st_mtime,
                reverse=True)
            for old in failures[5:]:
                old.unlink(missing_ok=True)
        except (OSError, ValueError):
            logging.exception("PayDay failure screenshot failed")

    def _read_player_vitals(self, game: WindowInfo) -> None:
        inventory_opened = False
        try:
            self._set_cycle_step("чтение здоровья, еды и воды")
            if not self.controller.focus(game.handle):
                raise RuntimeError("не удалось активировать окно игры")
            inventory_key = virtual_key_from_name(self.config.inventory_key)
            self.status(
                f"Открываю инвентарь клавишей {self.config.inventory_key.upper()}")
            self._press(inventory_key)
            if self.stop_event.wait(self._jitter(2.0)):
                return
            screenshot = self._capture_payday_screen(
                game, "vitals-check-latest.bmp")
            vitals = parse_vitals_bars_image(screenshot)
            inventory_opened = vitals is not None
            if vitals is None:
                # Compatibility fallback for older inventory themes that had
                # text labels instead of the current colored status bars.
                candidates = (
                    parse_vitals_snapshot(recognize_image(screenshot, "ru-RU")),
                    parse_vitals_snapshot(recognize_image(screenshot, "en-US")),
                )
                vitals = PlayerVitals(
                    health=next((item.health for item in candidates
                                 if item.health is not None), None),
                    food=next((item.food for item in candidates
                               if item.food is not None), None),
                    water=next((item.water for item in candidates
                                if item.water is not None), None),
                )
                inventory_opened = vitals.health is not None
            if not vitals.complete:
                # Do not press Esc here: if the configured key did not open
                # the inventory, Esc would open the pause/map screen and
                # derail the next marketplace recovery.
                raise ValueError(
                    "инвентарь не открылся или не распознаны все три поля; "
                    "проверьте клавишу инвентаря в настройках")
            inventory_opened = True
            self.last_vitals = vitals
            self.vitals_checked_at = time.monotonic()
            values = (
                f"здоровье {vitals.health if vitals.health is not None else '—'}, "
                f"еда {vitals.food if vitals.food is not None else '—'}, "
                f"вода {vitals.water if vitals.water is not None else '—'}")
            self.vitals_status = values
            logging.info("Показатели персонажа: %s", values)
        except (OcrUnavailable, OSError, RuntimeError, ValueError) as error:
            self.vitals_status = f"ошибка чтения: {error}"
            logging.warning("Vitals check failed: %s", error)
        finally:
            if inventory_opened:
                # Majestic toggles the inventory with its assigned key; Esc
                # does not close this interface and can open the pause map.
                self._press(inventory_key)
                self.stop_event.wait(self._jitter(0.5))

    def _capture_payday_screen(
            self, game: WindowInfo, filename: str) -> Path:
        DIAGNOSTICS_DIR.mkdir(exist_ok=True)
        screenshot = DIAGNOSTICS_DIR / filename
        self.controller.capture_client(game, screenshot)
        self.latest_screenshot = screenshot
        return screenshot

    def _payday_character_expanded(self, game: WindowInfo) -> bool | None:
        top_x, top_y = self.profile.point(
            "payday_character_chevron_top", game.width, game.height)
        bottom_x, bottom_y = self.profile.point(
            "payday_character_chevron_bottom", game.width, game.height)
        top_color = self.controller.pixel(game.left + top_x, game.top + top_y)
        bottom_color = self.controller.pixel(
            game.left + bottom_x, game.top + bottom_y)
        return chevron_is_expanded(top_color, bottom_color)

    def _record_payday_minutes(self, minutes: int) -> None:
        previous = self.last_payday_minutes
        self.last_payday_minutes = minutes
        if previous is None:
            self.payday_status = f"базовое значение: {minutes} мин"
            self.status(f"PayDay: сохранено базовое значение {minutes} мин")
        elif minutes < previous:
            self.payday_status = f"работает: {previous} → {minutes} мин"
            self.status(
                f"AntiAFK работает: PayDay уменьшился {previous} → {minutes} мин")
        elif minutes > previous:
            self.payday_status = f"таймер обновился: {previous} → {minutes} мин"
            self.status(
                f"AntiAFK работает: PayDay прошёл/обновился "
                f"{previous} → {minutes} мин")
        else:
            self.payday_status = f"ВНИМАНИЕ: осталось {minutes} мин без изменения"
            logging.warning(
                "PayDay timer did not change: still %s minutes", minutes)
            self.status(
                f"Внимание: PayDay не изменился, всё ещё {minutes} мин")

    def _close_payday_menu(self, game: WindowInfo) -> bool:
        # Always close at least once: F2 overlays can leave the HUD visible
        # underneath, so the HUD probe alone cannot prove the menu is gone.
        self._press(VK_ESCAPE)
        if self.stop_event.wait(self._jitter(0.5)):
            return False
        if self._is_pause_menu_open(game):
            return self._close_detected_pause_menu(game)
        # One Esc is sufficient for the F2 overlay. Do not use a weak/missing
        # HUD probe as a reason to press Esc again and open Information.
        return True

    def _jitter(self, seconds: float) -> float:
        ratio = self.config.timing_jitter_ratio
        return random.uniform(
            max(0.05, seconds * (1.0 - ratio)),
            max(0.05, seconds * (1.0 + ratio)),
        )

    def _wait_background(self) -> bool:
        delay = random.uniform(
            self.config.background_min_seconds, self.config.background_max_seconds)
        self.status(f"Фоновое ожидание: {delay:.0f} с")
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline:
            if self.stop_event.is_set():
                return True
            if self.force_cycle_event.is_set():
                return False
            self.stop_event.wait(min(0.5, deadline - time.monotonic()))
        return False

    def _wait_for_restricted_interface(self) -> None:
        self.marketplace_failure_streak += 1
        if self.marketplace_failure_streak < 3:
            delay = 3.0
            message = (
                "Маркетплейс не открылся; повторю попытку через 3 с")
        else:
            delay = random.uniform(
                self.config.restricted_retry_min_seconds,
                self.config.restricted_retry_max_seconds,
            )
            message = (
                "Маркетплейс временно недоступен; "
                f"повторю через {delay:.0f} с без остановки")
        self._set_state(EngineState.LOADING, message)
        self.stop_event.wait(delay)

    def diagnostic_snapshot(self) -> dict[str, object]:
        result: dict[str, object] = {
            "state": self.state.value,
            "last_error": self.last_error,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        game = self.controller.find_game()
        if game is None:
            result["game_window"] = None
            return result
        result["game_window"] = {
            "title": game.title,
            "width": game.width,
            "height": game.height,
            "left": game.left,
            "top": game.top,
            "borderless_fullscreen": game.borderless_fullscreen,
        }
        probes = {
            "pre_start": "pre_start_probe",
            "character_select": "character_select_probe",
            "hud": "hud_probe",
            "map": "map_probe",
            "marketplace": "marketplace_probe",
        }
        colors: dict[str, object] = {}
        for name, point_name in probes.items():
            x, y = self.profile.point(point_name, game.width, game.height)
            try:
                colors[name] = self.controller.pixel(game.left + x, game.top + y)
            except OSError as error:
                colors[name] = {"error": str(error)}
        result["probe_colors_rgb"] = colors
        return result

    def _walk_sequence(self) -> bool:
        for pass_number, gap_mean in enumerate((5.0, 4.0), start=1):
            self._set_cycle_step(f"движение, проход {pass_number}/2")
            walk_seconds = random.uniform(
                self.config.walk_min_seconds, self.config.walk_max_seconds)
            self.status(
                f"Ходьба {pass_number}/2: W на {walk_seconds:.2f} с")
            self._hold(VK_W, walk_seconds)
            if self.stop_event.wait(self._jitter(0.2)):
                return False
            if not self._turn_sequence(gap_mean):
                return False
        return not self.stop_event.wait(self._jitter(0.5))

    def _turn_sequence(self, gap_mean: float) -> bool:
        durations = [
            random.uniform(
                self.config.turn_min_seconds, self.config.turn_max_seconds)
            for _ in MOVEMENT_KEYS[1:]
        ]
        gaps = [
            random.uniform(
                max(0.01, gap_mean - 0.5), gap_mean + 0.5)
            for _ in range(2)
        ]
        trailing_pause = random.uniform(
            self.config.turn_min_seconds, self.config.turn_max_seconds)
        self.status(
            "Движение: "
            f"A {durations[0]:.2f} с → {gaps[0]:.2f} с → "
            f"S {durations[1]:.2f} с → {gaps[1]:.2f} с → "
            f"C {durations[2]:.2f} с")

        for index, key in enumerate(MOVEMENT_KEYS[1:]):
            self._hold(key, durations[index])
            if self.stop_event.is_set():
                return False
            pause = gaps[index] if index < len(gaps) else trailing_pause
            if self.stop_event.wait(pause):
                return False
        return True

    def _recover_marketplace(self, game: WindowInfo) -> bool:
        self._raise_if_hospital(game)
        if self._is_marketplace(game):
            return True
        if self.stop_event.is_set() or not self.controller.focus(game.handle):
            return False
        self.stop_event.wait(self._jitter(0.35))
        self.status("Открываю планшет (Insert) и маркетплейс")
        self._press(TABLET_VIRTUAL_KEY)
        if self.stop_event.wait(self._jitter(self.config.tablet_open_seconds)):
            return False
        self.controller.click_client(
            game.handle,
            *self.profile.point("screen_center", game.width, game.height))
        if self.stop_event.wait(self._jitter(1.0)):
            return False
        self.controller.click_client(
            game.handle,
            *self.profile.point("marketplace_icon", game.width, game.height))
        if self.stop_event.wait(self._jitter(
                self.config.marketplace_open_seconds)):
            return False
        self._raise_if_hospital(game)
        self._close_warning(game)
        opened = self._is_marketplace(game)
        if not opened:
            logging.warning(
                "Marketplace did not open after Insert and icon click")
        return opened

    def _close_warning(self, game: WindowInfo) -> None:
        start = self.profile.point("warning_probe_start", game.width, game.height)
        end = self.profile.point("warning_probe_end", game.width, game.height)
        step = max(1, (end[0] - start[0]) // 4)
        for x in range(start[0], end[0] + 1, step):
            for y in range(start[1], end[1] + 1):
                r, g, b = self.controller.pixel(game.left + x, game.top + y)
                if r > 180 and g < 100 and b < 100:
                    self.status("Закрываю уведомление маркетплейса")
                    self.controller.click_client(
                        game.handle,
                        *self.profile.point(
                            "warning_close", game.width, game.height))
                    self.stop_event.wait(self._jitter(1.0))
                    return

    def _auto_login(self, game: WindowInfo) -> None:
        slots = {
            1: ("character_1", "character_1_confirm"),
            2: ("character_2", "character_2_confirm"),
            3: ("character_3", "character_3_confirm"),
        }
        character = self.config.character_slot
        if (character == 3
                and self._is_profile_color(
                    game, "character_3_locked_probe", "character_3_locked")):
            logging.warning("Третий слот недоступен; выбран первый персонаж")
            character = 1
        self.status(f"Выбираю персонажа {character}")
        if not self.controller.focus(game.handle) or self.stop_event.wait(3.0):
            return
        select_name, confirm_name = slots[character]
        select = self.profile.point(select_name, game.width, game.height)
        confirm = self.profile.point(confirm_name, game.width, game.height)
        self.controller.click_client(
            game.handle, *select)
        if self.stop_event.wait(4.0):
            return
        self.controller.click_client(
            game.handle, *confirm)
        for attempt in range(3):
            if self._wait_for_spawn_or_world(game, 12 if attempt < 2 else 30):
                return
            if attempt < 2:
                self.status(f"Повтор подтверждения персонажа: {attempt + 2}/3")
                self.controller.click_client(
                    game.handle, *confirm)

    def _wait_for_spawn_or_world(self, game: WindowInfo, timeout: float) -> bool:
        self.state = EngineState.SPAWN_SELECT
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self.stop_event.is_set():
            if self._is_in_world(game):
                self.status("Персонаж уже в игровом мире")
                return True
            centers = self._find_spawn_centers(game)
            if centers:
                self._select_spawn_choice(game, centers)
                return True
            self.stop_event.wait(0.5)
        return False

    def _select_spawn_choice(
            self, game: WindowInfo, centers: list[int]) -> bool:
        """Click a spawn and verify that the spawn bar actually disappears."""
        DIAGNOSTICS_DIR.mkdir(exist_ok=True)
        screenshot = DIAGNOSTICS_DIR / "spawn-selection-latest.bmp"
        try:
            self.controller.capture_client(game, screenshot)
            self.latest_screenshot = screenshot
        except (OSError, ValueError):
            logging.debug("Could not capture spawn selection", exc_info=True)

        current_centers = centers
        row_y = self.profile.point("spawn_center", game.width, game.height)[1]
        for attempt in range(1, 4):
            choice, label = self._choose_spawn(game, current_centers)
            self.status(
                f"Выбираю spawn {choice + 1} из {len(current_centers)}"
                + (f" ({label})" if label else "")
                + f", попытка {attempt}/3")
            if not self.controller.focus(game.handle):
                return False
            self.controller.click_client(
                game.handle, current_centers[choice], row_y)

            # A successful selection removes the whole spawn bar. Do not
            # report success merely because four seconds elapsed.
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline and not self.stop_event.is_set():
                if self._is_in_world(game):
                    self.status("Spawn подтверждён: персонаж в игровом мире")
                    return True
                if not self._find_spawn_centers(game):
                    self.status("Spawn принят, ожидаю загрузку игрового мира")
                    world_deadline = time.monotonic() + 30.0
                    while (time.monotonic() < world_deadline
                           and not self.stop_event.is_set()):
                        if self._is_in_world(game):
                            self.status(
                                "Spawn подтверждён: персонаж в игровом мире")
                            return True
                        self.stop_event.wait(1.0)
                    logging.warning(
                        "Spawn bar disappeared but world HUD was not detected")
                    return False
                self.stop_event.wait(1.0)

            current_centers = self._find_spawn_centers(game)
            if not current_centers:
                return self._is_in_world(game)
            logging.warning(
                "Spawn click was not accepted (attempt %s/3)", attempt)

        self.status(
            "Spawn не подтвердился после трёх кликов; продолжу распознавание "
            "без слепого входа")
        return False

    def _choose_spawn(
            self, game: WindowInfo, centers: list[int]) -> tuple[int, str]:
        row_y = self.profile.point("spawn_center", game.width, game.height)[1]
        radius = max(
            6,
            round(self.profile.spawn_radius * game.width
                  / self.profile.base_width * 0.72))
        labels: list[str] = []
        for center_x in centers:
            signature = sample_signature(
                self.controller.pixel,
                game.left + center_x,
                game.top + row_y,
                radius,
            )
            match = self.spawn_templates.match(
                signature, self.config.spawn_match_threshold)
            labels.append(match.label if match else "")
        for preferred in self.config.spawn_priority or []:
            normalized = preferred.strip().lower().replace(" ", "_")
            if normalized in labels:
                index = labels.index(normalized)
                logging.info(
                    "Spawn templates: labels=%s, selected priority=%s",
                    labels, normalized)
                return index, normalized
        fallback = 0 if self.config.spawn_index == 0 else min(
            self.config.spawn_index - 1, len(centers) - 1)
        logging.info("Spawn templates: labels=%s, fallback=%d", labels, fallback)
        return fallback, labels[fallback]

    def _find_spawn_centers(self, game: WindowInfo) -> list[int]:
        """Detect the centred row of spawn discs without resolution-specific pixels."""
        center_x, row_y = self.profile.point(
            "spawn_center", game.width, game.height)
        pitch = max(
            20,
            round(self.profile.spawn_pitch * game.width / self.profile.base_width))
        radius = max(
            8,
            round(self.profile.spawn_radius * game.width / self.profile.base_width))
        best: tuple[float, list[int]] = (0.0, [])
        for count in range(1, 13):
            start = round(center_x - (count - 1) * pitch / 2)
            centers = [start + index * pitch for index in range(count)]
            scores = [self._spawn_disc_score(game, x, row_y, radius)
                      for x in centers]
            score = sum(scores) / count - count * 0.002
            if min(scores) >= 0.22 and score > best[0]:
                best = (score, centers)
        return best[1]

    def _spawn_disc_score(
            self, game: WindowInfo, center_x: int, center_y: int,
            radius: int) -> float:
        dark = 0
        bright = 0
        total = 0
        step = max(2, radius // 7)
        for dx in range(-radius, radius + 1, step):
            for dy in range(-radius, radius + 1, step):
                if dx * dx + dy * dy > radius * radius:
                    continue
                r, g, b = self.controller.pixel(
                    game.left + center_x + dx, game.top + center_y + dy)
                luminance = (r * 3 + g * 6 + b) / 10
                dark += luminance < 85
                bright += luminance > 175
                total += 1
        return (dark + bright * 1.8) / max(1, total * 1.8)

    def _is_profile_color(
            self, game: WindowInfo, point_name: str, color_name: str) -> bool:
        matched = self._profile_color_matches(
            self.profile, game, point_name, color_name)
        if self.config.ui_profile_mode != "verify":
            return matched
        builtin_matched = self._profile_color_matches(
            self.builtin_profile, game, point_name, color_name)
        if matched != builtin_matched:
            logging.warning(
                "Profile verification mismatch for %s/%s: custom=%s builtin=%s",
                point_name, color_name, matched, builtin_matched)
        return matched and builtin_matched

    def _profile_color_matches(
            self, profile: UiProfile, game: WindowInfo,
            point_name: str, color_name: str) -> bool:
        point = profile.point(point_name, game.width, game.height)
        expected, tolerance = profile.color(color_name)
        actual = self.controller.pixel(game.left + point[0], game.top + point[1])
        return all(abs(value - target) <= tolerance
                   for value, target in zip(actual, expected))

    def _press(self, virtual_key: int, seconds: float = 0.1) -> None:
        if not self.stop_event.is_set():
            self._hold(virtual_key, seconds)

    def _hold(self, virtual_key: int, seconds: float) -> None:
        if self.stop_event.is_set():
            return
        self.controller.key_down(virtual_key)
        try:
            self.stop_event.wait(seconds)
        finally:
            self.controller.key_up(virtual_key)


@dataclass(frozen=True)
class LearningStep:
    point_name: str
    instruction: str
    target: str = "game"
    color_name: str = ""


class GuidedLearning:
    """Records a user-driven reference route using cursor points and screenshots."""

    def __init__(self, config: Config):
        character = config.character_slot
        self.steps = [
            LearningStep("project", "Наведите курсор на проект Majestic", "launcher"),
            LearningStep("login", "Наведите курсор на кнопку входа", "launcher"),
            LearningStep(
                "pre_start_probe", "Наведите курсор на цветной индикатор стартового экрана",
                color_name="pre_start"),
            LearningStep(
                "character_select_probe", "Наведите курсор на розовый индикатор выбора персонажа",
                color_name="character_select"),
            LearningStep(
                f"character_{character}", f"Наведите курсор на персонажа {character}"),
            LearningStep(
                f"character_{character}_confirm",
                f"Наведите курсор на подтверждение персонажа {character}"),
            LearningStep("spawn_center", "Наведите курсор на центр ряда точек появления"),
            LearningStep(
                "hud_probe", "После появления в мире наведите курсор на белую часть "
                "логотипа Majestic справа вверху",
                color_name="hud"),
            LearningStep("screen_center", "Откройте планшет и наведите курсор в его центр"),
            LearningStep("marketplace_icon", "Наведите курсор на иконку маркетплейса"),
            LearningStep(
                "marketplace_probe", "Откройте маркетплейс и наведите курсор на стабильную синюю область"),
        ]
        self.config = config
        self.profile = UiProfile.majestic()
        self.controller = WindowsController(config.window_title)
        self.index = 0
        self.session_dir = DIAGNOSTICS_DIR / (
            "learning-" + time.strftime("%Y%m%d-%H%M%S"))
        self.completed = False

    @property
    def instruction(self) -> str:
        if self.completed:
            return "Обучение завершено"
        return (
            f"Шаг {self.index + 1}/{len(self.steps)}: "
            f"{self.steps[self.index].instruction}. Нажмите F8 для фиксации.")

    def capture(self) -> str:
        if self.completed:
            return self.instruction
        step = self.steps[self.index]
        window = (
            self.controller.find_window(self.config.launcher_title)
            if step.target == "launcher" else self.controller.find_game())
        if window is None:
            return "Нужное окно не найдено. Откройте его и повторите F8."
        cursor = POINT()
        if not user32.GetCursorPos(ctypes.byref(cursor)):
            return "Не удалось прочитать положение курсора."
        client_x = cursor.x - window.left
        client_y = cursor.y - window.top
        if not (0 <= client_x < window.width and 0 <= client_y < window.height):
            return "Курсор должен находиться внутри нужного окна."
        if step.target == "launcher":
            point = (
                round(client_x * self.profile.launcher_base_width / window.width),
                round(client_y * self.profile.launcher_base_height / window.height),
            )
            assert self.profile.launcher_points is not None
            self.profile.launcher_points[step.point_name] = point
        else:
            point = (
                round(client_x * self.profile.base_width / window.width),
                round(client_y * self.profile.base_height / window.height),
            )
            self.profile.points[step.point_name] = point
            if step.color_name:
                r, g, b = self.controller.pixel(cursor.x, cursor.y)
                old_tolerance = self.profile.colors.get(
                    step.color_name, (0, 0, 0, 40))[3]
                self.profile.colors[step.color_name] = (
                    r, g, b, old_tolerance)
        screenshot = self.session_dir / f"{self.index + 1:02d}-{step.point_name}.bmp"
        self.controller.capture_client(window, screenshot)
        self.index += 1
        if self.index >= len(self.steps):
            self.profile.save(CUSTOM_PROFILE_PATH)
            self.completed = True
            return (
                "Обучение завершено. Профиль сохранён в ui_profile.json. "
                "Укажите его в настройках и перезапустите программу.")
        return self.instruction


class Application:
    def __init__(self) -> None:
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.filedialog = filedialog
        self.simpledialog = simpledialog
        self.root = tk.Tk()
        self.root.title(f"{APP_NAME} · Production")
        window_width, window_height = 700, 560
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        position_x = max(0, (screen_width - window_width) // 2)
        position_y = max(0, (screen_height - window_height) // 2)
        self.root.geometry(
            f"{window_width}x{window_height}+{position_x}+{position_y}")
        self.root.resizable(False, False)
        self.root.configure(background="#0b0f15")

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except self.tk.TclError:
            pass
        style.configure("App.TFrame", background="#0b0f15")
        style.configure("Card.TFrame", background="#141a23")
        style.configure(
            "Title.TLabel", background="#0b0f15", foreground="#f5f7fb",
            font=("Segoe UI", 20, "bold"))
        style.configure(
            "Subtitle.TLabel", background="#0b0f15", foreground="#8e99a8",
            font=("Segoe UI", 10))
        style.configure(
            "Eyebrow.TLabel", background="#141a23", foreground="#e72b5b",
            font=("Segoe UI Semibold", 9))
        style.configure(
            "Status.TLabel", background="#141a23", foreground="#f5f7fb",
            font=("Segoe UI Semibold", 12))
        style.configure(
            "Muted.TLabel", background="#141a23", foreground="#8e99a8",
            font=("Segoe UI", 9))
        style.configure(
            "Section.TLabel", background="#0b0f15", foreground="#cbd2dc",
            font=("Segoe UI Semibold", 10))
        style.configure(
            "Footer.TLabel", background="#0b0f15", foreground="#667180",
            font=("Segoe UI", 8))
        style.configure(
            "Accent.TButton", background="#e51f55", foreground="#ffffff",
            borderwidth=0, focusthickness=0, padding=(18, 11),
            font=("Segoe UI Semibold", 10))
        style.map(
            "Accent.TButton",
            background=[("active", "#f03668"), ("disabled", "#552536")],
            foreground=[("disabled", "#9b7581")])
        style.configure(
            "Danger.TButton", background="#2a2029", foreground="#ff7998",
            borderwidth=0, focusthickness=0, padding=(18, 11),
            font=("Segoe UI Semibold", 10))
        style.map(
            "Danger.TButton",
            background=[("active", "#3a2733"), ("disabled", "#1b1920")],
            foreground=[("disabled", "#725764")])
        style.configure(
            "Secondary.TButton", background="#1c2430", foreground="#dce2eb",
            borderwidth=0, focusthickness=0, padding=(13, 9),
            font=("Segoe UI", 9))
        style.map(
            "Secondary.TButton",
            background=[("active", "#273241"), ("pressed", "#303c4d")])
        style.configure(
            "TNotebook", background="#0b0f15", borderwidth=0,
            bordercolor="#2a3442", lightcolor="#2a3442",
            darkcolor="#2a3442", tabmargins=(0, 0, 0, 0))
        style.configure(
            "TNotebook.Tab", background="#141a23", foreground="#8e99a8",
            borderwidth=0, padding=(12, 8), font=("Segoe UI", 9),
            bordercolor="#141a23", lightcolor="#141a23",
            darkcolor="#141a23")
        style.map(
            "TNotebook.Tab",
            background=[("selected", "#e51f55"), ("active", "#202936")],
            foreground=[("selected", "#ffffff")])
        style.configure(
            "Settings.TLabel", background="#141a23", foreground="#cbd2dc",
            font=("Segoe UI", 9))
        style.configure(
            "Settings.TCheckbutton", background="#141a23",
            foreground="#dce2eb", font=("Segoe UI", 9))
        style.map(
            "Settings.TCheckbutton",
            background=[("active", "#141a23")],
            foreground=[("disabled", "#697382")])
        style.configure(
            "TEntry", fieldbackground="#0f141b", foreground="#f5f7fb",
            insertcolor="#f5f7fb", bordercolor="#2a3442",
            lightcolor="#2a3442", darkcolor="#2a3442",
            selectbackground="#e51f55", selectforeground="#ffffff",
            padding=7)
        style.configure(
            "TCombobox", fieldbackground="#0f141b", foreground="#f5f7fb",
            arrowcolor="#e51f55", bordercolor="#2a3442",
            lightcolor="#2a3442", darkcolor="#2a3442",
            selectbackground="#e51f55", selectforeground="#ffffff",
            padding=6)
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", "#0f141b")],
            foreground=[("readonly", "#f5f7fb")],
            selectbackground=[("readonly", "#0f141b")],
            selectforeground=[("readonly", "#f5f7fb")])
        self.status_var = tk.StringVar(value="Готово")
        self.telegram_var = tk.StringVar(value="Telegram отключён")
        self.learning_var = tk.StringVar(value="")
        self.engine: AntiAfkEngine | None = None
        self.thread: threading.Thread | None = None
        self.learning: GuidedLearning | None = None
        self.pending_spawn_label = ""
        self.tray_icon: object | None = None
        self.log_window: object | None = None
        self.settings_window: object | None = None
        self.exiting = False
        self.config = Config.load()
        telegram_token = (
            self.config.telegram_token if self.config.telegram_enabled else "")
        self.telegram = TelegramController(
            telegram_token,
            TELEGRAM_BINDING_PATH,
            {
                "start": self.remote_start,
                "stop": self.remote_stop,
                "status": self.remote_status,
                "cycle": self.remote_cycle,
                "payday": self.remote_payday,
                "diagnostics": self.remote_diagnostics,
            },
        )

        shell = ttk.Frame(self.root, padding=(28, 24), style="App.TFrame")
        shell.pack(fill="both", expand=True)

        header = ttk.Frame(shell, style="App.TFrame")
        header.pack(fill="x")
        tk.Label(
            header, text="AF", width=3, height=1,
            background="#e51f55", foreground="#ffffff",
            font=("Segoe UI Black", 15), padx=4, pady=7,
        ).pack(side="left", padx=(0, 14))
        header_text = ttk.Frame(header, style="App.TFrame")
        header_text.pack(side="left", fill="x", expand=True)
        ttk.Label(
            header_text, text="AntiAFK Production", style="Title.TLabel",
        ).pack(anchor="w")
        ttk.Label(
            header_text,
            text="Majestic RP  •  безопасная автоматизация с контролем состояния",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 0))
        tk.Label(
            header, text="PRODUCTION", background="#24151d",
            foreground="#ff668b", font=("Segoe UI Semibold", 8),
            padx=10, pady=5,
        ).pack(side="right", anchor="n", pady=(4, 0))

        status_card = ttk.Frame(
            shell, padding=(20, 16), style="Card.TFrame")
        status_card.pack(fill="x", pady=(22, 16))
        status_heading = ttk.Frame(status_card, style="Card.TFrame")
        status_heading.pack(fill="x")
        tk.Label(
            status_heading, text="●", background="#141a23",
            foreground="#42d392", font=("Segoe UI", 12),
        ).pack(side="left", padx=(0, 8))
        ttk.Label(
            status_heading, text="СОСТОЯНИЕ СИСТЕМЫ", style="Eyebrow.TLabel",
        ).pack(side="left")
        ttk.Label(
            status_card, textvariable=self.status_var, wraplength=610,
            style="Status.TLabel",
        ).pack(anchor="w", pady=(9, 0))
        ttk.Label(
            status_card, textvariable=self.telegram_var, wraplength=610,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(8, 0))
        ttk.Label(
            status_card, textvariable=self.learning_var, wraplength=610,
            style="Muted.TLabel",
        ).pack(anchor="w", pady=(4, 0))

        ttk.Label(
            shell, text="УПРАВЛЕНИЕ", style="Section.TLabel",
        ).pack(anchor="w", pady=(0, 8))
        actions = ttk.Frame(shell, style="App.TFrame")
        actions.pack(fill="x")
        actions.columnconfigure(0, weight=2)
        actions.columnconfigure(1, weight=1)
        actions.columnconfigure(2, weight=1)
        self.start_button = ttk.Button(
            actions, text="▶  Запустить AntiAFK", command=self.start,
            style="Accent.TButton")
        self.start_button.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.stop_button = ttk.Button(
            actions, text="■  Остановить", command=self.stop,
            state="disabled", style="Danger.TButton")
        self.stop_button.grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(
            actions, text="⚙  Настройки", command=self.open_config,
            style="Secondary.TButton",
        ).grid(row=0, column=2, sticky="ew", padx=(8, 0))

        ttk.Label(
            shell, text="ИНСТРУМЕНТЫ", style="Section.TLabel",
        ).pack(anchor="w", pady=(20, 8))
        tools = ttk.Frame(shell, style="App.TFrame")
        tools.pack(fill="x")
        for column in range(6):
            tools.columnconfigure(column, weight=1)
        tool_buttons = (
            ("Маршрут", self.start_learning),
            ("Spawn", self.start_spawn_training),
            ("PayDay", self.force_payday_check),
            ("Живой лог", self.show_log),
            ("Telegram", self.show_telegram),
            ("UI-профиль", self.open_profile),
        )
        for column, (label, command) in enumerate(tool_buttons):
            ttk.Button(
                tools, text=label, command=command,
                style="Secondary.TButton",
            ).grid(
                row=0, column=column, sticky="ew",
                padx=(0 if column == 0 else 3, 0 if column == 5 else 3),
            )

        footer = ttk.Frame(shell, style="App.TFrame")
        footer.pack(fill="x", side="bottom", pady=(18, 0))
        ttk.Label(
            footer,
            text="F12 — аварийная остановка  •  Крестик полностью завершает приложение",
            style="Footer.TLabel",
        ).pack(side="left")
        ttk.Label(
            footer, text="v0.1 Production", style="Footer.TLabel",
        ).pack(side="right")
        self.root.protocol("WM_DELETE_WINDOW", self.on_window_close)
        self.telegram.start()
        self.start_tray()
        self.refresh_telegram_status()
        self.root.after(100, self.poll_emergency_hotkey)

    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        try:
            config = Config.load()
            config = self.ensure_inventory_key(config)
            if config is None:
                self.set_status("Запуск отменён: не указана клавиша инвентаря")
                return
            config = self.ensure_launcher_path(config)
            if config is None:
                self.set_status("Запуск отменён: не выбран Majestic Launcher.exe")
                return
            self.engine = AntiAfkEngine(config, self.set_status)
        except Exception as error:
            self.messagebox.showerror(APP_NAME, str(error))
            return
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.thread = threading.Thread(target=self._run_engine, daemon=True)
        self.thread.start()

    def ensure_inventory_key(self, config: Config) -> Config | None:
        """Ask once on first start, then use the value from app settings."""
        if config.inventory_key_confirmed:
            return config
        selected = self.capture_inventory_key(
            self.root, config.inventory_key)
        if selected is None:
            return None
        try:
            updated = replace(
                config,
                inventory_key=selected,
                inventory_key_confirmed=True,
            )
            updated.validate()
            updated.save()
        except (OSError, ValueError) as error:
            self.messagebox.showerror(
                "Клавиша инвентаря", str(error), parent=self.root)
            return None
        self.config = updated
        self.set_status(f"Клавиша инвентаря сохранена: {selected}")
        return updated

    def capture_inventory_key(
            self, parent: object, initial: str = "I",
            title: str = "Клавиша инвентаря") -> str | None:
        """Show a modal that captures navigation and other special keys."""
        try:
            previous_grab = parent.grab_current()  # type: ignore[attr-defined]
        except self.tk.TclError:
            previous_grab = None
        window = self.tk.Toplevel(parent)
        window.title(title)
        window.geometry("500x265")
        window.resizable(False, False)
        window.configure(background="#0b0f15")
        window.transient(parent)

        result: dict[str, str | None] = {"value": None}
        selected_var = self.tk.StringVar(value=initial.strip().upper() or "I")
        hint_var = self.tk.StringVar(
            value="Нажмите назначенную в игре клавишу…")

        shell = self.ttk.Frame(
            window, padding=(28, 24), style="App.TFrame")
        shell.pack(fill="both", expand=True)
        self.ttk.Label(
            shell, text=title, style="Title.TLabel",
        ).pack(anchor="w")
        self.ttk.Label(
            shell,
            text=("Нажмите назначенную клавишу. Поддерживаются Tab, "
                  "Space, стрелки, Insert/Delete, F1–F12 и цифровой блок."),
            style="Subtitle.TLabel", wraplength=440,
        ).pack(anchor="w", pady=(5, 16))
        key_card = self.ttk.Frame(
            shell, padding=(18, 14), style="Card.TFrame")
        key_card.pack(fill="x")
        self.ttk.Label(
            key_card, textvariable=selected_var, style="Status.TLabel",
        ).pack(anchor="center")
        self.ttk.Label(
            key_card, textvariable=hint_var, style="Muted.TLabel",
        ).pack(anchor="center", pady=(5, 0))

        def finish(value: str | None) -> None:
            result["value"] = value
            try:
                window.grab_release()
            except self.tk.TclError:
                pass
            window.destroy()

        def on_key(event: object) -> str:
            keysym = str(getattr(event, "keysym", ""))
            char = str(getattr(event, "char", ""))
            selected = key_name_from_tk_event(keysym, char)
            if selected is None:
                hint_var.set("Эта клавиша не поддерживается — нажмите другую")
                return "break"
            selected_var.set(selected)
            hint_var.set("Клавиша сохранена")
            window.unbind("<KeyPress>")
            window.after(120, lambda: finish(selected))
            return "break"

        self.ttk.Button(
            shell, text="Отмена", command=lambda: finish(None),
            style="Secondary.TButton", takefocus=False,
        ).pack(side="right", pady=(16, 0))
        window.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        window.bind("<KeyPress>", on_key)
        window.grab_set()
        window.after(100, window.focus_force)
        window.wait_window()
        if previous_grab is not None:
            try:
                previous_grab.grab_set()
            except self.tk.TclError:
                pass
        return result["value"]

    def ensure_launcher_path(self, config: Config) -> Config | None:
        found = discover_launcher_path(config.launcher_path)
        if found is not None:
            if str(found) != config.launcher_path:
                config = replace(config, launcher_path=str(found))
                config.save()
                self.config = config
                self.set_status(f"Лаунчер найден автоматически: {found}")
            return config

        self.messagebox.showwarning(
            "Majestic Launcher",
            "Сохранённый путь к лаунчеру отсутствует или неверен, а "
            "автоматический поиск не нашёл Majestic Launcher.exe.\n\n"
            "Укажите правильный файл лаунчера.",
        )
        while True:
            selected = self.filedialog.askopenfilename(
                title="Выберите Majestic Launcher.exe",
                filetypes=(
                    ("Majestic Launcher", "Majestic Launcher.exe"),
                    ("Приложения", "*.exe"),
                ),
            )
            if not selected:
                return None
            path = Path(selected)
            if is_launcher_executable(path):
                resolved = path.resolve()
                config = replace(config, launcher_path=str(resolved))
                config.save()
                self.config = config
                self.set_status(f"Путь к лаунчеру сохранён: {resolved}")
                return config
            self.messagebox.showerror(
                "Неверный файл",
                "Нужно выбрать именно Majestic Launcher.exe.",
            )

    def _run_engine(self) -> None:
        assert self.engine is not None
        try:
            self.engine.run()
        except Exception as error:
            logging.exception("Необработанная ошибка")
            self.set_status(f"Ошибка: {error}")
        finally:
            if self.engine.exit_application_requested:
                self.root.after(0, self.exit_app)
            else:
                self.root.after(
                    0, lambda: self.start_button.configure(state="normal"))
                self.root.after(
                    0, lambda: self.stop_button.configure(state="disabled"))

    def stop(self) -> None:
        if self.engine:
            self.engine.stop()

    def remote_start(self) -> BotResult:
        self.root.after(0, self.start)
        return BotResult(
            "✅ <b>Запуск принят</b>\nAntiAFK начинает работу.",
            parse_mode="HTML")

    def remote_stop(self) -> BotResult:
        self.root.after(0, self.stop)
        return BotResult(
            "⏹ <b>Остановка принята</b>\nКлавиши будут отпущены.",
            parse_mode="HTML")

    def remote_status(self) -> BotResult:
        if self.engine is None:
            return BotResult(
                "🛡 <b>AntiAFK · контроль</b>\n\n⚪️ <b>Состояние:</b> остановлено",
                parse_mode="HTML")
        return BotResult(self.engine.telegram_snapshot(), parse_mode="HTML")

    def remote_cycle(self) -> BotResult:
        if self.engine is None or not self.thread or not self.thread.is_alive():
            return BotResult(
                "⚪️ <b>AntiAFK не запущен</b>", parse_mode="HTML")
        self.engine.force_cycle()
        return BotResult(
            "⚡ <b>Цикл запрошен</b>\nТекущее ожидание будет пропущено.",
            parse_mode="HTML")

    def remote_payday(self) -> BotResult:
        if self.engine is None or not self.thread or not self.thread.is_alive():
            return BotResult(
                "⚪️ <b>AntiAFK не запущен</b>", parse_mode="HTML")
        self.engine.request_payday_check()
        return BotResult(
            "⏱ <b>Проверка PayDay запрошена</b>\n"
            "Она выполнится в начале ближайшего цикла вместе с чтением "
            "здоровья, еды и воды.",
            parse_mode="HTML")

    def force_payday_check(self) -> None:
        if self.engine is None or not self.thread or not self.thread.is_alive():
            self.messagebox.showwarning(
                "PayDay", "Сначала запустите AntiAFK.")
            return
        self.engine.request_payday_check()
        self.set_status(
            "Принудительная проверка PayDay запрошена; запускаю ближайший цикл")

    def remote_diagnostics(self) -> BotResult:
        DIAGNOSTICS_DIR.mkdir(exist_ok=True)
        archive = DIAGNOSTICS_DIR / "anti-afk-diagnostics.zip"
        status = self.engine.snapshot() if self.engine else "Состояние: остановлено"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as output:
            output.writestr("status.txt", status + "\n")
            if self.engine:
                output.writestr(
                    "screen-state.json",
                    json.dumps(
                        self.engine.diagnostic_snapshot(),
                        ensure_ascii=False, indent=2) + "\n")
                if (self.engine.latest_screenshot
                        and self.engine.latest_screenshot.is_file()):
                    output.write(
                        self.engine.latest_screenshot,
                        self.engine.latest_screenshot.name)
            if LOG_PATH.is_file():
                output.write(LOG_PATH, "anti_afk.log")
            if CONFIG_PATH.is_file():
                safe_config = Config.load().as_dict()
                safe_config["telegram_token"] = "***"
                output.writestr(
                    "config.safe.json",
                    json.dumps(safe_config, ensure_ascii=False, indent=2) + "\n")
        return BotResult(
            "📦 <b>Диагностика готова</b>\nАрхив прикреплён ниже.",
            archive, "HTML")

    def show_telegram(self) -> None:
        if not self.config.telegram_enabled:
            self.messagebox.showinfo(
                "Telegram",
                "Telegram отключён. Откройте «Настройки → Telegram», включите "
                "интеграцию, вставьте токен и перезапустите приложение.")
            return
        if self.telegram.is_paired:
            reset = self.messagebox.askyesno(
                "Telegram",
                "Telegram уже привязан. Удалить привязку и создать новый код?")
            if not reset:
                return
            code = self.telegram.reset_pairing()
        else:
            code = self.telegram.pairing_code()
        self.refresh_telegram_status()
        self.messagebox.showinfo(
            "Привязка Telegram",
            f"Отправьте вашему боту команду:\n\n/pair {code}\n\n"
            "Код одноразовый и действует 10 минут.")

    def refresh_telegram_status(self) -> None:
        if not self.config.telegram_enabled:
            text = "Telegram: отключён (опционально)"
        elif self.telegram.is_paired:
            text = "Telegram: привязан к одному пользователю"
        else:
            text = f"Telegram: код привязки {self.telegram.pairing_code()} (10 минут)"
        self.telegram_var.set(text)
        if self.root.winfo_exists():
            self.root.after(3000, self.refresh_telegram_status)

    def poll_emergency_hotkey(self) -> None:
        if (self.learning and not self.learning.completed
                and sys.platform == "win32"
                and user32.GetAsyncKeyState(VK_F8) & 1):
            try:
                message = self.learning.capture()
            except (OSError, ValueError) as error:
                logging.exception("Learning capture failed")
                message = f"Ошибка обучения: {error}"
            self.learning_var.set(message)
        if (self.pending_spawn_label
                and sys.platform == "win32"
                and user32.GetAsyncKeyState(VK_F9) & 1):
            self.learning_var.set(self.capture_spawn_template())
        if (self.config.emergency_hotkey_enabled
                and sys.platform == "win32"
                and user32.GetAsyncKeyState(VK_F12) & 1):
            self.stop()
            self.set_status("Аварийная остановка по F12")
        if self.root.winfo_exists():
            self.root.after(100, self.poll_emergency_hotkey)

    def set_status(self, text: str) -> None:
        logging.info(text)
        self.root.after(0, self.status_var.set, text)
        if self.tray_icon is not None:
            try:
                self.tray_icon.title = f"{APP_NAME}: {text}"  # type: ignore[attr-defined]
            except Exception:
                logging.debug("Could not update tray title", exc_info=True)

    def open_config(self) -> None:
        if self.settings_window is not None:
            try:
                self.settings_window.deiconify()  # type: ignore[attr-defined]
                self.settings_window.lift()  # type: ignore[attr-defined]
                return
            except self.tk.TclError:
                self.settings_window = None

        try:
            config = Config.load()
        except (OSError, ValueError, json.JSONDecodeError) as error:
            self.messagebox.showerror("Настройки", str(error))
            return

        window = self.tk.Toplevel(self.root)
        self.settings_window = window
        window.title("Настройки AntiAFK Production")
        width, height = 800, min(740, self.root.winfo_screenheight() - 70)
        x = max(0, self.root.winfo_x() + (self.root.winfo_width() - width) // 2)
        y = max(0, self.root.winfo_y() + (self.root.winfo_height() - height) // 2)
        window.geometry(f"{width}x{height}+{x}+{y}")
        window.resizable(False, False)
        window.configure(background="#0b0f15")
        window.transient(self.root)

        shell = self.ttk.Frame(
            window, padding=(28, 22), style="App.TFrame")
        shell.pack(fill="both", expand=True)

        header = self.ttk.Frame(shell, style="App.TFrame")
        header.pack(fill="x")
        self.tk.Label(
            header, text="AF", width=3, height=1,
            background="#e51f55", foreground="#ffffff",
            font=("Segoe UI Black", 15), padx=4, pady=7,
        ).pack(side="left", padx=(0, 14))
        header_text = self.ttk.Frame(header, style="App.TFrame")
        header_text.pack(side="left", fill="x", expand=True)
        self.ttk.Label(
            header_text, text="Настройки AntiAFK", style="Title.TLabel",
        ).pack(anchor="w")
        self.ttk.Label(
            header_text, text="Единая конфигурация Production-версии",
            style="Subtitle.TLabel",
        ).pack(anchor="w", pady=(2, 0))
        self.tk.Label(
            header, text="PRODUCTION", background="#24151d",
            foreground="#ff668b", font=("Segoe UI Semibold", 8),
            padx=10, pady=5,
        ).pack(side="right", anchor="n", pady=(4, 0))

        info_card = self.ttk.Frame(
            shell, padding=(16, 11), style="Card.TFrame")
        info_card.pack(fill="x", pady=(18, 14))
        self.ttk.Label(
            info_card,
            text=("Все параметры меняются здесь и сохраняются локально. "
                  "Ручное редактирование файлов не требуется."),
            style="Muted.TLabel",
        ).pack(anchor="w")

        # A fixed client height keeps the tallest tab from pushing the shared
        # header and action bar outside the window on smaller displays.
        notebook = self.ttk.Notebook(shell, height=445)
        notebook.pack(fill="both", expand=True)
        variables: dict[str, object] = {}

        tabs: dict[str, tuple[tuple[str, str], ...]] = {
            "Основные": (
                ("window_title", "Заголовок окна игры"),
                ("launcher_path", "Путь к Majestic Launcher"),
                ("launcher_title", "Заголовок окна лаунчера"),
                ("auto_login", "Автоматический вход"),
                ("character_slot", "Слот персонажа (1–3)"),
                ("spawn_index", "Spawn слева (0 — первый)"),
                ("spawn_priority", "Приоритет spawn через запятую"),
                ("spawn_template_path", "Файл шаблонов spawn"),
                ("spawn_match_threshold", "Порог совпадения spawn"),
            ),
            "Тайминги": (
                ("cycle_min_seconds", "Цикл: минимум, сек"),
                ("cycle_max_seconds", "Цикл: максимум, сек"),
                ("walk_min_seconds", "Ходьба W: минимум, сек"),
                ("walk_max_seconds", "Ходьба W: максимум, сек"),
                ("turn_min_seconds", "Короткое нажатие: минимум, сек"),
                ("turn_max_seconds", "Короткое нажатие: максимум, сек"),
                ("background_min_seconds", "Просмотр: минимум, сек"),
                ("background_max_seconds", "Просмотр: максимум, сек"),
                ("tablet_open_seconds", "Ожидание планшета, сек"),
                ("marketplace_open_seconds", "Ожидание маркетплейса, сек"),
                ("timing_jitter_ratio", "Случайный разброс (0–0.5)"),
                ("restricted_retry_min_seconds", "Повтор интерфейса: минимум, сек"),
                ("restricted_retry_max_seconds", "Повтор интерфейса: максимум, сек"),
            ),
            "Контроль": (
                ("payday_check_enabled", "Проверять PayDay"),
                ("payday_check_interval_seconds", "Интервал PayDay, сек"),
                ("payday_menu_open_seconds", "Ожидание меню F2, сек"),
                ("inventory_key", "Клавиша инвентаря"),
                ("phone_close_key", "Клавиша закрытия телефона"),
                ("unknown_state_timeout_seconds", "Таймаут неизвестного экрана, сек"),
                ("diagnostic_capture_interval_seconds", "Интервал снимков, сек"),
                ("emergency_hotkey_enabled", "Аварийная остановка F12"),
            ),
            "Интерфейс": (
                ("accept_any_aspect_ratio", "Разрешить любые пропорции"),
                ("aspect_tolerance", "Допуск пропорций"),
                ("require_borderless_fullscreen", "Требовать полноэкранный в окне"),
                ("minimize_to_tray", "Показывать значок в трее"),
                ("ui_profile_mode", "Режим UI-профиля"),
                ("ui_profile_path", "Путь к UI-профилю"),
            ),
            "Telegram": (
                ("telegram_enabled", "Включить Telegram"),
                ("telegram_token", "Токен Telegram-бота"),
            ),
        }

        browse_fields = {
            "launcher_path": "launcher",
            "ui_profile_path": "json",
            "spawn_template_path": "json",
        }

        def display_value(name: str, value: object) -> str:
            if name == "spawn_priority":
                return ", ".join(value or [])  # type: ignore[arg-type]
            return str(value)

        for tab_name, entries in tabs.items():
            tab = self.ttk.Frame(
                notebook, padding=(18, 14), style="Card.TFrame")
            notebook.add(tab, text=tab_name)

            if tab_name == "Тайминги":
                # The timing section is intentionally two-column: every
                # setting stays visible without scrolling or clipping.
                tab.columnconfigure(0, weight=1)
                tab.columnconfigure(1, weight=1)
                split_at = (len(entries) + 1) // 2
                for index, (name, label) in enumerate(entries):
                    column = index // split_at
                    row = index % split_at
                    field = self.ttk.Frame(tab, style="Card.TFrame")
                    field.grid(
                        row=row, column=column, sticky="ew",
                        padx=(0, 12) if column == 0 else (12, 0),
                        pady=(0, 7))
                    self.ttk.Label(
                        field, text=label, style="Settings.TLabel",
                    ).pack(anchor="w", pady=(0, 3))
                    variable = self.tk.StringVar(
                        value=display_value(name, getattr(config, name)))
                    self.ttk.Entry(
                        field, textvariable=variable,
                    ).pack(fill="x")
                    variables[name] = variable
                continue

            tab.columnconfigure(1, weight=1)
            for row, (name, label) in enumerate(entries):
                current = getattr(config, name)
                self.ttk.Label(
                    tab, text=label, style="Settings.TLabel",
                ).grid(row=row, column=0, sticky="w", padx=(0, 16), pady=3)
                if isinstance(current, bool):
                    variable = self.tk.BooleanVar(value=current)
                    control = self.ttk.Checkbutton(
                        tab, variable=variable, style="Settings.TCheckbutton")
                    control.grid(row=row, column=1, sticky="w", pady=3)
                else:
                    variable = self.tk.StringVar(
                        value=display_value(name, current))
                    if name in ("inventory_key", "phone_close_key"):
                        control = self.ttk.Combobox(
                            tab, textvariable=variable,
                            values=INVENTORY_KEY_CHOICES,
                            state="readonly", width=34)
                    elif name in ("character_slot", "ui_profile_mode"):
                        values = (
                            ("1", "2", "3") if name == "character_slot"
                            else ("builtin", "custom", "verify"))
                        control = self.ttk.Combobox(
                            tab, textvariable=variable, values=values,
                            state="readonly", width=34)
                    else:
                        control = self.ttk.Entry(
                            tab, textvariable=variable, width=38,
                            show="•" if name == "telegram_token" else "")
                    control.grid(row=row, column=1, sticky="ew", pady=3)
                    if name in ("inventory_key", "phone_close_key"):
                        def capture_key(
                                key_variable: object = variable,
                                field_name: str = name) -> None:
                            selected = self.capture_inventory_key(
                                window,
                                str(key_variable.get()),  # type: ignore[attr-defined]
                                title=(
                                    "Клавиша инвентаря"
                                    if field_name == "inventory_key"
                                    else "Клавиша закрытия телефона"),
                            )
                            if selected is not None:
                                key_variable.set(selected)  # type: ignore[attr-defined]
                        self.ttk.Button(
                            tab, text="Нажать клавишу", command=capture_key,
                            style="Secondary.TButton",
                        ).grid(row=row, column=2, padx=(10, 0), pady=2)
                    elif name in browse_fields:
                        def browse(
                                field_name: str = name,
                                kind: str = browse_fields[name]) -> None:
                            if kind == "launcher":
                                chosen = self.filedialog.askopenfilename(
                                    parent=window,
                                    title="Выберите Majestic Launcher.exe",
                                    filetypes=(("Majestic Launcher", "*.exe"),))
                                if chosen and not is_launcher_executable(Path(chosen)):
                                    self.messagebox.showerror(
                                        "Неверный файл",
                                        "Нужно выбрать Majestic Launcher.exe.",
                                        parent=window)
                                    return
                            else:
                                chosen = self.filedialog.askopenfilename(
                                    parent=window, title="Выберите JSON-файл",
                                    filetypes=(("JSON", "*.json"),))
                            if chosen:
                                variable_for_field = variables.get(field_name)
                                if variable_for_field is not None:
                                    variable_for_field.set(chosen)  # type: ignore[attr-defined]
                        self.ttk.Button(
                            tab, text="Обзор", command=browse,
                            style="Secondary.TButton",
                        ).grid(row=row, column=2, padx=(10, 0), pady=2)
                variables[name] = variable

        protection = self.ttk.Frame(
            notebook, padding=(18, 14), style="Card.TFrame")
        notebook.add(protection, text="Защита")
        self.ttk.Label(
            protection,
            text=("Защитные датчики (JSON-массив). Пустое поле отключает "
                  "пользовательские датчики."),
            style="Settings.TLabel",
        ).pack(anchor="w", pady=(0, 8))
        safety_text = self.tk.Text(
            protection, height=18, wrap="word", undo=True,
            background="#0f141b", foreground="#e3e8ef",
            insertbackground="#ffffff", relief="flat",
            selectbackground="#e51f55", selectforeground="#ffffff",
            font=("Consolas", 9), padx=10, pady=10)
        safety_text.pack(fill="both", expand=True)
        if config.safety_probes:
            safety_text.insert(
                "1.0", json.dumps(
                    config.safety_probes, ensure_ascii=False, indent=2))

        def close_window() -> None:
            self.settings_window = None
            window.destroy()

        def save_settings() -> None:
            raw = config.as_dict()
            try:
                for name, variable in variables.items():
                    current = raw[name]
                    value = variable.get()  # type: ignore[attr-defined]
                    if name == "spawn_priority":
                        parsed = [
                            item.strip() for item in str(value).split(",")
                            if item.strip()]
                        raw[name] = parsed or None
                    elif isinstance(current, bool):
                        raw[name] = bool(value)
                    elif isinstance(current, int):
                        raw[name] = int(str(value).strip())
                    elif isinstance(current, float):
                        raw[name] = float(str(value).strip().replace(",", "."))
                    else:
                        raw[name] = str(value).strip()
                safety_value = safety_text.get("1.0", "end").strip()
                raw["safety_probes"] = (
                    json.loads(safety_value) if safety_value else None)
                raw["inventory_key_confirmed"] = True
                updated = Config(**raw)
                updated.validate()
                updated.save()
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                self.messagebox.showerror(
                    "Ошибка настроек", str(error), parent=window)
                return
            self.config = updated
            self.set_status(
                "Настройки сохранены; применятся при следующем запуске AntiAFK")
            self.messagebox.showinfo(
                "Настройки сохранены",
                "Параметры сохранены. Остановите и снова запустите AntiAFK, "
                "чтобы применить их. Для изменения Telegram перезапустите "
                "приложение.",
                parent=window)
            close_window()

        buttons = self.ttk.Frame(shell, style="App.TFrame")
        buttons.pack(fill="x", side="bottom", pady=(14, 0), before=notebook)
        self.ttk.Button(
            buttons, text="Отмена", command=close_window,
            style="Secondary.TButton",
        ).pack(side="right")
        self.ttk.Button(
            buttons, text="Сохранить настройки", command=save_settings,
            style="Accent.TButton",
        ).pack(side="right", padx=(0, 10))
        window.protocol("WM_DELETE_WINDOW", close_window)
        window.grab_set()

    def open_profile(self) -> None:
        if not CUSTOM_PROFILE_PATH.exists():
            UiProfile.majestic().save(CUSTOM_PROFILE_PATH)
        os.startfile(CUSTOM_PROFILE_PATH)  # type: ignore[attr-defined]
        self.messagebox.showinfo(
            "Профиль интерфейса",
            "Профиль открыт. После изменения нажмите «Настройки», на вкладке "
            "«Интерфейс» выберите файл в поле «Путь к UI-профилю», установите "
            "режим custom или verify и перезапустите программу.")

    def start_learning(self) -> None:
        if self.thread and self.thread.is_alive():
            self.messagebox.showwarning(
                "Обучение", "Сначала остановите автоматизацию.")
            return
        if self.learning and not self.learning.completed:
            restart = self.messagebox.askyesno(
                "Обучение", "Текущее обучение не завершено. Начать заново?")
            if not restart:
                return
        self.learning = GuidedLearning(Config.load())
        self.learning_var.set(self.learning.instruction)
        self.messagebox.showinfo(
            "Обучение",
            "Вручную проходите путь, следуя подсказкам в главном окне. "
            "На каждом шаге наведите курсор на указанный элемент и нажмите F8. "
            "Программа сохранит точку, цвет и снимок окна.")

    def start_spawn_training(self) -> None:
        if self.thread and self.thread.is_alive():
            self.messagebox.showwarning(
                "Обучение spawn", "Сначала остановите автоматизацию.")
            return
        label = self.simpledialog.askstring(
            "Обучение spawn",
            "Введите имя точки, например personal_house или family_office:")
        if not label:
            return
        self.pending_spawn_label = label.strip()
        self.learning_var.set(
            f"Откройте экран spawn, наведите курсор на иконку "
            f"{self.pending_spawn_label} и нажмите F9.")

    def capture_spawn_template(self) -> str:
        config = Config.load()
        controller = WindowsController(config.window_title)
        game = controller.find_game()
        if game is None:
            return "Окно игры не найдено; повторите F9 после его открытия."
        cursor = POINT()
        if not user32.GetCursorPos(ctypes.byref(cursor)):
            return "Не удалось прочитать положение курсора."
        if not (game.left <= cursor.x < game.left + game.width
                and game.top <= cursor.y < game.top + game.height):
            return "Курсор должен находиться на spawn-иконке внутри игры."
        profile = UiProfile.load(
            "" if config.ui_profile_mode == "builtin" else config.ui_profile_path)
        radius = max(
            6,
            round(profile.spawn_radius * game.width
                  / profile.base_width * 0.72))
        signature = sample_signature(
            controller.pixel, cursor.x, cursor.y, radius)
        store = SpawnTemplateStore(Path(config.spawn_template_path).expanduser())
        store.add(self.pending_spawn_label, signature)
        label = self.pending_spawn_label
        self.pending_spawn_label = ""
        return f"Шаблон spawn «{label}» сохранён. Можно обучить следующий."

    def show_log(self) -> None:
        if self.log_window is not None:
            try:
                self.log_window.deiconify()  # type: ignore[attr-defined]
                self.log_window.lift()  # type: ignore[attr-defined]
                return
            except self.tk.TclError:
                self.log_window = None
        window = self.tk.Toplevel(self.root)
        window.title("Живой журнал Anti-AFK")
        window.geometry("850x480")
        text = self.tk.Text(
            window, wrap="none", state="disabled",
            font=("Consolas", 10), background="#111111", foreground="#eeeeee")
        text.pack(fill="both", expand=True)
        self.log_window = window

        def refresh() -> None:
            if not window.winfo_exists():
                return
            lines: list[str] = []
            if LOG_PATH.is_file():
                try:
                    lines = LOG_PATH.read_text(
                        encoding="utf-8", errors="replace").splitlines()[-500:]
                except OSError:
                    lines = ["Не удалось прочитать anti_afk.log"]
            text.configure(state="normal")
            text.delete("1.0", "end")
            text.insert("end", "\n".join(lines))
            text.see("end")
            text.configure(state="disabled")
            window.after(1000, refresh)

        def closed() -> None:
            self.log_window = None
            window.destroy()

        window.protocol("WM_DELETE_WINDOW", closed)
        refresh()

    def start_tray(self) -> None:
        if not self.config.minimize_to_tray:
            return
        try:
            import pystray
            from PIL import Image, ImageDraw
        except ImportError:
            logging.info(
                "Tray disabled: install optional dependencies from requirements.txt")
            return
        image = Image.new("RGB", (64, 64), "#20242a")
        draw = ImageDraw.Draw(image)
        draw.ellipse((9, 9, 55, 55), fill="#37b26c")
        draw.rectangle((29, 19, 35, 45), fill="white")
        menu = pystray.Menu(
            pystray.MenuItem(
                "Показать", lambda _icon, _item: self.root.after(0, self.show_main)),
            pystray.MenuItem(
                "Запустить", lambda _icon, _item: self.root.after(0, self.start)),
            pystray.MenuItem(
                "Остановить", lambda _icon, _item: self.root.after(0, self.stop)),
            pystray.MenuItem(
                "Живой лог", lambda _icon, _item: self.root.after(0, self.show_log)),
            pystray.MenuItem(
                "Выход", lambda _icon, _item: self.root.after(0, self.exit_app)),
        )
        self.tray_icon = pystray.Icon("anti-afk", image, APP_NAME, menu)
        self.tray_icon.run_detached()

    def show_main(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def on_window_close(self) -> None:
        self.exit_app()

    def exit_app(self) -> None:
        if self.exiting:
            return
        self.exiting = True
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()  # type: ignore[attr-defined]
            except Exception:
                logging.debug("Could not stop tray", exc_info=True)
            self.tray_icon = None
        self.close()

    def close(self) -> None:
        self.telegram.stop()
        self.stop()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def main() -> int:
    logging.basicConfig(
        filename=LOG_PATH,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        encoding="utf-8",
    )
    if sys.platform != "win32":
        print("Anti-AFK работает только в Windows 10/11.", file=sys.stderr)
        return 1
    Application().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
