import unittest

from antiafk.ocr import (
    OcrSnapshot,
    OcrWord,
    find_text_center,
    parse_payday_minutes,
    parse_payday_snapshot,
)


class PaydayOcrTests(unittest.TestCase):
    def test_extracts_minutes_from_russian_payday_text(self) -> None:
        text = "Время до зарплаты (PayDay)\n26 минут\nПредыдущая: $1 200"
        self.assertEqual(parse_payday_minutes(text), 26)

    def test_extracts_minutes_when_header_is_misread(self) -> None:
        self.assertEqual(parse_payday_minutes("Осталось 9 минут"), 9)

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


if __name__ == "__main__":
    unittest.main()
