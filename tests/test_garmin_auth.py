"""Unit tests for Garmin OAuth helpers and persistent browser profile resolution."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch

from cyclesync.browser import get_default_browser_profile_dir
from cyclesync.platforms.garmin_auth import (
    build_garmin_sso_embed_url,
    build_oauth1_auth_header,
    extract_ticket_from_text,
    get_garmin_token_file,
    get_garmin_token_status,
    has_garmin_tokens,
)
from cyclesync.schema import get_cli_schema


class TestGarminAuthHelpers(unittest.TestCase):
    def test_extract_ticket_from_text(self) -> None:
        self.assertEqual(extract_ticket_from_text("ST-123456-abcDEF-sso"), "ST-123456-abcDEF-sso")
        self.assertEqual(
            extract_ticket_from_text("https://sso.garmin.cn/sso/embed?ticket=ST-999-xyz123_abc&foo=bar"),
            "ST-999-xyz123_abc",
        )
        self.assertEqual(
            extract_ticket_from_text('<html>var url = "https://sso.garmin.com/sso/embed?ticket=ST-555-qwertyuiop";</html>'),
            "ST-555-qwertyuiop",
        )
        self.assertIsNone(extract_ticket_from_text(""))
        self.assertIsNone(extract_ticket_from_text("no ticket here"))

    def test_build_garmin_sso_embed_url_regions(self) -> None:
        cn_url = build_garmin_sso_embed_url("cn")
        global_url = build_garmin_sso_embed_url("global")
        self.assertIn("https://sso.garmin.cn/sso/embed?", cn_url)
        self.assertIn("https://sso.garmin.com/sso/embed?", global_url)
        self.assertIn("embedWidget=true", cn_url)
        self.assertIn("embedWidget=true", global_url)
        self.assertIn("clientId=GarminConnect", cn_url)
        self.assertIn("clientId=GarminConnect", global_url)
        self.assertIn("locale=zh", cn_url)
        self.assertIn("locale=en", global_url)
        self.assertIn("consumeServiceTicket=false", global_url)

    def test_build_oauth1_auth_header_deterministic(self) -> None:
        h1 = build_oauth1_auth_header(
            "GET",
            "https://connectapi.garmin.com/oauth-service/oauth/preauthorized",
            "consumer_key",
            "consumer_secret",
            query_params={"ticket": "ST-123"},
            nonce="fixednonce",
            timestamp="1700000000",
        )
        h2 = build_oauth1_auth_header(
            "GET",
            "https://connectapi.garmin.com/oauth-service/oauth/preauthorized",
            "consumer_key",
            "consumer_secret",
            query_params={"ticket": "ST-123"},
            nonce="fixednonce",
            timestamp="1700000000",
        )
        self.assertEqual(h1, h2)
        self.assertTrue(h1.startswith("OAuth "))
        self.assertIn('oauth_consumer_key="consumer_key"', h1)
        self.assertIn('oauth_signature_method="HMAC-SHA1"', h1)
        self.assertIn('oauth_signature="', h1)

    def test_token_status_and_has_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertFalse(has_garmin_tokens(tmp, "cn"))
            status_empty = get_garmin_token_status(tmp, "cn")
            self.assertFalse(status_empty["has_oauth1"])
            self.assertFalse(status_empty["oauth2_valid"])

            token_file = get_garmin_token_file(tmp, "global")
            with open(token_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "region": "global",
                        "oauth1": {"oauth_token": "t1", "oauth_token_secret": "s1"},
                        "oauth2": {"access_token": "a2", "expires_at": 9999999999},
                        "saved_at": "2026-12-21 00:00:00",
                    },
                    f,
                )
            self.assertTrue(has_garmin_tokens(tmp, "global"))
            self.assertFalse(has_garmin_tokens(tmp, "cn"))
            status_global = get_garmin_token_status(tmp, "global")
            self.assertTrue(status_global["has_oauth1"])
            self.assertTrue(status_global["oauth2_valid"])
            self.assertEqual(status_global["region"], "global")

    def test_schema_includes_garmin_commands(self) -> None:
        schema = get_cli_schema()
        self.assertIn("garmin", schema["commands"])
        subs = schema["commands"]["garmin"]["subcommands"]
        self.assertIn("auth", subs)
        self.assertIn("test", subs)
        self.assertIn("latest", subs)


class TestPersistentBrowserProfile(unittest.TestCase):
    def test_default_profile_dir_respects_env(self) -> None:
        with patch.dict(os.environ, {"CYCLESYNC_BROWSER_PROFILE": "/tmp/custom_profile"}, clear=False):
            self.assertEqual(get_default_browser_profile_dir(), os.path.abspath("/tmp/custom_profile"))

    def test_default_profile_dir_uses_state_dir(self) -> None:
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CYCLESYNC_BROWSER_PROFILE", None)
            path = get_default_browser_profile_dir()
            self.assertTrue(path.endswith(os.path.join("browser_profile")))


if __name__ == "__main__":
    unittest.main()
