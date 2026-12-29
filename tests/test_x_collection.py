import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scout.store import open_store
from scout.x_collection import DAY, XCollection
from scout.x_provider import ProviderFailure, SuperpowersTimeline, TimelinePage, TimelinePost, credential, parse_page
from scout.x_quota import XQuota
from scout.x_sources import XSources

NOW = 20_001 * DAY + 60


def post(identifier, text="fixture"):
    return TimelinePost(str(identifier), NOW - 30, text)


class TimelineAdapterTests(unittest.TestCase):
    def test_systemd_protected_group_readable_credential(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", {"CREDENTIALS_DIRECTORY": directory}):
            root = Path(directory)
            path = root / "x.personal-free.primary"
            path.write_text("synthetic-credential")
            path.chmod(0o440)
            self.assertEqual(credential(root, "personal-free", "primary"), "synthetic-credential")

    def test_individual_tool_calls_and_normalization(self):
        tweet = {"id": "123", "author": {"userName": "Fixture", "id": "45"},
                 "createdAt": "2025-01-01T00:00:00Z", "text": "synthetic"}
        result = {"content": [{"type": "text", "text": json.dumps({"tweets": [tweet], "nextCursor": "next"})}]}
        provider = SuperpowersTimeline()
        with patch.object(provider, "_post", side_effect=[
            ({"protocolVersion": "2025-11-25"}, "test-session"), ({}, None), (result, None)
        ]) as rpc:
            page = provider.timeline("placeholder", "fixture", "prior", 5)
        self.assertEqual(page.posts[0].id, "123")
        self.assertEqual((page.cursor, page.author_id), ("next", "45"))
        self.assertEqual(rpc.call_args.args[1:3], ("tools/call", {
            "name": "twitter-user-tweets", "arguments": {"handle": "fixture", "count": 5, "cursor": "prior"}
        }))
        self.assertEqual(rpc.call_args.args[0]["Mcp-Session-Id"], "test-session")
        with self.assertRaisesRegex(ProviderFailure, "invalid_post"):
            parse_page(result, "another", 5)

    def test_paginated_text_can_have_a_trailing_stats_line(self):
        raw = json.dumps({"tweets": [{"id": "123", "author": "fixture", "createdAt": "2025-01-01T00:00:00Z",
                                     "text": "synthetic"}], "nextCursor": "opaque"})
        content = {"type": "text", "text": raw + "\n\n[Stats: returned 1 post]"}
        page = parse_page({"content": [content]}, "fixture", 5)
        self.assertEqual((len(page.posts), page.cursor), (1, "opaque"))
        content["text"] = raw + '\n{"error":"second payload"}'
        with self.assertRaisesRegex(ProviderFailure, "invalid_response"):
            parse_page({"content": [content]}, "fixture", 5)


class XCollectionTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "state.sqlite3"
        self.keys = Path(root.name) / "credentials"
        self.provider = Mock()
        self.clock = patch("time.time", return_value=NOW).start()
        self.addCleanup(patch.stopall)

    def configure(self, store, handle="fixture", plan="free", credits=20):
        sources = XSources(store.db)
        quota = XQuota(store.db)
        source = sources.add(handle, 900)
        quota.configure(plan, handle, plan, credits, daily_utc=True, approve=plan == "free")
        quota.set_key_slot(plan, "primary", present=True)
        quota.set_key_slot(plan, "secondary", present=True)
        quota.allocate(source, plan)
        sources.change(source, "enable")
        directory = self.keys / plan
        directory.mkdir(parents=True)
        path = directory / "secondary"
        path.write_text(f"fixture-{plan}")
        path.chmod(0o600)
        return source

    def test_poll_resume_backfill_edit_and_verified_deletion(self):
        with open_store(self.path) as store:
            source = self.configure(store)
            collector = XCollection(store.db, self.provider, self.keys)
            self.assertEqual(collector.step(), 0)
            collector.authorize(source, 2)
            self.provider.timeline.return_value = TimelinePage((post(10),), "opaque", "2")
            self.assertEqual(collector.step(), 1)
            collector.queue_backfill(source, 2)
            self.provider.timeline.return_value = TimelinePage((post(10), post(9)), "history", "2")
            self.assertEqual(collector.step(), 1)
            self.assertEqual(collector.status(source)["history_remaining"], 1)
        self.clock.return_value += 900
        with open_store(self.path) as store:
            collector = XCollection(store.db, self.provider, self.keys)
            self.provider.timeline.return_value = TimelinePage((post(13),), "live", "2")
            self.assertEqual(collector.step(), 1)
            self.assertEqual(store.db.execute("SELECT checkpoint FROM x_collection_state").fetchone()[0], "10")
        with open_store(self.path) as store:
            collector = XCollection(store.db, self.provider, self.keys)
            self.provider.timeline.return_value = TimelinePage((post(12), post(10, "edited")), None, "2")
            self.assertEqual(collector.step(), 1)
            self.assertEqual(self.provider.timeline.call_args.args, ("fixture-free", "fixture", "live", 20))
            self.assertEqual(store.db.execute("SELECT checkpoint FROM x_collection_state").fetchone()[0], "13")
            self.assertIsNotNone(store.db.execute("SELECT edited_at FROM x_timeline_posts WHERE post_id='10'").fetchone()[0])
            collector.delete_post(source, "9")
            self.provider.timeline.return_value = TimelinePage((post(10, "stale"), post(9), post(8)), None, "2")
            self.assertEqual(collector.step(), 1)
            self.assertEqual(self.provider.timeline.call_args.args[2], "history")
            posts = dict(store.db.execute("SELECT post_id,text FROM x_timeline_posts"))
            self.assertEqual(posts, {"8": "fixture", "10": "edited", "12": "fixture", "13": "fixture"})
            self.assertEqual(collector.status(source)["history_status"], "end_of_available_history")
            self.assertEqual(XQuota(store.db).status()[0]["charged"], {"poll": 3, "backfill": 2})
            self.assertEqual(store.db.execute("SELECT count(*) FROM editorial_inputs").fetchone()[0], 0)
            self.clock.return_value += 3 * DAY
            XSources(store.db).change(source, "disable")
            collector.step()
            self.assertEqual(store.db.execute("SELECT count(*) FROM x_timeline_posts").fetchone()[0], 0)

    def test_holds_account_quota_and_paid_approval(self):
        with open_store(self.path) as store:
            free = self.configure(store, credits=1)
            paid = self.configure(store, "other", "paid")
            collector = XCollection(store.db, self.provider, self.keys)
            for source in (free, paid):
                collector.authorize(source, 2)
            self.provider.timeline.side_effect = ProviderFailure("quota_exhausted")
            self.assertEqual(collector.step(), 1)
            self.assertEqual(collector.step(), 0)
            self.assertEqual(collector.status(free)["status"], "quota_exhausted")
            self.assertEqual(collector.status(paid)["status"], "ready")
            self.clock.return_value += DAY
            self.provider.timeline.side_effect = None
            self.provider.timeline.return_value = TimelinePage((post(10),), None)
            self.assertEqual(collector.step(), 1)
            self.assertEqual(XQuota(store.db).status()[0]["charged"], {"retry": 1})
            self.clock.return_value += 900
            self.assertEqual(collector.step(), 0)
            self.assertEqual(collector.status(free)["status"], "quota_wait")
            XQuota(store.db).configure("paid", "other", "paid", 20, daily_utc=True, approve=True)
            self.assertEqual(collector.step(), 1)
            self.assertEqual(self.provider.timeline.call_args.args[:2], ("fixture-paid", "other"))
            self.assertEqual(XQuota(store.db).status()[1]["charged"], {"poll": 1})

    def test_free_smoke_counts_usage_without_storing_content_or_checkpoint(self):
        with open_store(self.path) as store:
            source = self.configure(store, credits=1)
            collector = XCollection(store.db, self.provider, self.keys)
            collector.authorize(source, 2)
            self.provider.timeline.return_value = TimelinePage((post(10),), "more")
            self.assertEqual(collector.test_free(source), {"posts_received": 1, "next_page_available": True})
            self.assertEqual(self.provider.timeline.call_args.args, ("fixture-free", "fixture", None, 5))
            self.assertEqual(store.db.execute("SELECT count(*) FROM x_timeline_posts").fetchone()[0], 0)
            self.assertIsNone(store.db.execute("SELECT checkpoint FROM x_collection_state").fetchone()[0])
            self.assertEqual(XQuota(store.db).status()[0]["charged"], {"poll": 1})
            self.assertEqual(collector.step(), 0)
