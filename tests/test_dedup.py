"""Unit tests for content-based (SHA-256) upload deduplication."""

import os
import tempfile
import unittest
from unittest.mock import patch

from cyclesync.platforms.garmin_auth import upload_files_to_garmin_api
from cyclesync.state import (
    compute_file_sha256,
    filter_pending_files,
    get_upload_state_file,
    load_json_state,
    record_uploaded_files,
)


class TestUploadDeduplication(unittest.TestCase):
    def test_sha256_dedup_catches_renamed_and_batch_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f1 = os.path.join(tmp, "ride_a.fit")
            f2 = os.path.join(tmp, "ride_b_renamed.fit")
            f3 = os.path.join(tmp, "ride_c_unique.fit")

            with open(f1, "wb") as f:
                f.write(b"FIT_DATA_ONE")
            with open(f2, "wb") as f:
                f.write(b"FIT_DATA_ONE")  # identical content, different filename
            with open(f3, "wb") as f:
                f.write(b"FIT_DATA_TWO")

            self.assertEqual(compute_file_sha256(f1), compute_file_sha256(f2))
            self.assertNotEqual(compute_file_sha256(f1), compute_file_sha256(f3))

            # Same-batch duplicate detection
            state = {}
            pending, skipped = filter_pending_files([f1, f2, f3], state)
            self.assertEqual(pending, [f1, f3])
            self.assertEqual(skipped, [f2])

            # Record f1 as uploaded, then f2 (renamed copy) should also be skipped
            state_file = get_upload_state_file(tmp, "xoss")
            record_uploaded_files(state, state_file, [f1])
            reloaded = load_json_state(state_file)
            pending2, skipped2 = filter_pending_files([f1, f2, f3], reloaded)
            self.assertEqual(pending2, [f3])
            self.assertEqual(skipped2, [f1, f2])

    def test_garmin_api_skips_locally_deduped_files_without_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fit_path = os.path.join(tmp, "ride.fit")
            with open(fit_path, "wb") as f:
                f.write(b"GARMIN_FIT_SAMPLE")

            state_file = get_upload_state_file(tmp, "garmin_cn")
            state = {}
            record_uploaded_files(state, state_file, [fit_path])

            with patch("cyclesync.platforms.garmin_auth.get_valid_garmin_access_token") as mock_token:
                res = upload_files_to_garmin_api([fit_path], tmp, region="cn")
                mock_token.assert_not_called()

            self.assertTrue(res["ok"])
            self.assertEqual(res["success"], 0)
            self.assertEqual(res["skipped"], 1)
            self.assertEqual(res["failed"], 0)
            self.assertEqual(res["items"][0]["reason"], "local_dedup")


if __name__ == "__main__":
    unittest.main()
