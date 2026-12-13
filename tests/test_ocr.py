import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw

from antiafk.ocr import (
    OcrSnapshot,
    OcrWord,
    find_text_center,
    parse_payday_minutes,
    parse_payday_snapshot,
    parse_vitals_bars_image,
    parse_vitals_snapshot,
)


class PaydayOcrTests(unittest.TestCase):
    def test_extracts_minutes_from_russian_payday_text(self) -> None:
        text = "Время до зарплаты (PayDay)\n26 минут\nПредыдущая: $1 200"
        self.assertEqual(parse_payday_minutes(text), 26)

    def test_extracts_minutes_when_header_is_misread(self) -> None:
        self.assertEqual(parse_payday_minutes("Осталось 9 минут"), 9)

    def test_treats_cyrillic_z_as_digit_three_in_payday_context(self) -> None:
        self.assertEqual(parse_payday_minutes("Время до зарплаты З минуты"), 3)

    def test_rejects_unrelated_numbers(self) -> None:
        self.assertIsNone(parse_payday_minutes("Баланс $1 200"))

    def test_extracts_minutes_when_cyrillic_projection_is_broken(self) -> None:
        snapshot = OcrSnapshot(
            "�������� 26 �����",
            (
                OcrWord("��������", 400, 300, 120, 20),
                OcrWord("26", 400, 350, 35, 28),
                OcrWord("�����", 445, 352, 70, 24),
            ),
        )
        self.assertEqual(parse_payday_snapshot(snapshot), 26)

    def test_does_not_treat_standalone_hud_number_as_payday(self) -> None:
        snapshot = OcrSnapshot(
            "60 Majestic Online 944",
            (
                OcrWord("60", 900, 38, 15, 11),
                OcrWord("Majestic", 1780, 17, 119, 31),
                OcrWord("944", 1815, 60, 25, 11),
            ),
        )
        self.assertIsNone(parse_payday_snapshot(snapshot))

    def test_extracts_minutes_from_english_ocr_of_russian_font(self) -> None:
        snapshot = OcrSnapshot(
            "BpeM9 AO 3apnnaTb1 3 MhHYTb1",
            (
                OcrWord("3", 353, 500, 12, 15),
                OcrWord("MhHYTb1", 370, 504, 71, 14),
            ),
        )
        self.assertEqual(parse_payday_snapshot(snapshot), 3)

    def test_finds_menu_word_center_case_insensitively(self) -> None:
        snapshot = OcrSnapshot(
            "Персонаж Основное",
            (
                OcrWord("Персонаж", 100, 200, 80, 20),
                OcrWord("ОСНОВНОЕ", 120, 250, 100, 30),
            ),
        )
        self.assertEqual(find_text_center(snapshot, ("Основное",)), (170, 265))

    def test_tolerates_minor_ocr_errors_in_menu_word(self) -> None:
        snapshot = OcrSnapshot(
            "Пе;хонаж",
            (OcrWord("Пе;хонаж", 200, 300, 90, 30),),
        )
        self.assertEqual(find_text_center(snapshot, ("Персонаж",)), (245, 315))

    def test_extracts_inventory_vitals_by_nearby_labels(self) -> None:
        snapshot = OcrSnapshot(
            "Здоровье 87 Еда 78 Вода 84 Вес 18 35",
            (
                OcrWord("Здоровье", 90, 700, 100, 24),
                OcrWord("87", 220, 700, 30, 24),
                OcrWord("Еда", 90, 740, 50, 24),
                OcrWord("78", 220, 740, 30, 24),
                OcrWord("Вода", 90, 780, 60, 24),
                OcrWord("84", 220, 780, 30, 24),
                OcrWord("Вес", 800, 100, 45, 20),
                OcrWord("18", 850, 100, 25, 20),
                OcrWord("35", 890, 100, 25, 20),
            ),
        )
        vitals = parse_vitals_snapshot(snapshot)
        self.assertEqual(
            (vitals.health, vitals.food, vitals.water), (87, 78, 84))
        self.assertTrue(vitals.complete)

    def test_rejects_partial_chat_values_as_complete_inventory(self) -> None:
        snapshot = OcrSnapshot(
            "еда 2 вода 2",
            (
                OcrWord("еда", 100, 100, 40, 20),
                OcrWord("2", 150, 100, 10, 20),
                OcrWord("вода", 100, 130, 50, 20),
                OcrWord("2", 160, 130, 10, 20),
            ),
        )
        vitals = parse_vitals_snapshot(snapshot)
        self.assertTrue(vitals.has_values)
        self.assertFalse(vitals.complete)

    def test_extracts_vitals_from_english_ocr_transliteration(self) -> None:
        snapshot = OcrSnapshot(
            "3AopoBbe 91 Eaa 82 Boaa 73",
            (
                OcrWord("3AopoBbe", 90, 700, 100, 24),
                OcrWord("91", 220, 700, 30, 24),
                OcrWord("Eaa", 90, 740, 50, 24),
                OcrWord("82", 220, 740, 30, 24),
                OcrWord("Boaa", 90, 780, 60, 24),
                OcrWord("73", 220, 780, 30, 24),
            ),
        )
        vitals = parse_vitals_snapshot(snapshot)
        self.assertEqual((vitals.health, vitals.food, vitals.water), (91, 82, 73))

    def test_does_not_guess_vitals_without_labels(self) -> None:
        snapshot = OcrSnapshot(
            "65 0 931 19719",
            (
                OcrWord("65", 800, 900, 20, 20),
                OcrWord("0", 1000, 900, 10, 20),
            ),
        )
        self.assertFalse(parse_vitals_snapshot(snapshot).has_values)

    def test_reads_inventory_values_from_colored_bar_lengths(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.bmp"
            image = Image.new("RGB", (1920, 1080), (20, 20, 20))
            draw = ImageDraw.Draw(image)
            total = 1099 - 812 + 1
            bars = (
                (494, 53, (255, 198, 64)),
                (521, 18, (64, 182, 255)),
                (548, 90, (255, 64, 64)),
            )
            for y, value, color in bars:
                draw.line((812, y, 1099, y), fill=(62, 61, 59))
                filled = round(total * value / 100)
                draw.line((812, y, 812 + filled - 1, y), fill=color)
            image.save(path)

            vitals = parse_vitals_bars_image(path)

        self.assertIsNotNone(vitals)
        assert vitals is not None
        self.assertEqual((vitals.health, vitals.food, vitals.water), (90, 53, 18))

    def test_rejects_screen_without_inventory_bar_tracks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "world.bmp"
            Image.new("RGB", (1920, 1080), (20, 20, 20)).save(path)
            self.assertIsNone(parse_vitals_bars_image(path))


if __name__ == "__main__":
    unittest.main()
