"""Unit tests for the zero-dependency CycleSync local Web GUI backend."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request

from cyclesync.config import get_ini_value, init_config_file, update_ini_values
from cyclesync.gui import TaskManager, create_gui_server


class TestGuiServer(unittest.TestCase):
    def _req(self, base_url: str, path: str, method: str = "GET", payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"{base_url}{path}",
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8")

    def test_gui_endpoints_and_secret_preservation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "settings.ini")
            init_config_file(cfg_path)
            update_ini_values(cfg_path, "onelap", {"username": "13811112222", "password": "supersecretpassword"})

            server = create_gui_server(config_path=cfg_path, host="127.0.0.1", port=0)
            host, port = server.server_address
            base_url = f"http://{host}:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            try:
                # HTML SPA & favicon assets
                status, ctype, body = self._req(base_url, "/")
                self.assertEqual(status, 200)
                self.assertIn("text/html", ctype)
                self.assertIn("CycleSync", body)
                self.assertIn("/icon.svg", body)

                for icon_path, expected_type in (
                    ("/icon.svg", "image/svg+xml"),
                    ("/icon.png", "image/png"),
                    ("/favicon.ico", "image/x-icon"),
                ):
                    with urllib.request.urlopen(f"{base_url}{icon_path}", timeout=5) as r:
                        self.assertEqual(r.status, 200)
                        self.assertIn(expected_type, r.headers.get("Content-Type", ""))
                        self.assertGreater(len(r.read()), 100)

                # Meta
                status, _, raw = self._req(base_url, "/api/meta")
                self.assertEqual(status, 200)
                meta = json.loads(raw)
                self.assertTrue(meta["ok"])
                self.assertEqual(meta["data"]["config_path"], cfg_path)

                # Status & Doctor
                status, _, raw = self._req(base_url, "/api/status")
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(raw)["ok"])

                status, _, raw = self._req(base_url, "/api/doctor")
                self.assertEqual(status, 200)
                self.assertTrue(json.loads(raw)["ok"])

                # Config GET masks password and reports has_secrets
                status, _, raw = self._req(base_url, "/api/config")
                self.assertEqual(status, 200)
                cfg_data = json.loads(raw)["data"]
                self.assertEqual(cfg_data["config"]["onelap"]["password"], "su****rd")
                self.assertTrue(cfg_data["has_secrets"]["onelap"]["password"])

                # Config POST with blank/masked password MUST preserve real password
                status, _, raw = self._req(
                    base_url,
                    "/api/config",
                    method="POST",
                    payload={
                        "config": {
                            "onelap": {"username": "13811112222", "password": ""},
                            "garmin": {"enable_sync": True, "username": "g@example.com", "password": "gpassword", "region": "global"},
                        }
                    },
                )
                self.assertEqual(status, 200)
                saved = json.loads(raw)["data"]
                self.assertTrue(saved["saved"])
                self.assertEqual(get_ini_value(cfg_path, "onelap", "password"), "supersecretpassword")
                self.assertEqual(get_ini_value(cfg_path, "garmin", "region"), "global")
                self.assertEqual(get_ini_value(cfg_path, "garmin", "enable_sync"), "true")

                # Strava auth URL generation
                status, _, raw = self._req(
                    base_url,
                    "/api/strava/auth-url",
                    method="POST",
                    payload={"client_id": "12345", "redirect_port": 8765},
                )
                self.assertEqual(status, 200)
                self.assertIn("strava.com/oauth/authorize", json.loads(raw)["data"]["auth_url"])
            finally:
                server.shutdown()
                server.server_close()

    def test_task_manager_logs_and_concurrency_guard(self):
        tm = TaskManager()
        gate = threading.Event()

        def job():
            tm.append_log("step 1")
            gate.wait(timeout=2)
            tm.append_log("step 2")
            return {"done": True}

        self.assertTrue(tm.start_task("sync", job))
        # Second concurrent task must be rejected
        self.assertFalse(tm.start_task("reverse-sync", lambda: {"done": False}))

        time.sleep(0.05)
        snap1 = tm.snapshot(since_offset=0)
        self.assertTrue(snap1["running"])
        self.assertIn("step 1", snap1["logs"])

        gate.set()
        for _ in range(40):
            snap2 = tm.snapshot(since_offset=snap1["next_offset"])
            if not snap2["running"]:
                break
            time.sleep(0.05)

        self.assertFalse(snap2["running"])
        self.assertEqual(snap2["result"], {"done": True})
        self.assertIn("step 2", snap2["logs"])


if __name__ == "__main__":
    unittest.main()
