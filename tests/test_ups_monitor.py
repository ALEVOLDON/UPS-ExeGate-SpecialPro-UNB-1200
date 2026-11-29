import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from app.protocol import estimate_battery_pct, normalize_battery_voltage, parse_f_response
from app import shutdown_manager as sm_mod
from app.shutdown_manager import ShutdownManager
from app.tray_icon import UPSTrayIcon


class TestProtocol(unittest.TestCase):
    def test_normalize_battery_voltage_modes(self):
        self.assertEqual(normalize_battery_voltage(12.8, "auto"), (12.8, 1.0))
        self.assertEqual(normalize_battery_voltage(25.6, "auto"), (12.8, 2.0))
        self.assertEqual(normalize_battery_voltage(51.2, "auto"), (12.8, 4.0))
        v36, d36 = normalize_battery_voltage(38.4, "36v")
        self.assertAlmostEqual(v36, 12.8, places=6)
        self.assertEqual(d36, 3.0)
        self.assertEqual(normalize_battery_voltage("bad", "auto"), (0.0, 1.0))

    def test_estimate_battery_pct(self):
        self.assertEqual(estimate_battery_pct(12.8, False, False), 100)
        self.assertEqual(estimate_battery_pct(25.6, False, False, "24v"), 100)
        self.assertEqual(estimate_battery_pct(10.0, True, False), 0)
        self.assertLessEqual(estimate_battery_pct(10.5, True, True), 10)

    def test_parse_online(self):
        res = parse_f_response("F(225.0 225.0 225.0 020 50.0 13.5 28.0 00000001\r", rated_watts=750)
        self.assertIsNotNone(res)
        self.assertEqual(res["mode_code"], "ONLINE")
        self.assertFalse(res["is_avr"])
        self.assertEqual(res["load_watts"], 150)

    def test_parse_avr_boost_with_bit(self):
        res = parse_f_response("F(195.0 195.0 230.0 016 50.0 13.4 30.0 00100001\r")
        self.assertIsNotNone(res)
        self.assertEqual(res["mode_code"], "AVR_BOOST")
        self.assertTrue(res["is_avr_boost"])
        self.assertFalse(res["is_avr_trim"])

    def test_parse_avr_trim_with_bit(self):
        # Regression test: avr_bit=1 with out_v < in_v must be AVR_TRIM, not AVR_BOOST
        res = parse_f_response("F(255.0 255.0 220.0 016 50.0 13.4 30.0 00100001\r")
        self.assertIsNotNone(res)
        self.assertEqual(res["mode_code"], "AVR_TRIM")
        self.assertTrue(res["is_avr_trim"])
        self.assertFalse(res["is_avr_boost"])

    def test_parse_avr_generic_when_equal_voltage(self):
        res = parse_f_response("F(220.0 220.0 220.0 016 50.0 13.4 30.0 00100001\r")
        self.assertIsNotNone(res)
        self.assertEqual(res["mode_code"], "AVR")
        self.assertTrue(res["is_avr"])

    def test_parse_battery_mode(self):
        res = parse_f_response("F(000.0 000.0 220.0 030 50.0 12.1 31.0 10000001\r")
        self.assertIsNotNone(res)
        self.assertEqual(res["mode_code"], "BATTERY")
        self.assertTrue(res["is_battery"])
        self.assertFalse(res["is_avr"])

    def test_parse_corrupted_frame_rejected(self):
        self.assertIsNone(parse_f_response("F(4211.0 000.0 220.0 016 50.0 12.8 30.0 00000001\r"))
        self.assertIsNone(parse_f_response("garbage"))


class TestShutdownManager(unittest.TestCase):
    def test_sanitize_and_atomic_save(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "app_settings.json")
            with patch.object(sm_mod, "SETTINGS_FILE", settings_path):
                mgr = ShutdownManager()
                saved = mgr.save_settings({
                    "shutdown_battery_pct": 2,   # clamped to 5
                    "shutdown_delay_sec": 9999,  # clamped to 3600
                    "electricity_tariff": -5,    # clamped to 0.0
                    "language": "ru",
                    "unknown_key": "ignored",
                })
                self.assertEqual(saved["shutdown_battery_pct"], 5)
                self.assertEqual(saved["shutdown_delay_sec"], 3600)
                self.assertEqual(saved["electricity_tariff"], 0.0)
                self.assertEqual(saved["language"], "ru")
                self.assertNotIn("unknown_key", saved)

                with open(settings_path, "r", encoding="utf-8") as f:
                    on_disk = json.load(f)
                self.assertEqual(on_disk["language"], "ru")

                with self.assertRaises(ValueError):
                    mgr.save_settings("not-a-dict")

    def test_trigger_and_cancel_shutdown_no_shell(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            settings_path = os.path.join(tmpdir, "app_settings.json")
            with patch.object(sm_mod, "SETTINGS_FILE", settings_path), \
                 patch.object(sm_mod.subprocess, "run") as mock_run:
                mgr = ShutdownManager()
                mgr.update_status({"connected": True, "is_battery": True, "batt_pct": 10})
                self.assertTrue(mgr.shutdown_active)
                if sm_mod.sys.platform == "win32":
                    args, kwargs = mock_run.call_args
                    self.assertIsInstance(args[0], list)
                    self.assertNotIn("shell", kwargs)

                # Mains restored -> auto cancel
                mgr.update_status({"connected": True, "is_battery": False, "batt_pct": 10})
                self.assertFalse(mgr.shutdown_active)


class TestTrayIcon(unittest.TestCase):
    def test_tray_update_does_not_raise(self):
        tray = UPSTrayIcon()
        tray.running = True
        tray.icon = MagicMock()
        ups_status = {
            "connected": True,
            "status_color": "#10b981",
            "mode_title": "ONLINE",
            "mode_title_ru": "СЕТЬ В НОРМЕ",
            "in_v": 225.0,
            "batt_pct": 100,
        }
        shutdown_status = {
            "shutdown_active": False,
            "settings": {"language": "ru", "ups_model": "UNB-1200"},
        }
        tray.update(ups_status, shutdown_status)
        self.assertIn("UNB-1200", tray.current_title)
        self.assertIn("225.0V", tray.current_title)
        self.assertEqual(tray.last_color, "#10b981")


if __name__ == "__main__":
    unittest.main()
