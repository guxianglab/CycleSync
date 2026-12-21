"""Unit tests for platform parsers, OneLap signing, FIT coordinate transform, and legacy wrappers."""

import hashlib
import unittest
from datetime import datetime

from cyclesync.platforms.common import extract_datetimes_from_text, parse_activity_time_from_filename
from cyclesync.platforms.garmin import parse_garmin_usage_indicators, sort_garmin_upload_files_chronologically
from cyclesync.platforms.igpsport import parse_igpsport_activity_time
from cyclesync.platforms.onelap import (
    ONELAP_SIGN_KEY,
    build_onelap_fit_download_candidates,
    extract_onelap_fit_key,
    generate_onelap_sign_headers,
    parse_onelap_activity_time,
)
from cyclesync.platforms.strava import classify_strava_error
from cyclesync.platforms.xoss import parse_xoss_latest_activity_from_html
from cyclesync.transform.fit_coord import gcj02_to_wgs84


class TestPlatformsAndTransform(unittest.TestCase):
    def test_onelap_sign_headers_deterministic(self):
        headers = generate_onelap_sign_headers({"page": 1, "limit": 20}, nonce="abc123", timestamp="1700000000")
        expected_str = f"limit=20&nonce=abc123&page=1&timestamp=1700000000&key={ONELAP_SIGN_KEY}"
        expected_sign = hashlib.md5(expected_str.encode("utf-8")).hexdigest()
        self.assertEqual(headers["sign"], expected_sign)
        self.assertEqual(headers["nonce"], "abc123")
        self.assertEqual(headers["timestamp"], "1700000000")

    def test_onelap_fit_key_and_candidates(self):
        key = extract_onelap_fit_key({"data": {"fitUrl": "https://cdn.onelap.cn/a/b/ride%201.fit"}}, {})
        self.assertEqual(key, "https://cdn.onelap.cn/a/b/ride%201.fit")
        candidates = build_onelap_fit_download_candidates(key)
        self.assertIn("https://cdn.onelap.cn/a/b/ride%201.fit", candidates)
        self.assertIn("https://cdn.onelap.cn/a/b/ride 1.fit", candidates)
        self.assertIn("ride%201.fit", candidates)

    def test_onelap_time_parsing(self):
        dt = parse_onelap_activity_time({"start_riding_time": "2026-07-01 08:30:00"})
        self.assertEqual(dt, datetime(2026, 7, 1, 8, 30, 0))

    def test_xoss_html_parsing(self):
        html = """
        <div class="table_box">
          <table>
            <tr><td>2026-07-05 07:15:00</td><td>32.5km</td></tr>
            <tr><td>2026-07-01 06:00:00</td><td>20.0km</td></tr>
          </table>
        </div>
        """
        parsed = parse_xoss_latest_activity_from_html(html)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["activity_date"], "2026-07-05 07:15:00")

        mobile_html = "<div>2026-07-08-上午-晨骑 25.4 公里</div>"
        parsed_mobile = parse_xoss_latest_activity_from_html(mobile_html)
        self.assertIsNotNone(parsed_mobile)
        self.assertEqual(parsed_mobile["activity_date"], "2026-07-08 00:00:00")

        card_html = '<div class="workout-list"><div class="workout-item">2026-07-09 18:20:00 15km</div></div>'
        parsed_card = parse_xoss_latest_activity_from_html(card_html)
        self.assertIsNotNone(parsed_card)
        self.assertEqual(parsed_card["activity_date"], "2026-07-09 18:20:00")

    def test_garmin_usage_indicators_and_sort(self):
        data = {
            "performanceBasedIndicators": {
                "activityIndicators": {
                    "cycling": {"lastActivityDate": "2026-07-06T09:00:00Z", "lastActivityId": 999}
                }
            }
        }
        parsed = parse_garmin_usage_indicators(data)
        self.assertEqual(parsed["activity_date"], "2026-07-06 09:00:00")
        self.assertEqual(parsed["source"], "cycling")

        files = ["/tmp/2026-07-05_ride.fit", "/tmp/2026-07-01_ride.fit", "/tmp/2026-07-03_ride.fit"]
        ordered = sort_garmin_upload_files_chronologically(files)
        self.assertEqual(ordered, ["/tmp/2026-07-01_ride.fit", "/tmp/2026-07-03_ride.fit", "/tmp/2026-07-05_ride.fit"])

    def test_garmin_region_urls_and_login_check(self):
        from cyclesync.errors import CycleSyncError
        from cyclesync.platforms.garmin import get_garmin_urls, is_garmin_logged_in, normalize_garmin_region

        self.assertEqual(normalize_garmin_region("cn"), "cn")
        self.assertEqual(normalize_garmin_region("china"), "cn")
        self.assertEqual(normalize_garmin_region("global"), "global")
        self.assertEqual(normalize_garmin_region("com"), "global")
        self.assertEqual(normalize_garmin_region("intl"), "global")
        with self.assertRaises(CycleSyncError):
            normalize_garmin_region("mars")

        cn_urls = get_garmin_urls("cn")
        self.assertEqual(cn_urls["import_url"], "https://connect.garmin.cn/app/import-data")
        self.assertEqual(cn_urls["activities_url"], "https://connect.garmin.cn/modern/activities")

        global_urls = get_garmin_urls("global")
        self.assertEqual(global_urls["import_url"], "https://connect.garmin.com/app/import-data")
        self.assertEqual(global_urls["activities_url"], "https://connect.garmin.com/modern/activities")

        class FakeTab:
            def __init__(self, url):
                self.url = url

            def ele(self, selector, timeout=1):
                return None

        self.assertTrue(is_garmin_logged_in(FakeTab("https://connect.garmin.com/modern/home"), region="global"))
        self.assertFalse(is_garmin_logged_in(FakeTab("https://connect.garmin.com/modern/home"), region="cn"))
        self.assertFalse(is_garmin_logged_in(FakeTab("https://sso.garmin.com/sso/signin"), region="global"))
        self.assertTrue(is_garmin_logged_in(FakeTab("https://connect.garmin.cn/app/import-data"), region="cn"))

    def test_igpsport_time_parsing(self):
        dt = parse_igpsport_activity_time({"startTime": "2026.07.04"})
        self.assertEqual(dt, datetime(2026, 7, 4, 0, 0, 0))

    def test_strava_error_classification(self):
        self.assertEqual(classify_strava_error("duplicate of /activities/12345")[0], "duplicate")
        self.assertEqual(classify_strava_error("HTTP 401 Unauthorized")[0], "auth")
        self.assertEqual(classify_strava_error("429 Rate Limit Exceeded")[0], "rate_limit")

    def test_gcj02_to_wgs84(self):
        # Beijing (inside China) -> shifted
        wgs_lng, wgs_lat = gcj02_to_wgs84(116.404, 39.915)
        self.assertNotAlmostEqual(wgs_lng, 116.404, places=4)
        self.assertNotAlmostEqual(wgs_lat, 39.915, places=4)

        # San Francisco (outside China) -> unchanged
        sf_lng, sf_lat = gcj02_to_wgs84(-122.4194, 37.7749)
        self.assertEqual((sf_lng, sf_lat), (-122.4194, 37.7749))

    def test_common_parsers(self):
        times = extract_datetimes_from_text("骑行时间 2026年07月02日 09:30:00 距离 40km")
        self.assertEqual(times[0], datetime(2026, 7, 2, 9, 30, 0))
        self.assertEqual(parse_activity_time_from_filename("ride_2026-07-02_09-30-00.fit"), datetime(2026, 7, 2, 9, 30, 0))

    def test_fit_binary_in_place_transform_and_crc(self):
        import os
        import struct
        import tempfile

        from cyclesync.transform.fit_coord import (
            FIT_SINT32_INVALID,
            _degrees_to_semicircles,
            _semicircles_to_degrees,
            compute_fit_crc16,
            convert_fit_gcj02_to_wgs84,
            transform_fit_bytes_gcj02_to_wgs84,
        )

        # Build a valid FIT binary file with:
        # - Definition message for RECORD (global=20, local=1, little-endian) with:
        #   field 0 (position_lat, sint32=0x85), field 1 (position_long, sint32=0x85), plus 1 developer field (2 bytes)
        def_msg = bytearray()
        def_msg.append(0x40 | 0x20 | 1)  # normal definition header + dev_data flag + local_num=1
        def_msg.extend(struct.pack("<BBHB", 0, 0, 20, 2))  # reserved=0, arch=LE(0), global=20(RECORD), 2 fields
        def_msg.extend(bytes([0, 4, 0x85, 1, 4, 0x85]))  # lat, lng (sint32)
        def_msg.append(1)  # 1 developer field
        def_msg.extend(bytes([0, 2, 0]))  # dev field 0, size 2, dev index 0

        bj_lat = _degrees_to_semicircles(39.915)
        bj_lng = _degrees_to_semicircles(116.404)
        sf_lat = _degrees_to_semicircles(37.7749)
        sf_lng = _degrees_to_semicircles(-122.4194)

        dev_payload = b"\xAB\xCD"

        # Data record 1 (normal header): Beijing (should convert)
        rec1 = bytes([0x01]) + struct.pack("<ii", bj_lat, bj_lng) + dev_payload
        # Data record 2 (compressed timestamp header for local_num=1): San Francisco (outside China, skip)
        rec2 = bytes([0x80 | (1 << 5) | 0x05]) + struct.pack("<ii", sf_lat, sf_lng) + dev_payload
        # Data record 3 (normal header): FIT invalid sentinel (should skip)
        rec3 = bytes([0x01]) + struct.pack("<ii", FIT_SINT32_INVALID, FIT_SINT32_INVALID) + dev_payload

        data_section = bytes(def_msg) + rec1 + rec2 + rec3

        header_wo_crc = struct.pack("<BBHI4s", 14, 0x20, 2100, len(data_section), b".FIT")
        header_crc = compute_fit_crc16(header_wo_crc)
        header = header_wo_crc + struct.pack("<H", header_crc)
        file_crc = compute_fit_crc16(data_section)
        raw_fit = header + data_section + struct.pack("<H", file_crc)

        patched, converted, skipped = transform_fit_bytes_gcj02_to_wgs84(raw_fit)
        self.assertEqual(converted, 1)
        self.assertEqual(skipped, 1)
        self.assertEqual(len(patched), len(raw_fit))

        # Verify CRC-16 of patched file
        patched_data = patched[14:-2]
        patched_crc = struct.unpack("<H", patched[-2:])[0]
        self.assertEqual(patched_crc, compute_fit_crc16(patched_data))

        # Verify record 1 was converted to WGS84 and dev_payload preserved
        rec1_offset = 14 + len(def_msg) + 1
        new_bj_lat, new_bj_lng = struct.unpack_from("<ii", patched, rec1_offset)
        exp_lng, exp_lat = gcj02_to_wgs84(116.404, 39.915)
        self.assertAlmostEqual(_semicircles_to_degrees(new_bj_lat), exp_lat, places=5)
        self.assertAlmostEqual(_semicircles_to_degrees(new_bj_lng), exp_lng, places=5)
        self.assertEqual(patched[rec1_offset + 8 : rec1_offset + 10], dev_payload)

        # Verify record 2 (SF) and record 3 (invalid) untouched
        rec2_offset = rec1_offset + 10 + 1
        self.assertEqual(struct.unpack_from("<ii", patched, rec2_offset), (sf_lat, sf_lng))
        rec3_offset = rec2_offset + 10 + 1
        self.assertEqual(struct.unpack_from("<ii", patched, rec3_offset), (FIT_SINT32_INVALID, FIT_SINT32_INVALID))

        # End-to-end file conversion
        with tempfile.TemporaryDirectory() as tmpdir:
            in_path = os.path.join(tmpdir, "china_ride.fit")
            out_path = os.path.join(tmpdir, "china_ride_wgs84.fit")
            with open(in_path, "wb") as f:
                f.write(raw_fit)
            result_path = convert_fit_gcj02_to_wgs84(in_path, out_path)
            self.assertEqual(result_path, out_path)
            self.assertTrue(os.path.exists(out_path))


if __name__ == "__main__":
    unittest.main()
