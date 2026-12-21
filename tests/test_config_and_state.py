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

    def test_garmin_region_config_and_validation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "settings.ini")
            init_config_file(cfg_path)
            update_ini_values(
                cfg_path,
                "garmin",
                {"enable_sync": "true", "username": "user@example.com", "password": "realpassword", "region": "global"},
            )
            cfg = load_config(cfg_path)
            self.assertEqual(cfg.garmin_region, "global")
            self.assertTrue(cfg.to_masked_dict()["garmin"]["gcj02_to_wgs84"])
            self.assertTrue(validate_config(cfg)["valid"])

            update_ini_values(cfg_path, "garmin", {"region": "invalid_region"})
            bad_cfg = load_config(cfg_path)
            bad_val = validate_config(bad_cfg)
            self.assertFalse(bad_val["valid"])
            self.assertTrue(any(e["field"] == "region" for e in bad_val["errors"]))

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

    def test_xdg_directory_resolution(self):
        from unittest import mock
        from cyclesync.config import resolve_config_path

        with tempfile.TemporaryDirectory() as tmpdir:
            xdg_cfg = os.path.join(tmpdir, "xdg_config")
            xdg_state = os.path.join(tmpdir, "xdg_state")
            xdg_data = os.path.join(tmpdir, "xdg_data")
            env_patch = {
                "XDG_CONFIG_HOME": xdg_cfg,
                "XDG_STATE_HOME": xdg_state,
                "XDG_DATA_HOME": xdg_data,
                "CYCLESYNC_CONFIG": "",
                "CYCLESYNC_STATE_DIR": "",
                "CYCLESYNC_DATA_DIR": "",
            }
            old_cwd = os.getcwd()
            try:
                os.chdir(tmpdir)
                with mock.patch("cyclesync.config.os.name", "posix"), mock.patch.dict(os.environ, env_patch, clear=False):
                    resolved = resolve_config_path()
                    self.assertEqual(resolved, os.path.join(xdg_cfg, "cyclesync", "settings.ini"))
                    cfg = load_config(resolved)
                    self.assertEqual(cfg.onelap_download_state_file, os.path.join(xdg_state, "cyclesync", "onelap_download_state.json"))
                    self.assertEqual(cfg.resolved_storage_dir, os.path.join(xdg_data, "cyclesync", "downloads"))

                appdata = os.path.join(tmpdir, "AppDataRoaming")
                localappdata = os.path.join(tmpdir, "AppDataLocal")
                win_env_patch = {
                    "APPDATA": appdata,
                    "LOCALAPPDATA": localappdata,
                    "CYCLESYNC_CONFIG": "",
                    "CYCLESYNC_STATE_DIR": "",
                    "CYCLESYNC_DATA_DIR": "",
                }
                with mock.patch("cyclesync.config.os.name", "nt"), mock.patch.dict(os.environ, win_env_patch, clear=False):
                    resolved_win = resolve_config_path()
                    self.assertEqual(resolved_win, os.path.join(appdata, "cyclesync", "settings.ini"))
                    cfg_win = load_config(resolved_win)
                    self.assertEqual(cfg_win.onelap_download_state_file, os.path.join(localappdata, "cyclesync", "state", "onelap_download_state.json"))
                    self.assertEqual(cfg_win.resolved_storage_dir, os.path.join(localappdata, "cyclesync", "data", "downloads"))
            finally:
                os.chdir(old_cwd)


if __name__ == "__main__":
    unittest.main()
