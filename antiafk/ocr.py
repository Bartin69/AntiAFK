from __future__ import annotations

import asyncio
import re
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
        r"[^0-9]{0,100}([0-9]{1,3})\s*(?:мин|min)",
        r"\b([0-9]{1,3})\s*(?:минут(?:а|ы)?|мин\.?|minutes?)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, normalized, flags=re.DOTALL)
        if match:
            value = int(match.group(1))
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
        if not re.fullmatch(r"[0-9]{1,2}", number.text.strip()):
            continue
        value = int(number.text)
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


def _normalize_text(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())
