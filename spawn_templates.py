from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path


PixelReader = Callable[[int, int], tuple[int, int, int]]


def sample_signature(
        reader: PixelReader, center_x: int, center_y: int,
        radius: int, grid: int = 9) -> list[int]:
    """Sample a resolution-independent luminance grid around a spawn glyph."""
    if radius <= 0 or grid < 3:
        raise ValueError("Некорректный размер spawn-сигнатуры")
    values: list[int] = []
    for row in range(grid):
        y = center_y - radius + round(2 * radius * row / (grid - 1))
        for column in range(grid):
            x = center_x - radius + round(2 * radius * column / (grid - 1))
            r, g, b = reader(x, y)
            values.append(round((r * 3 + g * 6 + b) / 10))
    return values


def signature_distance(left: list[int], right: list[int]) -> float:
    if not left or len(left) != len(right):
        return 1.0
    return sum(abs(a - b) for a, b in zip(left, right)) / (255 * len(left))


@dataclass(frozen=True)
class SpawnMatch:
    label: str
    distance: float


class SpawnTemplateStore:
    def __init__(self, path: Path):
        self.path = path
        self.templates: dict[str, list[list[int]]] = self._load()

    def add(self, label: str, signature: list[int]) -> None:
        clean = label.strip().lower().replace(" ", "_")
        if not clean or not all(char.isalnum() or char in "_-" for char in clean):
            raise ValueError("Название может содержать буквы, цифры, _ и -")
        if len(signature) < 9:
            raise ValueError("Spawn-сигнатура слишком короткая")
        self.templates.setdefault(clean, []).append(signature)
        self._save()

    def match(self, signature: list[int], threshold: float) -> SpawnMatch | None:
        best: SpawnMatch | None = None
        for label, references in self.templates.items():
            for reference in references:
                distance = signature_distance(signature, reference)
                if best is None or distance < best.distance:
                    best = SpawnMatch(label, distance)
        return best if best and best.distance <= threshold else None

    def _load(self) -> dict[str, list[list[int]]]:
        if not self.path.is_file():
            return {}
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        templates = raw.get("templates", {})
        if not isinstance(templates, dict):
            raise ValueError("Некорректный файл spawn-шаблонов")
        return {
            str(label): [[int(value) for value in signature]
                         for signature in references]
            for label, references in templates.items()
        }

    def _save(self) -> None:
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "version": 1,
            "templates": self.templates,
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.path)
