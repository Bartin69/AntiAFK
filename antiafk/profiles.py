from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_POINTS: dict[str, tuple[int, int]] = {
    "pre_start_probe": (634, 216),
    "screen_center": (960, 540),
    "character_select_probe": (1870, 52),
    "character_1": (594, 933),
    "character_1_confirm": (593, 993),
    "character_2": (982, 929),
    "character_2_confirm": (959, 993),
    "character_3": (1333, 927),
    "character_3_confirm": (1323, 993),
    "character_3_locked_probe": (1226, 1000),
    # Current Majestic HUD: stable white pixel inside the top-right logo.
    # The former (1888, 25) probe now lands on the world background.
    "hud_probe": (1823, 27),
    "map_probe": (512, 120),
    # Current GTA pause map at 1920x1080: the selected Map tab is a wide
    # light strip, while the Information tab and map canvas stay dark.
    "map_selected_left_probe": (100, 230),
    "map_selected_right_probe": (600, 230),
    "map_information_probe": (960, 230),
    "map_canvas_probe": (1000, 250),
    "pause_information_left_probe": (760, 230),
    "pause_information_right_probe": (1200, 230),
    "pause_settings_left_probe": (1400, 230),
    "pause_settings_right_probe": (1800, 230),
    "marketplace_probe": (1770, 34),
    "marketplace_icon": (1224, 167),
    "warning_probe_start": (770, 436),
    "warning_probe_end": (781, 439),
    "warning_close": (1084, 630),
    "spawn_center": (960, 965),
    # F2 menu. These points are stable even when another accordion section is
    # open; the Character header is always the first row.
    "payday_character": (150, 111),
    "payday_character_chevron_top": (254, 109),
    "payday_character_chevron_bottom": (254, 113),
    "payday_main": (163, 165),
    # Windows scheduled-shutdown notification shown over a fullscreen game.
    "shutdown_notice_left_probe": (650, 440),
    "shutdown_notice_center_probe": (960, 540),
    "shutdown_notice_right_probe": (1280, 600),
    "shutdown_notice_button_probe": (1230, 580),
    "shutdown_notice_close": (1230, 580),
    # Explicit hospital modal: "БОЛЬНИЦА — Вы хотите встать с кровати?"
    "hospital_background_top_probe": (940, 450),
    "hospital_background_center_probe": (960, 520),
    "hospital_left_button_probe": (800, 580),
    "hospital_right_button_probe": (1050, 580),
    "hospital_outside_left_probe": (690, 500),
    "hospital_outside_right_probe": (1230, 500),
    # Phone/tablet opened on the right side (including advert chat/call UI).
    "phone_left_border_probe": (1580, 400),
    "phone_right_border_probe": (1880, 540),
    "phone_screen_top_probe": (1700, 500),
    "phone_screen_center_probe": (1700, 900),
    "phone_screen_bottom_probe": (1700, 1000),
    # Explicit Denver 'connection lost' modal.
    "disconnect_modal_probe": (960, 860),
    "disconnect_button_probe": (900, 930),
    "disconnect_icon_probe": (710, 846),
    "disconnect_outside_left_probe": (650, 900),
    "disconnect_outside_right_probe": (1250, 900),
}

DEFAULT_COLORS: dict[str, tuple[int, int, int, int]] = {
    "pre_start": (0xFF, 0x00, 0x7E, 40),
    "character_select": (0xE8, 0x1C, 0x5A, 40),
    "character_3_locked": (0xE8, 0x1C, 0x5A, 30),
    "hud": (0xFF, 0xFF, 0xFF, 35),
    "map": (0xE0, 0x14, 0x6E, 30),
}

DEFAULT_LAUNCHER_POINTS: dict[str, tuple[int, int]] = {
    "project": (50, 132),
    "login": (540, 317),
}


@dataclass(frozen=True)
class UiProfile:
    name: str
    base_width: int
    base_height: int
    points: dict[str, tuple[int, int]]
    colors: dict[str, tuple[int, int, int, int]]
    spawn_pitch: int = 96
    spawn_radius: int = 30
    launcher_base_width: int = 1160
    launcher_base_height: int = 737
    launcher_points: dict[str, tuple[int, int]] | None = None

    @classmethod
    def majestic(cls) -> "UiProfile":
        return cls(
            name="majestic",
            base_width=1920,
            base_height=1080,
            points=dict(DEFAULT_POINTS),
            colors=dict(DEFAULT_COLORS),
            launcher_points=dict(DEFAULT_LAUNCHER_POINTS),
        )

    @classmethod
    def load(cls, path_value: str) -> "UiProfile":
        default = cls.majestic()
        if not path_value.strip():
            return default
        path = Path(path_value).expanduser()
        raw = json.loads(path.read_text(encoding="utf-8"))
        points = dict(default.points)
        for name, value in raw.get("points", {}).items():
            points[str(name)] = _point(value, f"points.{name}")
        colors = dict(default.colors)
        for name, value in raw.get("colors", {}).items():
            colors[str(name)] = _color(value, f"colors.{name}")
        launcher_points = dict(default.launcher_points or DEFAULT_LAUNCHER_POINTS)
        for name, value in raw.get("launcher_points", {}).items():
            launcher_points[str(name)] = _point(value, f"launcher_points.{name}")
        profile = cls(
            name=str(raw.get("name", path.stem)),
            base_width=int(raw.get("base_width", default.base_width)),
            base_height=int(raw.get("base_height", default.base_height)),
            points=points,
            colors=colors,
            spawn_pitch=int(raw.get("spawn_pitch", default.spawn_pitch)),
            spawn_radius=int(raw.get("spawn_radius", default.spawn_radius)),
            launcher_base_width=int(raw.get(
                "launcher_base_width", default.launcher_base_width)),
            launcher_base_height=int(raw.get(
                "launcher_base_height", default.launcher_base_height)),
            launcher_points=launcher_points,
        )
        profile.validate()
        return profile

    def validate(self) -> None:
        if self.base_width <= 0 or self.base_height <= 0:
            raise ValueError("Размер эталонного профиля должен быть положительным")
        missing_points = set(DEFAULT_POINTS) - set(self.points)
        missing_colors = set(DEFAULT_COLORS) - set(self.colors)
        if missing_points or missing_colors:
            raise ValueError(
                "Профиль неполный: "
                f"points={sorted(missing_points)}, colors={sorted(missing_colors)}")
        if self.spawn_pitch <= 0 or self.spawn_radius <= 0:
            raise ValueError("Параметры spawn должны быть положительными")
        if self.launcher_base_width <= 0 or self.launcher_base_height <= 0:
            raise ValueError("Размер профиля лаунчера должен быть положительным")
        if set(DEFAULT_LAUNCHER_POINTS) - set(self.launcher_points or {}):
            raise ValueError("Профиль не содержит точек лаунчера")

    def point(self, name: str, width: int, height: int) -> tuple[int, int]:
        x, y = self.points[name]
        return (
            round(x * width / self.base_width),
            round(y * height / self.base_height),
        )

    def color(self, name: str) -> tuple[tuple[int, int, int], int]:
        r, g, b, tolerance = self.colors[name]
        return (r, g, b), tolerance

    def launcher_point(self, name: str, width: int, height: int) -> tuple[int, int]:
        x, y = (self.launcher_points or DEFAULT_LAUNCHER_POINTS)[name]
        return (
            round(x * width / self.launcher_base_width),
            round(y * height / self.launcher_base_height),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "base_width": self.base_width,
            "base_height": self.base_height,
            "spawn_pitch": self.spawn_pitch,
            "spawn_radius": self.spawn_radius,
            "launcher_base_width": self.launcher_base_width,
            "launcher_base_height": self.launcher_base_height,
            "launcher_points": {
                name: list(value)
                for name, value in (self.launcher_points or {}).items()
            },
            "points": {name: list(value) for name, value in self.points.items()},
            "colors": {name: list(value) for name, value in self.colors.items()},
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.as_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def _point(value: object, label: str) -> tuple[int, int]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError(f"{label} должен содержать [x, y]")
    return int(value[0]), int(value[1])


def _color(value: object, label: str) -> tuple[int, int, int, int]:
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError(f"{label} должен содержать [r, g, b, tolerance]")
    result = tuple(int(item) for item in value)
    if any(item < 0 or item > 255 for item in result[:3]) or result[3] < 0:
        raise ValueError(f"Некорректный цвет {label}")
    return result  # type: ignore[return-value]
