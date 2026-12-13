import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from antiafk.app import (
    AntiAfkEngine,
    Application,
    Config,
    EngineState,
    MOVEMENT_KEYS,
    TABLET_VIRTUAL_KEY,
    WindowInfo,
    chevron_is_expanded,
    is_four_by_three,
    is_game_process_executable,
    is_hospital_modal_pattern,
    is_disconnected_screen_pattern,
    is_phone_panel_pattern,
    is_current_map_pattern,
    is_launcher_executable,
    is_pause_menu_pattern,
    is_shutdown_notice_pattern,
    discover_launcher_path,
    format_duration,
    keyboard_input_flags,
    key_name_from_tk_event,
    scale_point,
    virtual_key_from_name,
)
from antiafk.profiles import UiProfile
from antiafk.ocr import PlayerVitals
from antiafk.spawn import SpawnTemplateStore, signature_distance
from antiafk.telegram import TelegramController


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

    def test_formats_cycle_countdown_with_seconds(self) -> None:
        self.assertEqual(format_duration(179), "2 мин 59 с")
        self.assertEqual(format_duration(9.6), "10 с")


class GameProcessTests(unittest.TestCase):
    def test_recognizes_gta_executable_name_or_path(self) -> None:
        self.assertTrue(is_game_process_executable("GTA5.exe"))
        self.assertTrue(is_game_process_executable(r"C:\\Games\\GTA5.EXE"))

    def test_rejects_launcher_and_unrelated_processes(self) -> None:
        self.assertFalse(is_game_process_executable("Majestic Launcher.exe"))
        self.assertFalse(is_game_process_executable("explorer.exe"))


class KeyboardInputTests(unittest.TestCase):
    def test_insert_is_sent_as_an_extended_scan_code(self) -> None:
        self.assertEqual(keyboard_input_flags(TABLET_VIRTUAL_KEY), 0x0009)
        self.assertEqual(
            keyboard_input_flags(TABLET_VIRTUAL_KEY, key_up=True), 0x000B)

    def test_movement_keys_are_not_extended(self) -> None:
        for key in MOVEMENT_KEYS:
            with self.subTest(key=key):
                self.assertEqual(keyboard_input_flags(key), 0x0008)

    def test_inventory_key_is_selected_from_settings(self) -> None:
        self.assertEqual(virtual_key_from_name("i"), 0x49)
        self.assertEqual(virtual_key_from_name("TAB"), 0x09)
        self.assertEqual(virtual_key_from_name("SPACE"), 0x20)
        self.assertEqual(virtual_key_from_name("F12"), 0x7B)
        self.assertEqual(virtual_key_from_name("NUMPAD7"), 0x67)
        with self.assertRaises(ValueError):
            virtual_key_from_name("UNKNOWN")

    def test_captures_tab_and_other_special_tk_keys(self) -> None:
        self.assertEqual(key_name_from_tk_event("Tab", "\t"), "TAB")
        self.assertEqual(key_name_from_tk_event("space", " "), "SPACE")
        self.assertEqual(key_name_from_tk_event("F10"), "F10")
        self.assertEqual(key_name_from_tk_event("Left"), "LEFT")
        self.assertEqual(key_name_from_tk_event("KP_7"), "NUMPAD7")
        self.assertEqual(key_name_from_tk_event("C", "c"), "C")


class PaydayMenuTests(unittest.TestCase):
    def test_detects_collapsed_and_expanded_character_chevron(self) -> None:
        self.assertFalse(chevron_is_expanded((33, 33, 33), (144, 144, 144)))
        self.assertTrue(chevron_is_expanded((144, 144, 144), (33, 33, 33)))

    def test_rejects_ambiguous_chevron_pixels(self) -> None:
        self.assertIsNone(chevron_is_expanded((40, 40, 40), (45, 45, 45)))


class EngineStatusTests(unittest.TestCase):
    @staticmethod
    def _engine() -> AntiAfkEngine:
        engine = object.__new__(AntiAfkEngine)
        engine.config = Config()
        engine.state = EngineState.SLEEPING
        engine.current_step = ""
        engine.next_cycle_at = 165.0
        engine.payday_status = "базовое значение: 47 мин"
        engine.vitals_status = "здоровье 87, еда 78, вода 84"
        engine.last_vitals = PlayerVitals(health=87, food=78, water=84)
        engine.vitals_checked_at = 90.0
        engine.last_error = ""
        return engine

    def test_snapshot_contains_live_cycle_countdown_and_vitals(self) -> None:
        engine = self._engine()
        with patch("antiafk.app.time.monotonic", return_value=100.0):
            snapshot = engine.snapshot()
        self.assertIn("До следующего цикла: 1 мин 05 с", snapshot)
        self.assertIn("здоровье 87, еда 78, вода 84 (10 с назад)", snapshot)

    def test_manual_payday_request_wakes_engine(self) -> None:
        engine = self._engine()
        engine.force_payday_event = threading.Event()
        engine.force_cycle_event = threading.Event()
        engine.request_payday_check()
        self.assertTrue(engine.force_payday_event.is_set())
        self.assertTrue(engine.force_cycle_event.is_set())

    def test_telegram_snapshot_is_a_readable_html_dashboard(self) -> None:
        engine = self._engine()
        with patch("antiafk.app.time.monotonic", return_value=100.0):
            snapshot = engine.telegram_snapshot()
        self.assertIn("<b>AntiAFK · контроль</b>", snapshot)
        self.assertIn("❤️ <b>Здоровье:</b> 87", snapshot)
        self.assertIn("💧 <b>Вода:</b> 84", snapshot)


class InventoryKeySetupTests(unittest.TestCase):
    def test_first_selection_is_saved_and_not_requested_again(self) -> None:
        app = object.__new__(Application)
        app.root = object()
        app.set_status = lambda _message: None
        calls: list[str] = []
        app.capture_inventory_key = (  # type: ignore[method-assign]
            lambda _parent, initial: calls.append(initial) or "TAB")

        with patch.object(Config, "save") as save:
            selected = app.ensure_inventory_key(Config())
            repeated = app.ensure_inventory_key(selected)

        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertEqual(selected.inventory_key, "TAB")
        self.assertTrue(selected.inventory_key_confirmed)
        self.assertIs(repeated, selected)
        self.assertEqual(calls, ["I"])
        save.assert_called_once()

    def test_inventory_is_closed_with_the_same_configured_key(self) -> None:
        class StopEvent:
            @staticmethod
            def wait(_seconds: float) -> bool:
                return False

        engine = object.__new__(AntiAfkEngine)
        engine.config = Config(
            inventory_key="TAB", inventory_key_confirmed=True)
        engine.controller = SimpleNamespace(focus=lambda _handle: True)
        engine.stop_event = StopEvent()  # type: ignore[assignment]
        engine.status = lambda _message: None
        engine._set_cycle_step = lambda _step: None  # type: ignore[method-assign]
        engine._jitter = lambda _seconds: 0.0  # type: ignore[method-assign]
        engine._capture_payday_screen = (  # type: ignore[method-assign]
            lambda _game, _filename: Path("unused.bmp"))
        pressed: list[int] = []
        engine._press = pressed.append  # type: ignore[method-assign]
        engine.last_vitals = PlayerVitals()
        engine.vitals_checked_at = None
        engine.vitals_status = ""
        game = WindowInfo(7, "game", 1920, 1080, 0, 0, True)

        with patch(
                "antiafk.app.parse_vitals_bars_image",
                return_value=PlayerVitals(health=90, food=53, water=18)):
            engine._read_player_vitals(game)

        self.assertEqual(pressed, [0x09, 0x09])


class MapRecognitionTests(unittest.TestCase):
    def test_recognizes_attached_current_map_colors(self) -> None:
        self.assertTrue(is_current_map_pattern(
            (240, 240, 240),
            (240, 240, 240),
            (23, 21, 17),
            (34, 34, 34),
        ))

    def test_rejects_world_like_mixed_pixels(self) -> None:
        self.assertFalse(is_current_map_pattern(
            (240, 240, 240),
            (90, 110, 130),
            (23, 21, 17),
            (34, 34, 34),
        ))

    def test_recognizes_attached_information_pause_tab(self) -> None:
        self.assertTrue(is_pause_menu_pattern(
            (54, 59, 64),
            (32, 30, 27),
            (240, 240, 240),
            (240, 240, 240),
            (48, 47, 45),
            (34, 33, 30),
            (34, 32, 29),
        ))

    def test_recognizes_map_tab_as_pause_menu(self) -> None:
        self.assertTrue(is_pause_menu_pattern(
            (240, 240, 240),
            (240, 240, 240),
            (34, 31, 27),
            (23, 22, 18),
            (24, 22, 18),
            (27, 25, 21),
            (34, 34, 34),
        ))


class ShutdownNoticeTests(unittest.TestCase):
    def test_recognizes_attached_windows_shutdown_notice(self) -> None:
        self.assertTrue(is_shutdown_notice_pattern(
            (0, 103, 179),
            (0, 103, 179),
            (0, 103, 179),
            (147, 197, 238),
        ))

    def test_rejects_an_ordinary_blue_game_area(self) -> None:
        self.assertFalse(is_shutdown_notice_pattern(
            (0, 103, 179),
            (0, 103, 179),
            (30, 80, 120),
            (60, 90, 130),
        ))


class HospitalModalTests(unittest.TestCase):
    def test_recognizes_attached_hospital_modal(self) -> None:
        self.assertTrue(is_hospital_modal_pattern(
            (17, 17, 17),
            (17, 16, 16),
            (68, 34, 40),
            (36, 33, 32),
            (179, 172, 169),
            (201, 198, 199),
        ))

    def test_recognizes_unhovered_gray_hospital_buttons(self) -> None:
        self.assertTrue(is_hospital_modal_pattern(
            (18, 18, 18),
            (18, 18, 18),
            (33, 33, 33),
            (33, 33, 33),
            (129, 130, 125),
            (123, 124, 120),
        ))

    def test_rejects_dark_world_without_hospital_buttons(self) -> None:
        self.assertFalse(is_hospital_modal_pattern(
            (17, 17, 17),
            (17, 16, 16),
            (20, 20, 20),
            (20, 20, 20),
            (179, 172, 169),
            (201, 198, 199),
        ))

    def test_hospital_detection_sets_explicit_safety_stop(self) -> None:
        engine = object.__new__(AntiAfkEngine)
        engine.controller = SimpleNamespace(
            capture_client=lambda _game, _path: None,
            release_all=lambda: None,
        )
        engine.stop_event = threading.Event()
        engine.last_error = ""
        engine.latest_screenshot = None
        statuses: list[str] = []
        engine.status = statuses.append
        game = WindowInfo(7, "game", 1920, 1080, 0, 0, True)

        engine._stop_for_hospital(game)

        self.assertEqual(engine.state, EngineState.SAFETY_STOP)
        self.assertTrue(engine.stop_event.is_set())
        self.assertIn("окно больницы", engine.last_error)
        self.assertIn("защиты от бана", statuses[-1])


class PhoneAndDisconnectTests(unittest.TestCase):
    def test_recognizes_attached_phone_chat_panel(self) -> None:
        self.assertTrue(is_phone_panel_pattern(
            (0, 0, 0),
            (0, 0, 0),
            (255, 255, 255),
            (255, 255, 255),
            (255, 255, 255),
        ))
        self.assertFalse(is_phone_panel_pattern(
            (45, 45, 45),
            (0, 0, 0),
            (255, 255, 255),
            (255, 255, 255),
            (255, 255, 255),
        ))

    def test_recognizes_attached_restart_server_screen(self) -> None:
        self.assertTrue(is_disconnected_screen_pattern(
            (11, 11, 13),
            (37, 37, 37),
            (232, 28, 90),
            (0, 1, 1),
            (0, 1, 1),
        ))

    def test_phone_is_closed_with_configured_page_up_key(self) -> None:
        class StopEvent:
            @staticmethod
            def wait(_seconds: float) -> bool:
                return False

        pressed: list[int] = []
        engine = object.__new__(AntiAfkEngine)
        engine.config = Config(phone_close_key="PAGEUP")
        engine.controller = SimpleNamespace(focus=lambda _handle: True)
        engine.stop_event = StopEvent()  # type: ignore[assignment]
        engine._press = pressed.append  # type: ignore[method-assign]
        engine._jitter = lambda seconds: seconds  # type: ignore[method-assign]
        engine._is_phone_panel_open = (  # type: ignore[method-assign]
            lambda _game: False)
        engine.status = lambda _message: None
        game = WindowInfo(77, "game", 1920, 1080, 0, 0, True)

        self.assertTrue(engine._close_phone_panel(game))
        self.assertEqual(pressed, [0x21])

    def test_restart_server_terminates_game_and_requests_app_exit(self) -> None:
        terminated: list[int] = []
        engine = object.__new__(AntiAfkEngine)
        engine.controller = SimpleNamespace(
            capture_client=lambda _game, _path: None,
            release_all=lambda: None,
            terminate_window_process=terminated.append,
        )
        engine.stop_event = threading.Event()
        engine.last_error = ""
        engine.latest_screenshot = None
        engine.exit_application_requested = False
        statuses: list[str] = []
        engine.status = statuses.append
        game = WindowInfo(77, "game", 1920, 1080, 0, 0, True)

        engine._stop_for_disconnect(game)

        self.assertEqual(terminated, [77])
        self.assertTrue(engine.exit_application_requested)
        self.assertTrue(engine.stop_event.is_set())
        self.assertEqual(engine.state, EngineState.SAFETY_STOP)
        self.assertIn("Restart server", statuses[-1])


class MarketplaceRecoveryTests(unittest.TestCase):
    def test_uses_insert_and_only_succeeds_after_marketplace_is_visible(self) -> None:
        class StopEvent:
            @staticmethod
            def is_set() -> bool:
                return False

            @staticmethod
            def wait(_seconds: float) -> bool:
                return False

        class Controller:
            def __init__(self) -> None:
                self.clicks: list[tuple[int, int, int]] = []

            @staticmethod
            def focus(_handle: int) -> bool:
                return True

            def click_client(self, handle: int, x: int, y: int) -> None:
                self.clicks.append((handle, x, y))

        engine = object.__new__(AntiAfkEngine)
        engine.stop_event = StopEvent()  # type: ignore[assignment]
        engine.controller = Controller()  # type: ignore[assignment]
        engine.config = SimpleNamespace(
            tablet_open_seconds=0.0,
            marketplace_open_seconds=0.0,
            timing_jitter_ratio=0.2,
        )
        engine.profile = UiProfile.majestic()
        pressed: list[int] = []
        engine._press = pressed.append  # type: ignore[method-assign]
        states = iter((False, True))
        engine._is_marketplace = lambda _game: next(states)  # type: ignore[method-assign]
        engine._raise_if_hospital = lambda _game: None  # type: ignore[method-assign]
        engine._close_warning = lambda _game: None  # type: ignore[method-assign]
        engine.status = lambda _message: None
        game = WindowInfo(7, "game", 1920, 1080, 0, 0, True)

        self.assertTrue(engine._recover_marketplace(game))
        self.assertEqual(pressed, [TABLET_VIRTUAL_KEY])
        self.assertEqual(
            engine.controller.clicks,  # type: ignore[union-attr]
            [(7, 960, 540), (7, 1224, 167)],
        )

    def test_skips_missing_ad_layer_without_opening_pause_menu(self) -> None:
        class StopEvent:
            @staticmethod
            def wait(_seconds: float) -> bool:
                return False

        engine = object.__new__(AntiAfkEngine)
        engine.config = Config()
        engine.stop_event = StopEvent()  # type: ignore[assignment]
        pressed: list[int] = []
        engine._press = pressed.append  # type: ignore[method-assign]
        engine._is_pause_menu_open = (  # type: ignore[method-assign]
            lambda _game: False)
        engine._is_marketplace = lambda _game: False  # type: ignore[method-assign]
        engine._is_phone_panel_open = lambda _game: False  # type: ignore[method-assign]
        engine._raise_if_hospital = lambda _game: None  # type: ignore[method-assign]
        engine.status = lambda _message: None
        game = WindowInfo(7, "game", 1920, 1080, 0, 0, True)

        self.assertTrue(engine._return_to_world(game))
        self.assertEqual(pressed, [0x1B, 0x2D])

    def test_closes_ad_marketplace_and_tablet_when_all_are_present(self) -> None:
        class StopEvent:
            @staticmethod
            def wait(_seconds: float) -> bool:
                return False

        engine = object.__new__(AntiAfkEngine)
        engine.config = Config()
        engine.stop_event = StopEvent()  # type: ignore[assignment]
        pressed: list[int] = []
        engine._press = pressed.append  # type: ignore[method-assign]
        engine._is_pause_menu_open = (  # type: ignore[method-assign]
            lambda _game: False)
        marketplace_states = iter((True, False, False, False))
        engine._is_marketplace = (  # type: ignore[method-assign]
            lambda _game: next(marketplace_states))
        engine._is_phone_panel_open = lambda _game: False  # type: ignore[method-assign]
        engine._raise_if_hospital = lambda _game: None  # type: ignore[method-assign]
        engine.status = lambda _message: None
        game = WindowInfo(7, "game", 1920, 1080, 0, 0, True)

        self.assertTrue(engine._return_to_world(game))
        self.assertEqual(pressed, [0x1B, 0x1B, 0x2D])

    def test_closes_map_once_and_stops_sending_escape(self) -> None:
        class StopEvent:
            @staticmethod
            def wait(_seconds: float) -> bool:
                return False

        engine = object.__new__(AntiAfkEngine)
        engine.config = Config()
        engine.stop_event = StopEvent()  # type: ignore[assignment]
        engine.controller = SimpleNamespace(focus=lambda _handle: True)
        pressed: list[int] = []
        engine._press = pressed.append  # type: ignore[method-assign]
        pause_states = iter((True, True, False))
        engine._is_pause_menu_open = (  # type: ignore[method-assign]
            lambda _game: next(pause_states))
        engine._is_marketplace = lambda _game: False  # type: ignore[method-assign]
        engine._raise_if_hospital = lambda _game: None  # type: ignore[method-assign]
        engine.status = lambda _message: None
        game = WindowInfo(7, "game", 1920, 1080, 0, 0, True)

        self.assertTrue(engine._return_to_world(game))
        self.assertEqual(pressed, [0x1B])

    def test_payday_menu_close_never_sends_speculative_second_escape(self) -> None:
        class StopEvent:
            @staticmethod
            def wait(_seconds: float) -> bool:
                return False

        engine = object.__new__(AntiAfkEngine)
        engine.config = Config()
        engine.stop_event = StopEvent()  # type: ignore[assignment]
        pressed: list[int] = []
        engine._press = pressed.append  # type: ignore[method-assign]
        engine._is_pause_menu_open = (  # type: ignore[method-assign]
            lambda _game: False)
        game = WindowInfo(7, "game", 1920, 1080, 0, 0, True)

        self.assertTrue(engine._close_payday_menu(game))
        self.assertEqual(pressed, [0x1B])


class ConfigTests(unittest.TestCase):
    def test_movement_defaults_match_upstream(self) -> None:
        config = Config()
        self.assertEqual(
            (config.cycle_min_seconds, config.cycle_max_seconds), (120.0, 180.0))
        self.assertEqual(
            (config.walk_min_seconds, config.walk_max_seconds), (1.5, 2.5))
        self.assertEqual(
            (config.turn_min_seconds, config.turn_max_seconds), (0.08, 0.18))

    def test_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            created = Config.load(path)
            self.assertEqual(created, Config.load(path))

    def test_discovers_launcher_and_rejects_wrong_executable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            launcher = root / "MajesticLauncher" / "Majestic Launcher.exe"
            launcher.parent.mkdir()
            launcher.touch()
            wrong = root / "MajesticLauncher" / "Other.exe"
            wrong.touch()

            self.assertEqual(discover_launcher_path("", [root]), launcher.resolve())
            self.assertTrue(is_launcher_executable(launcher))
            self.assertFalse(is_launcher_executable(wrong))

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

    def test_validates_inventory_key(self) -> None:
        Config(inventory_key="TAB").validate()
        Config(inventory_key="SPACE").validate()
        Config(inventory_key="F12").validate()
        Config(inventory_key="NUMPAD4").validate()
        Config(inventory_key="k").validate()
        with self.assertRaises(ValueError):
            Config(inventory_key="SPACE BAR").validate()
        Config(phone_close_key="PAGEUP").validate()
        with self.assertRaisesRegex(ValueError, "phone_close_key"):
            Config(phone_close_key="NOT A KEY").validate()

    def test_rejects_non_positive_safety_timeouts(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown_state_timeout_seconds"):
            Config(unknown_state_timeout_seconds=0).validate()
        with self.assertRaisesRegex(ValueError, "diagnostic_capture_interval_seconds"):
            Config(diagnostic_capture_interval_seconds=0).validate()

    def test_rejects_invalid_jitter_and_too_frequent_payday_check(self) -> None:
        with self.assertRaisesRegex(ValueError, "timing_jitter_ratio"):
            Config(timing_jitter_ratio=0.75).validate()
        with self.assertRaisesRegex(ValueError, "payday_check_interval_seconds"):
            Config(payday_check_interval_seconds=30).validate()

    def test_rejects_cycle_pause_longer_than_three_minutes(self) -> None:
        with self.assertRaisesRegex(ValueError, "cycle_max_seconds"):
            Config(cycle_max_seconds=181).validate()

    def test_validates_safety_probes(self) -> None:
        Config(safety_probes=[{
            "label": "captcha",
            "point": [960, 300],
            "color": [255, 0, 0],
        }]).validate()
        with self.assertRaisesRegex(ValueError, "safety_probes"):
            Config(safety_probes=[{"label": "broken"}]).validate()


class MovementSequenceTests(unittest.TestCase):
    def test_uses_original_w_a_s_c_order_twice_without_d(self) -> None:
        class StopEvent:
            def __init__(self) -> None:
                self.waits: list[float] = []

            @staticmethod
            def is_set() -> bool:
                return False

            def wait(self, seconds: float) -> bool:
                self.waits.append(seconds)
                return False

        engine = object.__new__(AntiAfkEngine)
        engine.config = Config()
        engine.stop_event = StopEvent()  # type: ignore[assignment]
        held: list[tuple[int, float]] = []
        engine._hold = lambda key, seconds: held.append(  # type: ignore[method-assign]
            (key, seconds))
        engine.status = lambda _message: None

        with patch(
                "antiafk.app.random.uniform",
                side_effect=lambda minimum, maximum: (minimum + maximum) / 2):
            self.assertTrue(engine._walk_sequence())

        self.assertEqual([key for key, _seconds in held], list(MOVEMENT_KEYS) * 2)
        self.assertNotIn(0x44, MOVEMENT_KEYS)  # D
        self.assertEqual(
            [seconds for key, seconds in held if key == 0x57], [2.0, 2.0])
        self.assertEqual(
            engine.stop_event.waits,  # type: ignore[union-attr]
            [0.2, 5.0, 5.0, 0.13, 0.2, 4.0, 4.0, 0.13, 0.5],
        )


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

    def test_pretty_keyboard_and_html_mode_are_sent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            controller = TelegramController(
                "test-token", Path(directory) / "binding.json", {})
            calls: list[tuple[str, dict[str, object]]] = []
            controller._call = (  # type: ignore[method-assign]
                lambda method, params, timeout=15: calls.append(
                    (method, params)) or {"ok": True})

            controller._send_message(
                123, "🛡 <b>AntiAFK</b>", parse_mode="HTML")

            self.assertEqual(calls[0][0], "sendMessage")
            params = calls[0][1]
            self.assertEqual(params["parse_mode"], "HTML")
            keyboard = json.loads(str(params["reply_markup"]))
            self.assertEqual(keyboard["keyboard"][0], [
                "▶️ Запустить", "⏹ Остановить"])
            self.assertEqual(
                keyboard["input_field_placeholder"],
                "Выберите действие AntiAFK")


class UiProfileTests(unittest.TestCase):
    def test_default_profile_scales_points(self) -> None:
        profile = UiProfile.majestic()
        self.assertEqual(profile.point("screen_center", 1280, 960), (640, 480))

    def test_custom_profile_overrides_single_point(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            path.write_text(json.dumps({
                "name": "custom",
                "points": {"marketplace_icon": [1000, 200]},
            }), encoding="utf-8")
            profile = UiProfile.load(str(path))
            self.assertEqual(profile.points["marketplace_icon"], (1000, 200))
            self.assertEqual(profile.points["hud_probe"], (1823, 27))
            self.assertEqual(profile.colors["hud"], (255, 255, 255, 35))

    def test_verify_mode_requires_custom_profile(self) -> None:
        with self.assertRaisesRegex(ValueError, "ui_profile_path"):
            Config(ui_profile_mode="verify").validate()


class SpawnTemplateTests(unittest.TestCase):
    def test_distance_and_persistent_match(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "templates.json"
            store = SpawnTemplateStore(path)
            reference = [10] * 81
            store.add("personal_house", reference)
            restored = SpawnTemplateStore(path)
            match = restored.match([12] * 81, threshold=0.1)
            self.assertIsNotNone(match)
            self.assertEqual(match.label, "personal_house")  # type: ignore[union-attr]
            self.assertLess(signature_distance(reference, [12] * 81), 0.01)


if __name__ == "__main__":
    unittest.main()
