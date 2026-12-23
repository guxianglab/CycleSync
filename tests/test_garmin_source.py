"""Unit tests for Garmin as a sync source (--source garmin)."""

import io
import os
import tempfile
import unittest
import zipfile
from unittest.mock import MagicMock, patch

from cyclesync.config import load_config
from cyclesync.platforms.garmin_auth import (
    _extract_fit_from_garmin_bytes,
    download_fit_file_garmin_api,
    parse_garmin_activity_time,
)
from cyclesync.schema import get_cli_schema
from cyclesync.sync.forward import _normalize_source, _normalize_targets


class TestGarminSourceSync(unittest.TestCase):
    def test_parse_garmin_activity_time(self) -> None:
        dt = parse_garmin_activity_time({"startTimeLocal": "2026-12-20 08:30:45"})
        self.assertEqual(dt.strftime("%Y-%m-%d %H:%M:%S"), "2026-12-20 08:30:45")
        self.assertIsNone(parse_garmin_activity_time({}))

    def test_extract_fit_from_zip_and_raw(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("123456_ACTIVITY.fit", b"MOCK_FIT_CONTENT")
        name, data = _extract_fit_from_garmin_bytes(buf.getvalue(), "fallback.fit")
        self.assertEqual(name, "123456_ACTIVITY.fit")
        self.assertEqual(data, b"MOCK_FIT_CONTENT")

        raw_name, raw_data = _extract_fit_from_garmin_bytes(b"RAW_FIT_BYTES", "fallback.fit")
        self.assertEqual(raw_name, "fallback.fit")
        self.assertEqual(raw_data, b"RAW_FIT_BYTES")

    def test_download_fit_file_garmin_api_and_dedup_skip(self) -> None:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("999.fit", b"FIT_PAYLOAD_999")
        zip_bytes = buf.getvalue()

        with tempfile.TemporaryDirectory() as tmp:
            state_file = os.path.join(tmp, "garmin_download_state_global.json")
            state = {}
            activity = {
                "activityId": 999,
                "activityName": "Morning Ride",
                "startTimeLocal": "2026-12-21 07:00:00",
            }
            fake_resp = MagicMock()
            fake_resp.content = zip_bytes
            fake_resp.raise_for_status = MagicMock()
            fake_requests = MagicMock()
            fake_requests.get.return_value = fake_resp

            with patch("cyclesync.platforms.garmin_auth.get_valid_garmin_access_token", return_value="tok"), patch(
                "cyclesync.platforms.garmin_auth._requests", return_value=fake_requests
            ):
                out1 = download_fit_file_garmin_api(
                    activity,
                    state,
                    storage_dir=tmp,
                    state_file=state_file,
                    state_dir=tmp,
                    region="global",
                )
                self.assertTrue(out1 and os.path.isfile(out1))
                with open(out1, "rb") as f:
                    self.assertEqual(f.read(), b"FIT_PAYLOAD_999")
                self.assertEqual(fake_requests.get.call_count, 1)

                # Re-downloading same activity should hit local state and skip HTTP GET
                out2 = download_fit_file_garmin_api(
                    activity,
                    state,
                    storage_dir=tmp,
                    state_file=state_file,
                    state_dir=tmp,
                    region="global",
                )
                self.assertEqual(out2, out1)
                self.assertEqual(fake_requests.get.call_count, 1)

    def test_normalize_source_and_targets(self) -> None:
        self.assertEqual(_normalize_source("garmin"), "garmin")
        self.assertEqual(_normalize_source(None), "onelap")
        cfg = load_config(os.path.join(tempfile.gettempdir(), "nonexistent_cyclesync_test.ini"))
        targets = _normalize_targets(["garmin,strava,onelap"], cfg, source="garmin")
        self.assertEqual(targets, ["strava", "onelap"])

    def test_schema_documents_source_option(self) -> None:
        schema = get_cli_schema()
        self.assertIn("--source", schema["commands"]["sync"]["options"])
        self.assertIn("--source", schema["commands"]["download"]["options"])


if __name__ == "__main__":
    unittest.main()
