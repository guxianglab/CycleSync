"""Unit tests for cyclesync.config and cyclesync.state."""

import os
import tempfile
import unittest

from cyclesync.config import (
    get_ini_value,
    init_config_file,
    load_config,
    mask_value,
    update_ini_values,
    validate_config,
)
from cyclesync.state import load_json_state, save_json_state, update_onelap_download_state


class TestConfigAndState(unittest.TestCase):
    def test_mask_value(self):
        self.assertEqual(mask_value("password", "secret123"), "se****23")
        self.assertEqual(mask_value("password", "abc"), "****")
        self.assertEqual(mask_value("password", ""), "")
        self.assertEqual(mask_value("username", "rider01"), "rider01")

    def test_init_load_set_validate(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "settings.ini")
            created_path, created = init_config_file(cfg_path)
            self.assertTrue(created)
            self.assertTrue(os.path.exists(created_path))

            # Second init without force does not overwrite
            _, created_again = init_config_file(cfg_path, force=False)
            self.assertFalse(created_again)

            update_ini_values(cfg_path, "onelap", {"username": "13811112222", "password": "realpassword"})
            update_ini_values(cfg_path, "strava", {"enable_sync": "true", "client_id": "12345", "client_secret": "mysecret99"})

            self.assertEqual(get_ini_value(cfg_path, "strava", "client_id"), "12345")

            cfg = load_config(cfg_path, required=True)
            self.assertTrue(cfg.config_exists)
            self.assertEqual(cfg.onelap_username, "13811112222")
            self.assertTrue(cfg.strava_enable_sync)
            self.assertEqual(cfg.enabled_forward_targets(), ["strava"])

            masked = cfg.to_masked_dict()
            self.assertEqual(masked["onelap"]["password"], "re****rd")
            self.assertEqual(masked["strava"]["client_secret"], "my****99")

            validation = validate_config(cfg)
            self.assertTrue(validation["valid"])
            self.assertTrue(any(w["field"] == "refresh_token" for w in validation["warnings"]))

    def test_validate_catches_placeholder_when_enabled(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "settings.ini")
            init_config_file(cfg_path)
            update_ini_values(cfg_path, "xoss", {"enable_sync": "true", "username": "13800138000", "password": "your_password_here"})
            cfg = load_config(cfg_path)
            validation = validate_config(cfg)
            self.assertFalse(validation["valid"])
            self.assertTrue(any(e["section"] == "xoss" for e in validation["errors"]))

    def test_state_persistence(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_path = os.path.join(tmpdir, "onelap_download_state.json")
            state = load_json_state(state_path)
            self.assertEqual(state, {})
            update_onelap_download_state(state, "rec_1", {"name": "Morning Ride"}, "ride.fit", "https://example.com/ride.fit")
            save_json_state(state, state_path)
            reloaded = load_json_state(state_path)
            self.assertEqual(reloaded["rec_1"]["filename"], "ride.fit")
            self.assertTrue(reloaded["rec_1"]["downloaded"])


if __name__ == "__main__":
    unittest.main()
