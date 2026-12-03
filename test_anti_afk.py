import json
import tempfile
import unittest
from pathlib import Path

from anti_afk import Config, is_four_by_three, scale_point
from telegram_control import TelegramController


class AspectRatioTests(unittest.TestCase):
    def test_accepts_common_four_by_three_resolutions(self) -> None:
        for width, height in ((800, 600), (1024, 768), (1280, 960), (1600, 1200)):
            with self.subTest(resolution=(width, height)):
                self.assertTrue(is_four_by_three(width, height))

    def test_rejects_widescreen(self) -> None:
        self.assertFalse(is_four_by_three(1920, 1080))
        self.assertFalse(is_four_by_three(1280, 720))

    def test_scales_reference_coordinates_to_four_by_three(self) -> None:
        self.assertEqual(scale_point(960, 540, 1280, 960), (640, 480))
        self.assertEqual(scale_point(1920, 1080, 1280, 960), (1280, 960))


class ConfigTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            created = Config.load(path)
            self.assertEqual(created, Config.load(path))

    def test_rejects_unknown_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"surprise": True}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Неизвестные"):
                Config.load(path)

    def test_rejects_invalid_character_slot(self) -> None:
        with self.assertRaisesRegex(ValueError, "character_slot"):
            Config(character_slot=4).validate()

    def test_telegram_requires_token_only_when_enabled(self) -> None:
        Config(telegram_enabled=False, telegram_token="").validate()
        with self.assertRaisesRegex(ValueError, "telegram_token"):
            Config(telegram_enabled=True, telegram_token="").validate()

    def test_rejects_non_positive_safety_timeouts(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown_state_timeout_seconds"):
            Config(unknown_state_timeout_seconds=0).validate()
        with self.assertRaisesRegex(ValueError, "diagnostic_capture_interval_seconds"):
            Config(diagnostic_capture_interval_seconds=0).validate()


class TelegramPairingTests(unittest.TestCase):
    def test_pairing_code_binds_exact_user_and_chat_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = TelegramController(
                "test-token", Path(directory) / "binding.json", {})
            sent: list[str] = []
            controller._send_message = lambda _chat, text: sent.append(text)  # type: ignore[method-assign]
            code = controller.pairing_code()
            self.assertRegex(code, r"^\d{6}$")

            controller._handle_pair(200, 100, "tester", f"/pair {code}")

            self.assertTrue(controller.is_paired)
            self.assertTrue(controller._is_authorized(200, 100))
            self.assertFalse(controller._is_authorized(201, 100))
            self.assertFalse(controller._is_authorized(200, 101))
            self.assertEqual(controller.pairing_code(), "")
            self.assertTrue(sent)

            restored = TelegramController(
                "test-token", Path(directory) / "binding.json", {})
            self.assertTrue(restored._is_authorized(200, 100))


if __name__ == "__main__":
    unittest.main()
