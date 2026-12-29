import asyncio
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scout.collection import backfill, run_pending_backfill
from scout.control import JoinedChannel
from scout.local import ScoutError
from scout.store import Post, open_store

AT = datetime(2026, 12, 11, tzinfo=UTC)
CHANNEL = 321


def post(number):
    return Post(CHANNEL, number, AT, f"Synthetic {number}", f"https://t.me/c/{CHANNEL}/{number}", (), None)


class ControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "scout.sqlite3"

    def select(self, store):
        store.control.set_state("connected")
        store.control.record_catalog([JoinedChannel(CHANNEL, "Synthetic", None, 8)])
        self.assertTrue(store.control.select_joined(CHANNEL))

    def test_source_changes_are_visible_to_separate_process_connections(self):
        with open_store(self.path) as bot, open_store(self.path) as collector:
            self.assertEqual(collector.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertFalse(bot.control.select_joined(999))
            self.select(bot)
            self.assertEqual(collector.sources()[0].checkpoint, 8)
            bot.control.change_source(CHANNEL, "disable")
            self.assertEqual(collector.sources(), [])
            self.assertFalse(collector.save_posts((post(9),), managed_channel=CHANNEL, notify=True))
            bot.control.change_source(CHANNEL, "enable")
            self.assertTrue(collector.save_posts((post(9),), managed_channel=CHANNEL, notify=True))
            bot.control.change_source(CHANNEL, "remove")
            self.assertEqual(bot.control.source_page(0, 10), [])
            self.assertEqual(len(bot.control.catalog_page(0, 10)), 1)
            self.assertEqual(bot.control.recent_posts(5), [])
            self.assertTrue(bot.control.select_joined(CHANNEL))
            self.assertEqual(collector.sources(counts=True)[0].post_count, 1)

    def test_stale_or_offline_catalog_cannot_enroll_a_source(self):
        with open_store(self.path) as store, patch("scout.control.time.time", return_value=1000):
            store.control.record_catalog([JoinedChannel(CHANNEL, "Synthetic", None, 8)])
            self.assertFalse(store.control.select_joined(CHANNEL))
            with patch("scout.control.time.time", return_value=1601):
                store.control.set_state("connected")
                self.assertFalse(store.control.select_joined(CHANNEL))

    def test_handle_selection_uses_joined_identity_and_replays_without_reenabling(self):
        with open_store(self.path) as store, patch("scout.control.time.time", return_value=1000):
            control = store.control
            control.record_catalog([JoinedChannel(CHANNEL, "Synthetic", "Fixture_One", 8)])
            with self.assertRaisesRegex(ScoutError, "fresh joined"):
                control.select_joined_handle("@Fixture_One")
            control.set_state("connected")
            with self.assertRaisesRegex(ScoutError, "Join this broadcast"):
                control.select_joined_handle("@other_channel")
            self.assertEqual(control.select_joined_handle("@FIXTURE_ONE"), CHANNEL)
            self.assertEqual(control.source_progress(CHANNEL)["checkpoint"], 8)
            control.change_source(CHANNEL, "disable")
            self.assertEqual(control.select_joined_handle("fixture_one"), CHANNEL)
            self.assertFalse(control.can_collect(CHANNEL))

    def test_outbox_requires_both_switches_and_never_requeues_ambiguous_sends(self):
        with open_store(self.path) as store, open_store(self.path) as bot:
            self.select(store)
            ctl = bot.control
            ctl.register_user(123)
            ctl.register_user(456)
            store.save_posts((post(9),), managed_channel=CHANNEL, notify=True)
            self.assertIsNone(ctl.next_notification(frozenset({123})))
            ctl.set_setting("notifications", True)
            store.save_posts((post(10),), managed_channel=CHANNEL, notify=True)
            self.assertIsNone(ctl.next_notification(frozenset({123})))
            ctl.change_source(CHANNEL, "notify_on")
            for _ in range(2):
                store.save_posts((post(11),), managed_channel=CHANNEL, notify=True)
            delivery = ctl.next_notification(frozenset({123}))
            self.assertEqual(delivery.user_id, 123)
            self.assertFalse(delivery.raw)
            ctl.recover_notifications()
            self.assertIsNone(ctl.next_notification(frozenset({123})))
            self.assertEqual(ctl.overview()["uncertain"], 1)
            self.assertIsNone(ctl.next_notification(frozenset({123})))
            ctl.set_setting("raw", True)
            store.save_posts((post(12),), managed_channel=CHANNEL, notify=True)
            ctl.set_setting("raw", False)
            self.assertFalse(ctl.next_notification(frozenset({123})).raw)
            ctl.set_setting("notifications", False)
            self.assertIsNone(ctl.next_notification(frozenset({456})))

    def test_rate_limited_retry_respects_opt_out_during_delivery(self):
        with open_store(self.path) as store:
            self.select(store)
            ctl = store.control
            allowed = frozenset({123})
            ctl.register_user(123)
            ctl.set_setting("notifications", True)
            ctl.change_source(CHANNEL, "notify_on")
            ctl.set_setting("raw", True)
            store.save_posts((post(9),), managed_channel=CHANNEL, notify=True)
            item = ctl.next_notification(allowed)
            self.assertTrue(item.raw)
            ctl.set_setting("raw", False)
            ctl.set_setting("raw", True)
            ctl.finish_notification(item.id, "pending")
            item = ctl.next_notification(allowed)
            self.assertFalse(item.raw)
            ctl.change_source(CHANNEL, "notify_off")
            ctl.change_source(CHANNEL, "notify_on")
            ctl.finish_notification(item.id, "pending")
            self.assertIsNone(ctl.next_notification(allowed))

    async def test_backfill_and_request_ids_recover_with_idempotent_completion(self):
        class History:
            async def head(self, channel_id, *, before_date=None):
                return 10

            async def history(self, channel_id, *, before_id):
                for number in range(before_id - 1, 0, -1):
                    yield SimpleNamespace(message_id=number, posted_at=AT, post=post(number))

        with patch("scout.collection.BATCH_SIZE", 2):
            with open_store(self.path) as store:
                self.select(store)
                job_id, created = store.control.queue_backfill(CHANNEL, 3, None, None, "bot:10")
                self.assertTrue(created)
                self.assertEqual(store.control.queue_backfill(CHANNEL, 5, None, None, "bot:11"), (job_id, False))
                await run_pending_backfill(History(), store)
                self.assertEqual(store.backfill(CHANNEL).remaining, 1)
                self.assertEqual(store.control.recent_jobs(1)[0].status, "running")
                store.control.set_setting("paused", True)
                self.assertIsNone(store.control.claim_backfill())

            with open_store(self.path) as restarted:
                restarted.control.set_setting("paused", False)
                await run_pending_backfill(History(), restarted)
                self.assertIsNone(restarted.backfill(CHANNEL))
                self.assertEqual(restarted.control.recent_jobs(1)[0].status, "done")
                self.assertEqual(restarted.control.queue_backfill(CHANNEL, 5, None, None, "bot:11"), (job_id, False))
                self.assertEqual(restarted.sources(counts=True)[0].post_count, 3)

    async def test_live_ingestion_continues_while_a_history_query_is_pending(self):
        waiting, resume = asyncio.Event(), asyncio.Event()

        class History:
            async def head(self, channel_id, *, before_date=None):
                return 8

            async def history(self, channel_id, *, before_id):
                waiting.set()
                await resume.wait()
                yield SimpleNamespace(message_id=8, posted_at=AT, post=post(8))

        with open_store(self.path) as store, open_store(self.path) as bot:
            self.select(store)
            bot.control.queue_backfill(CHANNEL, 1, None, None, "bot:1")
            bot.control.set_setting("notifications", True)
            bot.control.change_source(CHANNEL, "notify_on")
            bot.control.register_user(123)
            running = asyncio.create_task(run_pending_backfill(History(), store))
            try:
                await asyncio.wait_for(waiting.wait(), 2)
                store.save_posts((post(9),), managed_channel=CHANNEL, notify=True)
                self.assertEqual(bot.control.next_notification(frozenset({123})).text, "Synthetic 9")
                self.assertEqual(bot.control.overview()["posts"], 1)
            finally:
                resume.set()
                await running
            self.assertEqual(bot.control.overview()["posts"], 2)
            self.assertIsNone(bot.control.next_notification(frozenset({123})))

    async def test_removing_source_cancels_work_and_preserves_posts(self):
        with open_store(self.path) as store:
            self.select(store)
            store.save_posts((post(9),))
            job_id, _ = store.control.queue_backfill(CHANNEL, 10, None, None, "bot:10")
            store.control.claim_backfill()
            store.control.change_source(CHANNEL, "remove")
            store.control.select_joined(CHANNEL)
            self.assertFalse(store.control.job_can_run(job_id, CHANNEL))
            self.assertEqual(store.control.recent_jobs(1)[0].status, "canceled")
            self.assertEqual(store.sources(counts=True)[0].post_count, 1)

    async def test_source_removal_stops_a_manual_backfill_mid_scan(self):
        class History:
            async def head(self, channel_id, *, before_date=None):
                return 10

            async def history(self, channel_id, *, before_id):
                yield SimpleNamespace(message_id=10, posted_at=AT, post=post(10))
                bot.control.change_source(CHANNEL, "remove")
                yield SimpleNamespace(message_id=9, posted_at=AT, post=post(9))

        with open_store(self.path) as collector, open_store(self.path) as bot:
            self.select(collector)
            with self.assertRaisesRegex(ScoutError, "Backfill stopped"):
                await backfill(History(), collector, CHANNEL, 10, None, None)
            self.assertIsNone(collector.backfill(CHANNEL))
            self.assertEqual(collector.control.overview()["posts"], 0)

    def test_backfill_rejects_offset_dates_telegram_cannot_encode(self):
        with open_store(self.path) as store:
            self.select(store)
            with self.assertRaisesRegex(ScoutError, "supported history date range"):
                store.control.queue_backfill(CHANNEL, 20, None, "9999-12-31T23:59:59.5+00:00", "bot:1")
            self.assertEqual(store.control.recent_jobs(3), [])

    def test_previous_collector_schema_migrates_without_losing_cursors(self):
        self.path.touch(mode=0o600)
        with sqlite3.connect(self.path) as legacy:
            legacy.executescript("""
                CREATE TABLE telegram_sources (
                    channel_id INTEGER PRIMARY KEY, title TEXT NOT NULL, username TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1, checkpoint INTEGER NOT NULL
                );
                INSERT INTO telegram_sources VALUES (321, 'Synthetic', NULL, 1, 81);
                CREATE TABLE telegram_backfills (
                    channel_id INTEGER PRIMARY KEY REFERENCES telegram_sources(channel_id),
                    since_at TEXT, until_at TEXT, before_id INTEGER NOT NULL,
                    remaining INTEGER NOT NULL, initial_limit INTEGER NOT NULL
                );
                INSERT INTO telegram_backfills VALUES (321, NULL, NULL, 70, 3, 10);
            """)
        with open_store(self.path) as migrated:
            self.assertEqual(migrated.sources()[0].checkpoint, 81)
            self.assertFalse(migrated.control.source(CHANNEL).notifications)
            self.assertEqual(migrated.backfill(CHANNEL).remaining, 3)
            self.assertIsNone(migrated.backfill(CHANNEL).owner_job)
