from __future__ import annotations

import ctypes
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
from dataclasses import dataclass, fields
from enum import Enum
from pathlib import Path
from typing import Callable

from .profiles import UiProfile
from .spawn import SpawnTemplateStore, sample_signature
from .telegram import BotResult, TelegramController


APP_NAME = "Anti-AFK Universal"
PROJECT_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parent.parent
)
CONFIG_PATH = PROJECT_DIR / "config.json"
LOG_PATH = PROJECT_DIR / "anti_afk.log"
TELEGRAM_BINDING_PATH = PROJECT_DIR / "telegram_binding.json"
DIAGNOSTICS_DIR = PROJECT_DIR / "diagnostics"
CUSTOM_PROFILE_PATH = PROJECT_DIR / "ui_profile.json"


@dataclass(frozen=True)
class Config:
    window_title: str = "Majestic Multiplayer"
    launcher_path: str = ""
    launcher_title: str = "Majestic Launcher"
    cycle_min_seconds: float = 180.0
    cycle_max_seconds: float = 360.0
    walk_min_seconds: float = 1.2
    walk_max_seconds: float = 2.2
    turn_min_seconds: float = 0.12
    turn_max_seconds: float = 0.28
    background_min_seconds: float = 25.0
    background_max_seconds: float = 30.0
    tablet_open_seconds: float = 1.5
    marketplace_open_seconds: float = 4.5
    auto_login: bool = True
    character_slot: int = 1
    spawn_index: int = 0
    aspect_tolerance: float = 0.025
    accept_any_aspect_ratio: bool = True
    require_borderless_fullscreen: bool = True
    telegram_enabled: bool = False
    telegram_token: str = ""
    emergency_hotkey_enabled: bool = True
    unknown_state_timeout_seconds: float = 120.0
    diagnostic_capture_interval_seconds: float = 30.0
    ui_profile_path: str = ""
    ui_profile_mode: str = "builtin"
    spawn_priority: list[str] | None = None
    spawn_template_path: str = "spawn_templates.json"
    spawn_match_threshold: float = 0.18
    minimize_to_tray: bool = True
    safety_probes: list[dict[str, object]] | None = None

    def validate(self) -> None:
        if not self.window_title.strip():
            raise ValueError("window_title не может быть пустым")
        for minimum, maximum, name in (
            (self.cycle_min_seconds, self.cycle_max_seconds, "cycle"),
            (self.walk_min_seconds, self.walk_max_seconds, "walk"),
            (self.turn_min_seconds, self.turn_max_seconds, "turn"),
            (self.background_min_seconds, self.background_max_seconds, "background"),
        ):
            if minimum <= 0 or maximum < minimum:
                raise ValueError(f"Некорректный диапазон {name}: {minimum}..{maximum}")
        if not 0 < self.aspect_tolerance < 0.2:
            raise ValueError("aspect_tolerance должен быть между 0 и 0.2")
        if self.character_slot not in (1, 2, 3):
            raise ValueError("character_slot должен быть 1, 2 или 3")
        if self.spawn_index < 0:
            raise ValueError("spawn_index не может быть отрицательным")
        if self.telegram_enabled and not self.telegram_token.strip():
            raise ValueError(
                "Для telegram_enabled=true нужно указать telegram_token")
        if self.unknown_state_timeout_seconds <= 0:
            raise ValueError("unknown_state_timeout_seconds должен быть больше нуля")
        if self.diagnostic_capture_interval_seconds <= 0:
            raise ValueError(
                "diagnostic_capture_interval_seconds должен быть больше нуля")
        if self.ui_profile_mode not in ("builtin", "custom", "verify"):
            raise ValueError("ui_profile_mode: допустимы builtin, custom, verify")
        if self.ui_profile_mode != "builtin" and not self.ui_profile_path.strip():
            raise ValueError(
                "Для custom/verify нужно указать ui_profile_path")
        UiProfile.load(
            "" if self.ui_profile_mode == "builtin" else self.ui_profile_path)
        if not 0 < self.spawn_match_threshold <= 1:
            raise ValueError("spawn_match_threshold должен быть от 0 до 1")
        for index, probe in enumerate(self.safety_probes or []):
            required = {"label", "point", "color"}
            if not required.issubset(probe):
                raise ValueError(f"safety_probes[{index}] содержит не все поля")
            point = probe["point"]
            color = probe["color"]
            if not isinstance(point, list) or len(point) != 2:
                raise ValueError(f"safety_probes[{index}].point должен быть [x, y]")
            if not isinstance(color, list) or len(color) != 3:
                raise ValueError(f"safety_probes[{index}].color должен быть [r, g, b]")

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        if not path.exists():
            config = cls()
            path.write_text(
                json.dumps(config.as_dict(), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return config
        raw = json.loads(path.read_text(encoding="utf-8"))
        known = {item.name for item in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            raise ValueError(f"Неизвестные параметры: {', '.join(sorted(unknown))}")
        config = cls(**raw)
        config.validate()
        return config

    def as_dict(self) -> dict[str, object]:
        return {item.name: getattr(self, item.name) for item in fields(self)}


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
    ERROR = "ошибка"


def is_four_by_three(width: int, height: int, tolerance: float = 0.025) -> bool:
    return width > 0 and height > 0 and abs(width / height - 4 / 3) <= tolerance


def scale_point(x: int, y: int, width: int, height: int) -> tuple[int, int]:
    """Scale a point measured on the original 1920×1080 UI to a game client."""
    return round(x * width / 1920), round(y * height / 1080)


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
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_SCANCODE = 0x0008
    MAPVK_VK_TO_VSC = 0
    WM_MOUSEMOVE = 0x0200
    WM_LBUTTONDOWN = 0x0201
    WM_LBUTTONUP = 0x0202
    MK_LBUTTON = 0x0001

    VK_W = 0x57
    VK_A = 0x41
    VK_D = 0x44
    VK_S = 0x53
    VK_C = 0x43
    VK_ESCAPE = 0x1B
    VK_DOWN = 0x28
    VK_F8 = 0x77
    VK_F9 = 0x78
    VK_F12 = 0x7B
    SRCCOPY = 0x00CC0020
    DIB_RGB_COLORS = 0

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
        return self.find_window(self.title_fragment)

    def find_window(self, title_fragment: str) -> WindowInfo | None:
        matches: list[WindowInfo] = []
        wanted = title_fragment.casefold()

        @EnumWindowsProc
        def visitor(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            title = buffer.value
            if wanted not in title.casefold():
                return True
            rect = RECT()
            if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
                return True
            width, height = rect.right - rect.left, rect.bottom - rect.top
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
        flags = KEYEVENTF_SCANCODE | (KEYEVENTF_KEYUP if key_up else 0)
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
        self.last_category = -1
        self.launcher_process_started = False
        self.launcher_login_sent = False
        self.force_cycle_event = threading.Event()
        self.state = EngineState.STOPPED
        self.last_error = ""
        self.unknown_since: float | None = None
        self.last_diagnostic_capture = 0.0
        self.latest_screenshot: Path | None = None

    def stop(self) -> None:
        self.stop_event.set()
        self.force_cycle_event.set()
        self.controller.release_all()

    def force_cycle(self) -> None:
        self.force_cycle_event.set()

    def snapshot(self) -> str:
        message = f"Состояние: {self.state.value}"
        if self.last_error:
            message += f"\nПоследняя ошибка: {self.last_error}"
        return message

    def _set_state(self, state: EngineState, message: str) -> None:
        self.state = state
        self.status(message)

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
                if not self._is_in_world(game) and not self._is_marketplace(game):
                    self._set_state(
                        EngineState.LOADING,
                        "Игра загружается или экран пока не распознан")
                    if self._handle_unknown_state(game):
                        break
                    self.stop_event.wait(2)
                    continue
                self.unknown_since = None
                if not self.marketplace_ready:
                    if not self._is_marketplace(game):
                        self._recover_marketplace(game)
                    self.marketplace_ready = True
                self.state = EngineState.MARKETPLACE
                self._perform_cycle(game)
            except OSError as error:
                logging.exception("Ошибка Win32")
                self.last_error = str(error)
                self._set_state(EngineState.ERROR, f"Ошибка ввода: {error}")
                self.controller.release_all()
                self.stop_event.wait(3)
        if self.state != EngineState.ERROR:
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

        ad_x = random.randint(*sorted((
            scale_point(314, 125, game.width, game.height)[0],
            scale_point(1881, 988, game.width, game.height)[0],
        )))
        ad_y = random.randint(*sorted((
            scale_point(314, 125, game.width, game.height)[1],
            scale_point(1881, 988, game.width, game.height)[1],
        )))
        self.status("Маркетплейс: просмотр объявления")
        self.controller.background_click(game.handle, ad_x, ad_y)
        if self._wait_background():
            return

        self.force_cycle_event.clear()
        previous = self.controller.foreground_window()
        self._set_state(
            EngineState.ACTIVE_CYCLE,
            f"Активный цикл: {game.width}×{game.height}")
        if not self.controller.focus(game.handle):
            self.status("Windows не разрешила активировать игру")
            self.stop_event.wait(3)
            return
        if self.stop_event.wait(0.35):
            return
        try:
            self._press(VK_ESCAPE)
            self._press(VK_ESCAPE)
            self._press(VK_ESCAPE)
            if self._is_profile_color(game, "map_probe", "map"):
                self._press(VK_ESCAPE)
            for gap in (5.0, 4.0):
                self._hold(VK_W, random.uniform(
                    self.config.walk_min_seconds, self.config.walk_max_seconds))
                self._turn_sequence(gap)
            self._recover_marketplace(game)
        finally:
            self.controller.release_all()
            if previous != game.handle:
                self.controller.restore_window(previous)
        delay = random.uniform(
            self.config.cycle_min_seconds, self.config.cycle_max_seconds)
        self._set_state(
            EngineState.SLEEPING,
            f"Следующий цикл через {delay / 60:.1f} мин")
        deadline = time.monotonic() + delay
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            wait = max(0.0, min(1.0, deadline - time.monotonic()))
            if self.force_cycle_event.wait(wait):
                self.force_cycle_event.clear()
                break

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

    def _turn_sequence(self, gap: float) -> None:
        for key in (VK_A, VK_S, VK_C):
            self._hold(key, random.uniform(
                self.config.turn_min_seconds, self.config.turn_max_seconds))
            if key != VK_C and self.stop_event.wait(
                    max(0.1, random.uniform(gap - 0.5, gap + 0.5))):
                return

    def _recover_marketplace(self, game: WindowInfo) -> None:
        if self.stop_event.is_set() or not self.controller.focus(game.handle):
            return
        self.stop_event.wait(0.35)
        self.status("Открываю планшет и маркетплейс")
        self._press(VK_DOWN)
        if self.stop_event.wait(self.config.tablet_open_seconds):
            return
        self.controller.click_client(
            game.handle,
            *self.profile.point("screen_center", game.width, game.height))
        if self.stop_event.wait(1.0):
            return
        self.controller.click_client(
            game.handle,
            *self.profile.point("marketplace_icon", game.width, game.height))
        self.stop_event.wait(self.config.marketplace_open_seconds)
        self._close_warning(game)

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
                    self.stop_event.wait(1.0)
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
                choice, label = self._choose_spawn(game, centers)
                self.status(
                    f"Выбираю spawn {choice + 1} из {len(centers)}"
                    + (f" ({label})" if label else ""))
                self.controller.click_client(
                    game.handle, centers[choice],
                    self.profile.point("spawn_center", game.width, game.height)[1])
                self.stop_event.wait(4)
                return True
            self.stop_event.wait(0.5)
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
                "hud_probe", "После появления в мире наведите курсор на цветной HUD-индикатор",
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
        from tkinter import messagebox, simpledialog, ttk

        self.tk = tk
        self.messagebox = messagebox
        self.simpledialog = simpledialog
        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("500x370")
        self.root.resizable(False, False)
        self.status_var = tk.StringVar(value="Готово")
        self.telegram_var = tk.StringVar(value="Telegram отключён")
        self.learning_var = tk.StringVar(value="")
        self.engine: AntiAfkEngine | None = None
        self.thread: threading.Thread | None = None
        self.learning: GuidedLearning | None = None
        self.pending_spawn_label = ""
        self.tray_icon: object | None = None
        self.log_window: object | None = None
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
                "diagnostics": self.remote_diagnostics,
            },
        )

        frame = ttk.Frame(self.root, padding=20)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=APP_NAME, font=("Segoe UI", 17, "bold")).pack(anchor="w")
        ttk.Label(
            frame,
            text="Majestic RP · полноэкранный в окне · любые пропорции экрана",
            wraplength=460,
        ).pack(anchor="w", pady=(4, 18))
        ttk.Label(frame, textvariable=self.status_var, wraplength=460).pack(anchor="w")
        ttk.Label(
            frame, textvariable=self.telegram_var, wraplength=460,
            foreground="#555555",
        ).pack(anchor="w", pady=(10, 0))
        ttk.Label(
            frame, textvariable=self.learning_var, wraplength=460,
            foreground="#7a3e00",
        ).pack(anchor="w", pady=(6, 0))
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(20, 0))
        self.start_button = ttk.Button(buttons, text="Запустить", command=self.start)
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            buttons, text="Остановить", command=self.stop, state="disabled")
        self.stop_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="Настройки", command=self.open_config).pack(side="right")
        advanced = ttk.Frame(frame)
        advanced.pack(fill="x", pady=(10, 0))
        ttk.Button(
            advanced, text="Обучение маршрута", command=self.start_learning,
        ).pack(side="left")
        ttk.Button(
            advanced, text="Обучить spawn", command=self.start_spawn_training,
        ).pack(side="left", padx=8)
        ttk.Button(
            advanced, text="Профиль", command=self.open_profile,
        ).pack(side="right")
        ttk.Button(
            advanced, text="Telegram", command=self.show_telegram,
        ).pack(side="right", padx=8)
        ttk.Button(
            advanced, text="Лог", command=self.show_log,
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
            self.engine = AntiAfkEngine(config, self.set_status)
        except Exception as error:
            self.messagebox.showerror(APP_NAME, str(error))
            return
        self.start_button.configure(state="disabled")
        self.stop_button.configure(state="normal")
        self.thread = threading.Thread(target=self._run_engine, daemon=True)
        self.thread.start()

    def _run_engine(self) -> None:
        assert self.engine is not None
        try:
            self.engine.run()
        except Exception as error:
            logging.exception("Необработанная ошибка")
            self.set_status(f"Ошибка: {error}")
        finally:
            self.root.after(0, lambda: self.start_button.configure(state="normal"))
            self.root.after(0, lambda: self.stop_button.configure(state="disabled"))

    def stop(self) -> None:
        if self.engine:
            self.engine.stop()

    def remote_start(self) -> BotResult:
        self.root.after(0, self.start)
        return BotResult("Команда запуска принята.")

    def remote_stop(self) -> BotResult:
        self.root.after(0, self.stop)
        return BotResult("Команда остановки принята.")

    def remote_status(self) -> BotResult:
        if self.engine is None:
            return BotResult("Состояние: остановлено")
        return BotResult(self.engine.snapshot())

    def remote_cycle(self) -> BotResult:
        if self.engine is None or not self.thread or not self.thread.is_alive():
            return BotResult("Anti-AFK не запущен.")
        self.engine.force_cycle()
        return BotResult("Ближайшее ожидание будет пропущено.")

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
        return BotResult("Диагностический архив сформирован.", archive)

    def show_telegram(self) -> None:
        if not self.config.telegram_enabled:
            self.messagebox.showinfo(
                "Telegram",
                "Telegram отключён. Укажите telegram_token и установите "
                "telegram_enabled=true в config.json, затем перезапустите программу.")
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

    @staticmethod
    def open_config() -> None:
        Config.load()
        os.startfile(CONFIG_PATH)  # type: ignore[attr-defined]

    def open_profile(self) -> None:
        if not CUSTOM_PROFILE_PATH.exists():
            UiProfile.majestic().save(CUSTOM_PROFILE_PATH)
        os.startfile(CUSTOM_PROFILE_PATH)  # type: ignore[attr-defined]
        self.messagebox.showinfo(
            "Профиль интерфейса",
            "Профиль открыт. После изменения укажите в config.json:\n"
            '"ui_profile_path": "ui_profile.json"\n\n'
            "Затем перезапустите программу.")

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
        if self.tray_icon is not None and not self.exiting:
            self.root.withdraw()
            return
        self.exit_app()

    def exit_app(self) -> None:
        self.exiting = True
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()  # type: ignore[attr-defined]
            except Exception:
                logging.debug("Could not stop tray", exc_info=True)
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
