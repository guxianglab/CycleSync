"""Unit tests for the CycleSync CLI and stdio MCP server."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

from cyclesync.cli import run_cli
from cyclesync.mcp_server import handle_jsonrpc_message


class TestCLIAndMCP(unittest.TestCase):
    def _run_cli_json(self, argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = run_cli(argv)
        raw = buf.getvalue().strip()
        return exit_code, json.loads(raw)

    def test_schema_command(self):
        code, payload = self._run_cli_json(["schema"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["name"], "cyclesync")
        self.assertIn("sync", payload["commands"])
        self.assertIn("mcp", payload["commands"])
        self.assertIn("CAPTCHA_REQUIRED", payload["error_codes"])

    def test_config_lifecycle_and_flag_order(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "settings.ini")

            # Global flags AFTER subcommand
            code, res = self._run_cli_json(["config", "init", "--config", cfg_path, "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["data"]["created"])

            # Global flags BEFORE subcommand
            code, res = self._run_cli_json(["--config", cfg_path, "--json", "config", "set", "strava", "client_id", "98765"])
            self.assertEqual(code, 0)
            self.assertTrue(res["data"]["updated"])

            code, res = self._run_cli_json(["config", "set", "strava", "client_secret", "supersecret", "--config", cfg_path, "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(res["data"]["value"], "su****et")

            code, res = self._run_cli_json(["config", "show", "--config", cfg_path, "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(res["data"]["config"]["strava"]["client_id"], "98765")
            self.assertEqual(res["data"]["config"]["strava"]["client_secret"], "su****et")

            # Non-interactive strava auth returns structured AUTH_REQUIRED + auth_url
            code, res = self._run_cli_json(["strava", "auth", "--config", cfg_path, "--json", "--non-interactive"])
            self.assertEqual(code, 13)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"]["code"], "AUTH_REQUIRED")
            self.assertIn("strava.com/oauth/authorize", res["error"]["details"]["auth_url"])

    def test_status_and_upload_dry_run(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "settings.ini")
            fit_path = os.path.join(tmpdir, "sample.fit")
            with open(fit_path, "wb") as f:
                f.write(b"fake-fit-data")

            self._run_cli_json(["config", "init", "--config", cfg_path, "--json"])

            code, res = self._run_cli_json(["status", "--config", cfg_path, "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["data"]["config_exists"])

            code, res = self._run_cli_json(["upload", "--targets", "strava", "--dry-run", fit_path, "--config", cfg_path, "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(res["ok"])
            self.assertTrue(res["data"]["dry_run"])
            self.assertEqual(res["data"]["file_count"], 1)

    def test_mcp_protocol_handshake_and_tools(self):
        # initialize
        init_resp = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
        )
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "cyclesync")

        # notification returns None
        self.assertIsNone(handle_jsonrpc_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))

        # ping
        self.assertEqual(handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"], {})

        # tools/list
        tools_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tool_names = [t["name"] for t in tools_resp["result"]["tools"]]
        self.assertIn("cyclesync_sync", tool_names)
        self.assertIn("cyclesync_status", tool_names)
        self.assertIn("cyclesync_doctor", tool_names)

        # tools/call
        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "settings.ini")
            call_resp = handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "cyclesync_status", "arguments": {"config_path": cfg_path}},
                }
            )
            self.assertFalse(call_resp["result"]["isError"])
            body = json.loads(call_resp["result"]["content"][0]["text"])
            self.assertFalse(body["config_exists"])

    def test_short_flags_env_json_and_human_output(self):
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            cfg_path = os.path.join(tmpdir, "settings.ini")
            # Short flag -c and -q with human-readable output (no --json)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = run_cli(["config", "init", "-c", cfg_path, "-q"])
            self.assertEqual(code, 0)
            self.assertIn("Created:", buf.getvalue())

            buf_status = io.StringIO()
            with redirect_stdout(buf_status):
                code = run_cli(["status", "-c", cfg_path, "-q"])
            self.assertEqual(code, 0)
            out = buf_status.getvalue()
            self.assertIn("CycleSync v", out)
            self.assertIn("Config:", out)

            # CYCLESYNC_OUTPUT=json forces JSON output without --json flag
            with mock.patch.dict(os.environ, {"CYCLESYNC_OUTPUT": "json"}, clear=False):
                code, res = self._run_cli_json(["status", "-c", cfg_path])
                self.assertEqual(code, 0)
                self.assertTrue(res["ok"])
                self.assertEqual(res["command"], "status")

    def test_windows_browser_detection(self):
        from unittest import mock
        from cyclesync.browser import detect_browser_binary

        with tempfile.TemporaryDirectory() as tmpdir:
            fake_chrome = os.path.join(tmpdir, "Google", "Chrome", "Application", "chrome.exe")
            os.makedirs(os.path.dirname(fake_chrome), exist_ok=True)
            with open(fake_chrome, "wb") as f:
                f.write(b"MZ")

            env_patch = {
                "CHROME_BIN": "",
                "CHROMIUM_BIN": "",
                "PROGRAMFILES": tmpdir,
                "PROGRAMFILES(X86)": "",
                "LOCALAPPDATA": "",
            }
            with mock.patch("cyclesync.browser.os.name", "nt"), \
                 mock.patch("cyclesync.browser.shutil.which", return_value=None), \
                 mock.patch("cyclesync.browser._detect_windows_registry_browsers", return_value=[]), \
                 mock.patch.dict(os.environ, env_patch, clear=False):
                detected = detect_browser_binary()
                self.assertEqual(detected, fake_chrome)


if __name__ == "__main__":
    unittest.main()
