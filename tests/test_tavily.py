import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from scout.store import open_store
from scout.tavily import TavilyError, TavilySearch, read_key, tavily_http

FREE = {"account": {"current_plan": "Researcher", "plan_limit": 1000, "plan_usage": 100,
                    "paygo_limit": 0, "paygo_usage": 0}, "key": {"usage": 100, "limit": None}}
KEY = "tvly-synthetic-credential-test"
URL = "https://github.com/example/project"


class TavilyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        store = open_store(Path(folder.name) / "scout.sqlite3")
        self.db = store.__enter__().db
        self.addCleanup(store.__exit__, None, None, None)

    async def test_filter_cache_and_monthly_budget(self):
        provider = TavilySearch(self.db, day_limit=3, month_limit=1)
        transport = AsyncMock(side_effect=[FREE, {"credits": 1, "urls": [URL, "https://t.me/sample", "http://example.org"]}])
        with patch("scout.tavily.read_key", return_value=KEY), patch.object(provider, "_request", transport):
            self.assertEqual(await provider.search("Example project"), [URL])
            self.assertEqual(await provider.search("example project"), [URL])
            with self.assertRaisesRegex(TavilyError, "budget"):
                await provider.search("Another project")
        self.assertEqual(transport.await_count, 2)
        self.assertEqual(provider.usage()["monthly"], dict(requests=1, reported_credits=1, reserved_credits=1))

    async def test_refuses_paid_or_exhausted_plan_before_search(self):
        provider = TavilySearch(self.db)
        for changes, code in (({"paygo_limit": 50}, "plan"), ({"current_plan": "Project"}, "plan"),
                              ({"plan_usage": 1000}, "allowance")):
            value = {**FREE, "account": {**FREE["account"], **changes}}
            transport = AsyncMock(return_value=value)
            with patch("scout.tavily.read_key", return_value=KEY), patch.object(provider, "_request", transport):
                with self.assertRaises(TavilyError) as error:
                    await provider.search("Example")
            self.assertEqual(error.exception.code, code)
            transport.assert_awaited_once_with(KEY, None)
        self.assertEqual(provider.usage()["daily"]["requests"], 0)

    async def test_ambiguous_failed_post_uses_reserved_credit(self):
        provider = TavilySearch(self.db, day_limit=1)
        transport = AsyncMock(side_effect=[FREE, TavilyError("unavailable")])
        with patch("scout.tavily.read_key", return_value=KEY), patch.object(provider, "_request", transport):
            with self.assertRaises(TavilyError):
                await provider.search("Example")
            with self.assertRaisesRegex(TavilyError, "budget"):
                await provider.search("Example")
        self.assertEqual(provider.usage()["daily"], dict(requests=1, reported_credits=0, reserved_credits=1))

    def test_fixed_host_and_basic_request_redirect_does_not_receive_key(self):
        fetcher = Mock(timeout=1)
        fetcher._addresses.return_value = ["8.8.8.8"]
        conn = Mock()
        conn.getresponse.return_value = Mock(status=302)
        with patch("scout.tavily._PinnedHTTPSConnection", return_value=conn) as open_conn:
            self.assertEqual(tavily_http((KEY, "Example docs"), fetcher), {"tavily_error": "unavailable"})
        self.assertEqual(open_conn.call_args.args[:2], ("api.tavily.com", "8.8.8.8"))
        conn.request.assert_called_once()
        method, path, body, headers = conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/search"))
        self.assertIn(b'"search_depth": "basic"', body)
        self.assertIn(b'"auto_parameters": false', body)
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_private_key_file_and_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "key"
            path.write_text(KEY)
            with patch.dict(os.environ, {"SCOUT_TAVILY_KEY_FILE": str(path)}):
                with self.assertRaises(TavilyError):
                    read_key()
                path.chmod(0o600)
                self.assertEqual(read_key(), KEY)
            link = Path(folder) / "link"
            link.symlink_to(path)
            with patch.dict(os.environ, {"SCOUT_TAVILY_KEY_FILE": str(link)}):
                with self.assertRaises(TavilyError):
                    read_key()
