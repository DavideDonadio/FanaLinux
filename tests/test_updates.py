"""Unit tests for version comparison (offline, no network)."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fanalinux.core import updates
from fanalinux.core.updates import get_local_version, is_newer


class TestUpdates(unittest.TestCase):
    def test_is_newer(self):
        self.assertTrue(is_newer("0.5.6", "v0.5.7"))
        self.assertTrue(is_newer("0.6.0", "0.6.1"))
        self.assertFalse(is_newer("0.6.0", "v0.6.0"))
        self.assertFalse(is_newer("0.6.1", "0.6.0"))
        self.assertFalse(is_newer("0.6.0", "0.6"))

    def test_local_version_resolves(self):
        self.assertTrue(get_local_version())

    def test_state_roundtrip(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            real = updates.STATE_PATH
            updates.STATE_PATH = f"{tmp}/update_state.json"
            try:
                self.assertEqual(updates.load_update_state(), {})
                updates.save_update_state("v0.9.9", "https://example.invalid/r")
                self.assertEqual(
                    updates.load_update_state(),
                    {"tag": "v0.9.9", "url": "https://example.invalid/r"},
                )
            finally:
                updates.STATE_PATH = real

    def test_check_latest_uses_web_redirect_without_api(self):
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.geturl.return_value = "https://github.com/DavideDonadio/FanaLinux/releases/tag/v0.10.1"
        with patch("urllib.request.urlopen", return_value=fake_resp) as m_open:
            tag, url = updates.check_latest(timeout=2)
        self.assertEqual(tag, "v0.10.1")
        self.assertEqual(url, "https://github.com/DavideDonadio/FanaLinux/releases/tag/v0.10.1")
        self.assertEqual(m_open.call_count, 1)
        req = m_open.call_args[0][0]
        self.assertEqual(req.full_url, updates.LATEST_URL)
        self.assertEqual(req.get_method(), "HEAD")

    def test_check_latest_falls_back_to_api_when_redirect_fails(self):
        api_payload = json.dumps({
            "tag_name": "v0.10.2",
            "html_url": "https://github.com/DavideDonadio/FanaLinux/releases/tag/v0.10.2",
        }).encode("utf-8")
        api_resp = MagicMock()
        api_resp.__enter__.return_value = api_resp
        api_resp.read.return_value = api_payload

        def side_effect(req, timeout=8):
            if req.full_url == updates.LATEST_URL:
                raise OSError("redirect failed")
            return api_resp

        with patch("urllib.request.urlopen", side_effect=side_effect) as m_open:
            tag, url = updates.check_latest(timeout=2)
        self.assertEqual(tag, "v0.10.2")
        self.assertEqual(url, "https://github.com/DavideDonadio/FanaLinux/releases/tag/v0.10.2")
        self.assertEqual(m_open.call_count, 2)

    def test_check_latest_returns_none_when_both_fail(self):
        with patch("urllib.request.urlopen", side_effect=OSError("offline")):
            self.assertEqual(updates.check_latest(timeout=2), (None, None))

    def test_driver_latest_upstream_version_uses_redirect(self):
        from fanalinux.core import driver_setup
        fake_resp = MagicMock()
        fake_resp.__enter__.return_value = fake_resp
        fake_resp.geturl.return_value = "https://github.com/gotzl/hid-fanatecff/releases/tag/0.3.0"
        with patch("urllib.request.urlopen", return_value=fake_resp) as m_open:
            ver = driver_setup.latest_upstream_version(timeout=2)
        self.assertEqual(ver, "0.3.0")
        self.assertEqual(m_open.call_count, 1)
        req = m_open.call_args[0][0]
        self.assertEqual(req.full_url, "https://github.com/gotzl/hid-fanatecff/releases/latest")
        self.assertEqual(req.get_method(), "HEAD")


if __name__ == "__main__":
    unittest.main()
