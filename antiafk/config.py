"""Validated application configuration and launcher discovery."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, fields
from pathlib import Path

from .paths import CONFIG_PATH
from .profiles import UiProfile


SPECIAL_KEY_NAMES = (
    "TAB", "SPACE", "ENTER", "BACKSPACE", "SHIFT", "CTRL", "ALT",
    "CAPSLOCK", "ESCAPE", "PAUSE", "PAGEUP", "PAGEDOWN", "END", "HOME",
    "LEFT", "UP", "RIGHT", "DOWN", "PRINTSCREEN", "INSERT", "DELETE",
    "LWIN", "RWIN", "MENU",
    "NUMPAD0", "NUMPAD1", "NUMPAD2", "NUMPAD3", "NUMPAD4",
    "NUMPAD5", "NUMPAD6", "NUMPAD7", "NUMPAD8", "NUMPAD9",
    "MULTIPLY", "ADD", "SUBTRACT", "DECIMAL", "DIVIDE", "NUMLOCK",
    "SCROLLLOCK",
    "F1", "F2", "F3", "F4", "F5", "F6", "F7", "F8", "F9", "F10",
    "F11", "F12",
)


def is_supported_key_name(name: str) -> bool:
    normalized = name.strip().upper()
    return (
        len(normalized) == 1
        and normalized.isascii()
        and normalized.isalnum()
    ) or normalized in SPECIAL_KEY_NAMES


@dataclass(frozen=True)
class Config:
    window_title: str = "Majestic Multiplayer"
    launcher_path: str = ""
    launcher_title: str = "Majestic Launcher"
    cycle_min_seconds: float = 120.0
    cycle_max_seconds: float = 180.0
    walk_min_seconds: float = 1.5
    walk_max_seconds: float = 2.5
    turn_min_seconds: float = 0.08
    turn_max_seconds: float = 0.18
    background_min_seconds: float = 25.0
    background_max_seconds: float = 30.0
    restricted_retry_min_seconds: float = 45.0
    restricted_retry_max_seconds: float = 75.0
    tablet_open_seconds: float = 1.5
    marketplace_open_seconds: float = 4.5
    timing_jitter_ratio: float = 0.2
    payday_check_enabled: bool = True
    payday_check_interval_seconds: float = 600.0
    payday_menu_open_seconds: float = 1.5
    inventory_key: str = "I"
    inventory_key_confirmed: bool = False
    phone_close_key: str = "PAGEUP"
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
            (self.restricted_retry_min_seconds,
             self.restricted_retry_max_seconds, "restricted_retry"),
        ):
            if minimum <= 0 or maximum < minimum:
                raise ValueError(f"Некорректный диапазон {name}: {minimum}..{maximum}")
        if self.cycle_max_seconds > 180:
            raise ValueError(
                "cycle_max_seconds не может превышать 180 секунд: "
                "более длинная пауза может отключить AntiAFK")
        if not 0 < self.aspect_tolerance < 0.2:
            raise ValueError("aspect_tolerance должен быть между 0 и 0.2")
        if not 0 <= self.timing_jitter_ratio <= 0.5:
            raise ValueError("timing_jitter_ratio должен быть между 0 и 0.5")
        if self.payday_check_enabled and self.payday_check_interval_seconds < 60:
            raise ValueError(
                "payday_check_interval_seconds должен быть не меньше 60")
        if self.payday_menu_open_seconds <= 0:
            raise ValueError("payday_menu_open_seconds должен быть больше нуля")
        inventory_key = self.inventory_key.strip().upper()
        if not is_supported_key_name(inventory_key):
            raise ValueError(
                "inventory_key: выберите поддерживаемую клавишу в настройках")
        phone_close_key = self.phone_close_key.strip().upper()
        if not is_supported_key_name(phone_close_key):
            raise ValueError(
                "phone_close_key: выберите поддерживаемую клавишу в настройках")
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
            raise ValueError("Для custom/verify нужно указать ui_profile_path")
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
            config.save(path)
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

    def save(self, path: Path = CONFIG_PATH) -> None:
        path.write_text(
            json.dumps(self.as_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")


LAUNCHER_EXECUTABLE_NAMES = (
    "Majestic Launcher.exe",
    "MajesticLauncher.exe",
)


def is_launcher_executable(path: Path) -> bool:
    try:
        return (
            path.is_file()
            and path.name.casefold()
            in {name.casefold() for name in LAUNCHER_EXECUTABLE_NAMES}
        )
    except OSError:
        return False


def discover_launcher_path(
        configured_path: str = "",
        search_roots: list[Path] | None = None,
) -> Path | None:
    """Find Majestic Launcher in common install locations without a full scan."""
    candidates: list[Path] = []
    if configured_path.strip():
        candidates.append(Path(configured_path).expanduser())

    roots = search_roots
    if roots is None:
        roots = []
        for variable in (
            "LOCALAPPDATA", "APPDATA", "ProgramFiles", "ProgramFiles(x86)",
            "ProgramData", "USERPROFILE",
        ):
            value = os.environ.get(variable, "").strip()
            if value:
                root = Path(value)
                if root not in roots:
                    roots.append(root)
        for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            drive = Path(f"{letter}:\\")
            if drive.exists():
                roots.extend((drive / "Games", drive))

    relative_directories = (
        Path("MajesticLauncher"),
        Path("Majestic Launcher"),
        Path("Programs") / "Majestic Launcher",
        Path("Games") / "Majestic Launcher",
        Path("Desktop") / "Majestic Launcher",
        Path("Downloads") / "Majestic Launcher",
    )
    for root in roots:
        for directory in relative_directories:
            for executable in LAUNCHER_EXECUTABLE_NAMES:
                candidates.append(root / directory / executable)
        for executable in LAUNCHER_EXECUTABLE_NAMES:
            candidates.append(root / executable)

    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).casefold()
        if key in seen:
            continue
        seen.add(key)
        try:
            if is_launcher_executable(candidate):
                return candidate.resolve()
        except OSError:
            continue
    return None
