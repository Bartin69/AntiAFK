from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Iterable


class OcrUnavailable(RuntimeError):
    """Raised when the optional Windows OCR projections are not installed."""


@dataclass(frozen=True)
class OcrWord:
    text: str
    x: int
    y: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.width // 2, self.y + self.height // 2


@dataclass(frozen=True)
class OcrSnapshot:
    text: str
    words: tuple[OcrWord, ...]


@dataclass(frozen=True)
class PlayerVitals:
    health: int | None = None
    food: int | None = None
    water: int | None = None

    @property
    def has_values(self) -> bool:
        return any(value is not None for value in (
            self.health, self.food, self.water))

    @property
    def complete(self) -> bool:
        """Whether the full inventory status block was recognized."""
        return all(value is not None for value in (
            self.health, self.food, self.water))


def parse_vitals_bars_image(path: Path) -> PlayerVitals | None:
    """Read Majestic vitals from the colored inventory status bars.

    The current inventory has no OCR labels next to these values.  Its yellow,
    blue and red fills directly encode food, water and health as percentages.
    Return ``None`` unless all three expected bar tracks are present, which also
    gives the caller a reliable signal that the inventory actually opened.
    """
    try:
        from PIL import Image
    except ImportError as error:
        raise OcrUnavailable(
            "Pillow не установлен; выполните pip install -r requirements.txt"
        ) from error

    with Image.open(path) as source:
        image = source.convert("RGB")
        width, height = image.size

        left = round(812 * width / 1920)
        right = round(1099 * width / 1920)
        if right <= left:
            return None

        rows = {
            "food": round(494 * height / 1080),
            "water": round(521 * height / 1080),
            "health": round(548 * height / 1080),
        }

        def neutral_track(color: tuple[int, int, int]) -> bool:
            return max(color) - min(color) <= 16 and 30 <= sum(color) / 3 <= 105

        def food_fill(color: tuple[int, int, int]) -> bool:
            red, green, blue = color
            return red >= 170 and green >= 105 and blue <= 120

        def water_fill(color: tuple[int, int, int]) -> bool:
            red, green, blue = color
            return blue >= 160 and green >= 95 and red <= 130

        def health_fill(color: tuple[int, int, int]) -> bool:
            red, green, blue = color
            return red >= 170 and green <= 130 and blue <= 130

        predicates = {
            "food": food_fill,
            "water": water_fill,
            "health": health_fill,
        }
        bar_values: dict[str, int] = {}
        total = right - left + 1
        for field, y in rows.items():
            if not 0 <= y < height:
                return None
            predicate = predicates[field]
            colors = [image.getpixel((x, y)) for x in range(left, right + 1)]
            track_pixels = sum(
                1 for color in colors
                if predicate(color) or neutral_track(color))
            if track_pixels / total < 0.88:
                return None
            filled = [
                index for index, color in enumerate(colors) if predicate(color)]
            value = 0 if not filled else round((max(filled) + 1) / total * 100)
            bar_values[field] = max(0, min(100, value))

        # Independently OCR the three printed numbers. A large dark canvas and
        # upscaling are important: WinRT ignores the original 10-pixel glyphs.
        digit_values: dict[str, int | None] = {
            "food": None, "water": None, "health": None}
        try:
            with tempfile.TemporaryDirectory(prefix="antiafk-vitals-") as temp:
                temp_dir = Path(temp)
                for field, reference_y in (
                        ("food", 494), ("water", 521), ("health", 548)):
                    x0 = round(1120 * width / 1920)
                    x1 = round(1146 * width / 1920)
                    y0 = round((reference_y - 10) * height / 1080)
                    y1 = round((reference_y + 10) * height / 1080)
                    glyph = image.crop((x0, y0, x1, y1)).convert("L")
                    glyph = glyph.resize((26, 20), Image.Resampling.LANCZOS)
                    canvas = Image.new("L", (100, 60), 0)
                    canvas.paste(glyph, (37, 20))
                    canvas = canvas.resize(
                        (1200, 720), Image.Resampling.LANCZOS)
                    digit_path = temp_dir / f"{field}.png"
                    canvas.save(digit_path)
                    snapshot = recognize_image(digit_path, "en-US")
                    match = re.search(r"\b(100|[0-9]{1,2})\b", snapshot.text)
                    if match:
                        digit_values[field] = int(match.group(1))
        except (OcrUnavailable, OSError, RuntimeError, ValueError) as error:
            logging.info("Vitals digit OCR unavailable: %s", error)

    resolved: dict[str, int] = {}
    for field, bar_value in bar_values.items():
        digit_value = digit_values[field]
        if digit_value is None:
            logging.info(
                "Vitals %s: шкала=%s, цифра OCR не прочитана",
                field, bar_value)
            resolved[field] = bar_value
        elif abs(digit_value - bar_value) <= 2:
            logging.info(
                "Vitals %s verified: шкала=%s, цифра=%s",
                field, bar_value, digit_value)
            resolved[field] = digit_value
        else:
            logging.warning(
                "Vitals %s mismatch: шкала=%s, цифра=%s; использую шкалу",
                field, bar_value, digit_value)
            resolved[field] = bar_value

    return PlayerVitals(
        health=resolved["health"],
        food=resolved["food"],
        water=resolved["water"],
    )


def recognize_image(path: Path, language_tag: str = "ru-RU") -> OcrSnapshot:
    """Recognize a local image with the OCR engine built into Windows."""
    try:
        return asyncio.run(_recognize_image(path, language_tag))
    except ImportError as error:
        raise OcrUnavailable(
            "Windows OCR не установлен; выполните pip install -r requirements.txt"
        ) from error


async def _recognize_image(path: Path, language_tag: str) -> OcrSnapshot:
    # Imports stay optional: all other AntiAFK features keep working when a user
    # intentionally skips requirements.txt.
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage import FileAccessMode, StorageFile

    language = Language(language_tag)
    engine = (
        OcrEngine.try_create_from_language(language)
        if OcrEngine.is_language_supported(language)
        else OcrEngine.try_create_from_user_profile_languages()
    )
    if engine is None:
        raise OcrUnavailable(
            f"Windows OCR не поддерживает язык {language_tag}")

    file = await StorageFile.get_file_from_path_async(str(path.resolve()))
    stream = await file.open_async(FileAccessMode.READ)
    try:
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        result = await engine.recognize_async(bitmap)
    finally:
        stream.close()

    words: list[OcrWord] = []
    for line in result.lines:
        for word in line.words:
            rect = word.bounding_rect
            words.append(OcrWord(
                text=word.text,
                x=round(rect.x),
                y=round(rect.y),
                width=round(rect.width),
                height=round(rect.height),
            ))
    return OcrSnapshot(result.text, tuple(words))


def find_text_center(
        snapshot: OcrSnapshot, candidates: Iterable[str]) -> tuple[int, int] | None:
    wanted = tuple(_normalize_text(value) for value in candidates)
    best: tuple[float, OcrWord] | None = None
    for word in snapshot.words:
        actual = _normalize_text(word.text)
        if any(value == actual or value in actual for value in wanted):
            return word.center
        score = max(
            (SequenceMatcher(None, value, actual).ratio() for value in wanted),
            default=0.0,
        )
        if score >= 0.62 and (best is None or score > best[0]):
            best = score, word
    return best[1].center if best else None


def parse_payday_minutes(text: str) -> int | None:
    normalized = _normalize_text(text)
    patterns = (
        r"(?:время\s+до\s+зарплаты|pay\s*day)"
        r"[^0-9з]{0,100}([0-9з]{1,3})\s*(?:мин|min)",
        r"\b([0-9з]{1,3})\s*(?:минут(?:а|ы)?|мин\.?|minutes?)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized, flags=re.DOTALL)
        if match:
            value = int(match.group(1).replace("з", "3"))
            if 0 <= value <= 120:
                return value
    return None


def parse_payday_snapshot(snapshot: OcrSnapshot) -> int | None:
    """Read PayDay minutes, including broken WinRT Cyrillic projections.

    Some Windows/Python combinations return Cyrillic glyphs as U+FFFD even
    though their bounding boxes are correct. In that case accept only a
    0..60 integer immediately followed by a word-shaped label on the same
    visual line. This deliberately does not accept standalone HUD numbers.
    """
    parsed = parse_payday_minutes(snapshot.text)
    if parsed is not None:
        return parsed

    candidates: list[tuple[int, int]] = []
    for number in snapshot.words:
        numeric_text = number.text.strip().casefold().replace("з", "3")
        if not re.fullmatch(r"[0-9]{1,2}", numeric_text):
            continue
        value = int(numeric_text)
        if not 0 <= value <= 60:
            continue
        number_right = number.x + number.width
        number_center_y = number.y + number.height / 2
        for label in snapshot.words:
            normalized = _normalize_text(label.text)
            broken_cyrillic = label.text.count("\ufffd") >= 3
            minute_label = (
                normalized.startswith("мин")
                or normalized.startswith("min")
                or normalized.startswith("mh")
                or broken_cyrillic
            )
            if not minute_label:
                continue
            gap = label.x - number_right
            label_center_y = label.y + label.height / 2
            if (0 <= gap <= 90
                    and abs(label_center_y - number_center_y)
                    <= max(number.height, label.height)):
                candidates.append((max(number.height, label.height), value))
                break
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][1]


def parse_vitals_snapshot(snapshot: OcrSnapshot) -> PlayerVitals:
    """Read health, food and water values from the Majestic inventory.

    The inventory theme and scaling can move the status cards, so values are
    matched to their OCR labels instead of fixed screen coordinates. Missing
    labels remain ``None`` rather than guessing from unrelated inventory
    numbers.
    """
    aliases = {
        # The last aliases are the shapes produced by English Windows OCR
        # when it sees the Russian labels in Majestic's font.
        "health": ("здоровье", "health", "hp", "3aopobbe", "zaopobbe"),
        "food": ("еда", "голод", "сытость", "food", "hunger", "eaa"),
        "water": ("вода", "жажда", "water", "thirst", "boaa"),
    }
    values: dict[str, int | None] = {
        "health": None, "food": None, "water": None}
    numeric_words: list[tuple[OcrWord, int]] = []
    for word in snapshot.words:
        match = re.fullmatch(r"\s*(100|[0-9]{1,2})\s*%?\s*", word.text)
        if match:
            numeric_words.append((word, int(match.group(1))))

    for field, candidates in aliases.items():
        label = _find_matching_word(snapshot, candidates)
        if label is None:
            continue
        label_x, label_y = label.center
        ranked: list[tuple[float, int]] = []
        for number, value in numeric_words:
            number_x, number_y = number.center
            dx = number_x - label_x
            dy = number_y - label_y
            same_line = abs(dy) <= max(label.height, number.height) * 1.6
            nearby_row = abs(dx) <= 180 and -45 <= dy <= 130
            if not ((same_line and -80 <= dx <= 280) or nearby_row):
                continue
            # Prefer a value to the right on the same row, then directly below.
            direction_penalty = 0 if dx >= -10 else 80
            ranked.append((
                abs(dx) + abs(dy) * 1.8 + direction_penalty,
                value,
            ))
        if ranked:
            ranked.sort(key=lambda item: item[0])
            values[field] = ranked[0][1]

    return PlayerVitals(
        health=values["health"],
        food=values["food"],
        water=values["water"],
    )


def _find_matching_word(
        snapshot: OcrSnapshot, candidates: Iterable[str]) -> OcrWord | None:
    wanted = tuple(_normalize_text(value) for value in candidates)
    best: tuple[float, OcrWord] | None = None
    for word in snapshot.words:
        actual = _normalize_text(word.text).strip(":")
        if any(
                value == actual or (len(value) >= 4 and value in actual)
                for value in wanted):
            return word
        score = max(
            (SequenceMatcher(None, value, actual).ratio()
             for value in wanted if len(value) >= 5 and len(actual) >= 4),
            default=0.0,
        )
        # Vitals labels must be much stricter than menu navigation: a loose
        # fuzzy match can turn an arbitrary chat word plus a nearby digit into
        # a fake food/water value.
        if score >= 0.86 and (best is None or score > best[0]):
            best = score, word
    return best[1] if best else None


def _normalize_text(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())
