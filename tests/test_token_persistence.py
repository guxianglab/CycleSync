"""Unit tests for OneLap and iGPSport token persistence and cache reuse."""

import tempfile
import unittest
from unittest.mock import MagicMock, patch

from cyclesync.platforms.igpsport import (
    IGPSportClient,
    load_igpsport_tokens,
    save_igpsport_tokens,
)
from cyclesync.platforms.onelap import (
    is_onelap_token_valid,
    load_onelap_auth_context,
    save_onelap_auth_context,
)


class TestTokenPersistence(unittest.TestCase):
    def test_onelap_auth_save_load_and_validate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(load_onelap_auth_context(tmp))

            save_onelap_auth_context(
                tmp,
                {"token": "tok_123", "cookies": {"sid": "abc"}, "user_info": {"name": "rider"}},
            )
            loaded = load_onelap_auth_context(tmp)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["token"], "tok_123")
            self.assertEqual(loaded["cookies"], {"sid": "abc"})
            self.assertTrue(bool(loaded.get("saved_at")))

            session = MagicMock()
            ok_resp = MagicMock(status_code=200)
            ok_resp.json.return_value = {"code": 0, "data": {"list": []}}
            session.post.return_value = ok_resp
            self.assertTrue(is_onelap_token_valid(session, loaded))

            expired_resp = MagicMock(status_code=401)
            session.post.return_value = expired_resp
            self.assertFalse(is_onelap_token_valid(session, loaded))

            bad_msg_resp = MagicMock(status_code=200)
            bad_msg_resp.json.return_value = {"code": 200, "msg": "token 已过期"}
            session.post.return_value = bad_msg_resp
            self.assertFalse(is_onelap_token_valid(session, loaded))

    def test_igpsport_token_save_load_and_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(load_igpsport_tokens(tmp), {})

            save_igpsport_tokens(
                tmp,
                {"access_token": "igp_access", "refresh_token": "igp_refresh", "token_type": "Bearer"},
            )
            loaded = load_igpsport_tokens(tmp)
            self.assertEqual(loaded["access_token"], "igp_access")
            self.assertEqual(loaded["refresh_token"], "igp_refresh")

            client = IGPSportClient("u", "p", state_dir=tmp)
            self.assertEqual(client.token, "igp_access")

            with patch.object(client, "get_activities_page", return_value={"rows": []}) as mock_page, patch(
                "cyclesync.platforms.igpsport.urllib.request.urlopen"
            ) as mock_urlopen:
                self.assertTrue(client.login())
                mock_page.assert_called_once_with(page=1, page_size=1)
                mock_urlopen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
