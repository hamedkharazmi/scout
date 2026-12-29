import json
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot
from aiogram.types import Chat, Message, Update, User

from scout.bot import make_dispatcher
from scout.control import transaction
from scout.operations import utc_start
from scout.project_discovery import ProjectDiscovery, load_catalog
from scout.store import open_store
from scout.x_collection import XCollection
from scout.x_discovery import DAY, XDiscovery, rank_search
from scout.x_quota import XQuota
from scout.x_sources import XSources

REPO = "https://github.com/example/synthetic"
README = "https://raw.githubusercontent.com/example/synthetic/main/README.md"
CATALOG = [{
    "repository": REPO, "name": "[X] Synthetic transcripts",
    "summary": "Turn a synthetic audio track into a local transcript.",
    "claims": [{"text":"The tool exports a transcript."}],
    "sources": [{"kind": "official", "url": README}],
    "license_url": "https://raw.githubusercontent.com/example/synthetic/main/LICENSE",
    "permission_basis": "Synthetic fixture.",
}]


def tweet(identifier, when, text, likes=0):
    return {"id": identifier, "author": "example", "createdAt": datetime.fromtimestamp(when, UTC).isoformat(),
            "text": text, "likeCount": likes}


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.context = open_store(self.path / "test.sqlite3")
        self.store = self.context.__enter__()
        self.addCleanup(self.context.__exit__, None, None, None)
        self.db = self.store.db
        self.discovery = XDiscovery(self.db)
        self.now = time.time()

    async def test_private_paste_replay_and_project_handoff(self):
        client = Bot("1000:synthetic")
        self.addAsyncCleanup(client.session.close)
        dispatcher = make_dispatcher(self.store.control, 1000, frozenset({123}))
        transport = AsyncMock(return_value=True)
        for index, (sender, host) in enumerate(((124, "x.com"), (123, "x.com"), (123, "twitter.com"))):
            message = Message(message_id=index + 1, date=datetime.now(UTC), chat=Chat(id=sender, type="private"),
                              from_user=User(id=sender, is_bot=False, first_name="Synthetic"),
                              text=f"https://{host}/example/status/123456789?s=20\n{README}")
            with patch.object(Bot, "__call__", transport):
                await dispatcher.feed_update(client, Update(update_id=index + 1, message=message))
        self.assertEqual(transport.await_count, 2)
        self.assertIn("queued", transport.await_args_list[0].args[0].text)
        self.assertIn("already recorded", transport.await_args_list[1].args[0].text)
        self.assertEqual(self.db.execute("SELECT count(*) FROM x_discovery_leads").fetchone()[0], 1)
        path = self.path / "catalog.json"
        path.write_text(json.dumps(CATALOG))
        projects = ProjectDiscovery(self.db, load_catalog(path), telegram=[], x=[])
        self.assertEqual(self.discovery.attach_projects(projects), 1)
        self.assertEqual(self.discovery.attach_projects(projects), 0)
        self.store.editorial.set_enabled(True)
        self.assertEqual(projects.admit(self.store.editorial), 1)
        self.assertEqual(projects.admit(self.store.editorial), 0)
        row = self.db.execute("SELECT text FROM editorial_inputs").fetchone()
        self.assertIn(README, row["text"])
        self.assertNotIn("123456789", row["text"])

    def account(self, credits):
        quota = XQuota(self.db)
        quota.configure("free", "test-free", "free", credits, daily_utc=True, approve=True)
        quota.set_key_slot("free", "primary", present=True)
        identifier = XSources(self.db).add("example", DAY)
        XSources(self.db).change(identifier, "enable")
        quota.allocate(identifier, "free")
        XCollection(self.db).authorize(identifier, 1)
        return quota, identifier

    async def test_shared_reserve_search_replay_and_no_read_with_supplied_link(self):
        quota, _ = self.account(1)
        provider = Mock()
        with patch("scout.x_collection.credential", return_value="synthetic"):
            self.assertEqual(self.discovery.run("free", self.path, allow_read=True, catalog=(), provider=provider),
                             {"search": "timeline_reserve", "lead_read": "no_pending_pick"})
            provider.tool.assert_not_called()
            quota.configure("free", "test-free", "free", 3, daily_utc=True, approve=True)
            self.discovery.pick("123456789", (REPO,))
            provider.tool.return_value = {"structuredContent": {"tweets": [
                tweet("987654321", self.now - 60, "Open source workflow " + REPO, 8),
                tweet("987654321", self.now - 60, "Open source workflow " + REPO, 8),
            ]}}
            report = self.discovery.run("free", self.path, allow_read=True, catalog=(), provider=provider)
            self.assertEqual((report["search"]["returned"], report["search"]["queued"]), (2, 1))
            self.assertEqual(report["lead_read"], "no_pending_pick")
            self.assertEqual(tuple(self.db.execute("SELECT likes,reposts,replies FROM x_discovery_metrics").fetchone()),(8,None,None))
            self.assertEqual(quota.status()[0]["charged"], {"search": 1})
            self.assertEqual(self.discovery.run("free", self.path, allow_read=True, catalog=(), provider=provider)
                             ["search"], "already_attempted")
            provider.tool.assert_called_once()
            self.assertEqual(provider.tool.call_args.args[1], "twitter-search")

    async def test_single_post_read_and_expiry_keeps_only_dedup_key(self):
        quota, _ = self.account(3)
        with transaction(self.db):
            self.assertEqual(quota.reserve_discovery("free", "search", "primary", self.now), "reserved")
        self.discovery.pick("123456789", ())
        provider = Mock()
        provider.tool.return_value = {"structuredContent": {"tweet": {"id": "123456789", "text": "Private fixture " + REPO}}}
        with patch("scout.x_collection.credential", return_value="synthetic"):
            report = self.discovery.run("free", self.path, allow_read=True, catalog=(), provider=provider)
            self.assertEqual(report["lead_read"]["queued"], 1)
            provider.tool.assert_called_once_with("synthetic", "twitter-read", {"tweet": "123456789"})
        self.assertEqual(self.discovery.recent()[0]["project_url"], REPO)
        with transaction(self.db):
            self.discovery._expire(self.now + DAY + 1)
        self.assertEqual(tuple(self.db.execute("SELECT post_id,project_url,state FROM x_discovery_leads").fetchone()),
                         (None, None, "expired"))

    async def test_search_ranks_recent_relevant_items_without_retaining_text(self):
        now = utc_start(self.now) + 600
        result = {"structuredContent": {"tweets": [
            tweet("1", now - 50, "Generic launch", 10000),
            tweet("2", now - 80, "Open source inference workflow " + REPO, 20),
            tweet("3", now - 1, "Free tier", 0),
            tweet("4", now - DAY - 1, "Open source inference workflow " + REPO, 10000),
        ]}}
        found, ranked = rank_search(result, now)
        self.assertEqual(found, 4)
        self.assertEqual([(row[0], row[1]) for row in ranked], [("2", (REPO,)), ("3", ())])
