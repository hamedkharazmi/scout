import asyncio
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from scout.cli import main
from scout.collection import backfill, monitor, reconcile
from scout.control import JoinedChannel
from scout.store import Channel, Post, open_store
from scout.telegram import AuthorizationRequired, ConnectionLost, HistoryItem, RateLimited

START = datetime(2026, 12, 1, tzinfo=UTC)
CHANNEL = Channel(10, "Synthetic test channel", None)


def synthetic_post(message_id, channel_id=CHANNEL.id):
    return Post(
        channel_id, message_id, START + timedelta(days=message_id), f"Synthetic post {message_id}",
        f"https://t.me/c/{channel_id}/{message_id}", ("https://example.test",),
        {"type": "MessageMediaDocument", "size": 123},
    )


class FakeTelegram:
    def __init__(self, ids=()):
        self.posts = [synthetic_post(message_id) for message_id in ids]
        self.interrupt_after = None
        self.closed = False
        self.on_idle = None

    async def connection(self, *, authenticate=False):
        pass

    async def close(self):
        self.closed = True

    def listen(self, callback):
        self.receive = callback

    async def channels(self, wanted=None):
        return [CHANNEL] if wanted is None or CHANNEL.id in wanted else []

    async def catalog(self):
        return [JoinedChannel(CHANNEL.id, CHANNEL.title, CHANNEL.username, max((p.message_id for p in self.posts), default=0))]

    async def head(self, channel_id, *, before_date=None):
        return max(
            (post.message_id for post in self.posts if before_date is None or post.posted_at < before_date),
            default=0,
        )

    async def history(self, channel_id, *, after_id=0, before_id=0, oldest_first=False):
        history = sorted(self.posts, key=lambda post: post.message_id, reverse=not oldest_first)
        for index, post in enumerate(
            post for post in history if after_id < post.message_id < before_id and post.channel_id == channel_id
        ):
            if index == self.interrupt_after:
                raise ConnectionLost()
            yield HistoryItem(post.message_id, post.posted_at, post)

    async def idle(self, seconds):
        self.on_idle(seconds)


def stored_ids(store):
    return [row[0] for row in store.db.execute("SELECT message_id FROM telegram_posts ORDER BY message_id")]


class CollectionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "scout.sqlite3"

    async def test_backfill_limit_inclusive_since_exclusive_until_and_deduplication(self):
        telegram = FakeTelegram(range(1, 7))
        with open_store(self.path) as store:
            store.select_source(CHANNEL, 6)
            since = START + timedelta(days=3)
            until = START + timedelta(days=6)
            for _ in range(2):
                self.assertEqual(await backfill(telegram, store, CHANNEL.id, 3, since, until), 3)
            self.assertEqual(stored_ids(store), [3, 4, 5])
            await backfill(telegram, store, CHANNEL.id, 1, None, None)
            self.assertEqual(stored_ids(store), [3, 4, 5, 6])
            self.assertEqual(store.sources()[0].checkpoint, 6)
            row = store.db.execute("SELECT * FROM telegram_posts WHERE message_id = 3").fetchone()
            self.assertEqual(row["posted_at"], since.isoformat())
            self.assertEqual(row["text"], "Synthetic post 3")
            self.assertEqual(row["permalink"], "https://t.me/c/10/3")
            self.assertEqual(json.loads(row["links_json"]), ["https://example.test"])
            self.assertEqual(json.loads(row["media_json"])["size"], 123)

    async def test_interrupted_backfill_resumes_original_window(self):
        telegram = FakeTelegram(range(1, 11))
        telegram.interrupt_after = 2
        with patch("scout.collection.BATCH_SIZE", 2):
            with open_store(self.path) as store:
                store.select_source(CHANNEL, 10)
                with self.assertRaises(ConnectionLost):
                    await backfill(telegram, store, CHANNEL.id, 4, None, None)
                self.assertEqual(stored_ids(store), [9, 10])
                self.assertEqual(store.backfill(CHANNEL.id).before_id, 9)

            telegram.posts.append(synthetic_post(11))
            telegram.interrupt_after = None
            with open_store(self.path) as store:
                await backfill(telegram, store, CHANNEL.id, 4, None, None)
                self.assertEqual(stored_ids(store), [7, 8, 9, 10])
                self.assertIsNone(store.backfill(CHANNEL.id))
                await reconcile(telegram, store, store.sources()[0])
                self.assertEqual(stored_ids(store), [7, 8, 9, 10, 11])

    async def test_live_post_cannot_advance_checkpoint_past_missed_posts(self):
        with open_store(self.path) as store:
            store.select_source(CHANNEL, 20)
            store.save_posts((synthetic_post(25),))
            self.assertEqual(store.sources()[0].checkpoint, 20)

        telegram = FakeTelegram(range(21, 26))
        telegram.interrupt_after = 2
        with patch("scout.collection.BATCH_SIZE", 2):
            with open_store(self.path) as store:
                with self.assertRaises(ConnectionLost):
                    await reconcile(telegram, store, store.sources()[0])
                self.assertEqual(stored_ids(store), [21, 22, 25])
                self.assertEqual(store.sources()[0].checkpoint, 22)

            telegram.interrupt_after = None
            with open_store(self.path) as store:
                for _ in range(2):
                    await reconcile(telegram, store, store.sources()[0])
                self.assertEqual(stored_ids(store), [21, 22, 23, 24, 25])
                self.assertEqual(store.sources()[0].checkpoint, 25)

    async def test_same_message_id_in_distinct_channels_and_reselect_preserves_progress(self):
        other = Channel(11, "Other test channel", None)
        with open_store(self.path) as store:
            store.select_source(CHANNEL, 3)
            store.select_source(other, 3)
            store.save_posts((synthetic_post(4), synthetic_post(4, other.id)))
            store.save_posts((), progress=(CHANNEL.id, 4))
            self.assertTrue(store.disable_source(CHANNEL.id))
            store.select_source(CHANNEL, 8)
            self.assertEqual(stored_ids(store), [4, 4])
            self.assertEqual(store.sources()[0].checkpoint, 4)

    async def test_monitor_live_delivery_reconnection_and_graceful_cancel(self):
        first = FakeTelegram([1])
        second = FakeTelegram([1, 2, 3, 4])

        def disconnect(_seconds):
            first.receive(synthetic_post(4))
            self.assertEqual(store.sources()[0].checkpoint, 1)
            raise ConnectionLost()

        def stop(_seconds):
            raise asyncio.CancelledError()

        first.on_idle, second.on_idle = disconnect, stop
        sessions = iter((first, second))
        with open_store(self.path) as store:
            store.select_source(CHANNEL, 0)
            with self.assertRaises(asyncio.CancelledError):
                await monitor(lambda: next(sessions), store, interval=300)
            self.assertEqual(stored_ids(store), [1, 2, 3, 4])
            self.assertEqual(store.sources()[0].checkpoint, 4)
            self.assertTrue(first.closed and second.closed)

    async def test_monitor_persists_flood_wait_and_stops_on_revocation(self):
        class FloodedTelegram(FakeTelegram):
            async def head(self, *args, **kwargs):
                if clock[0] == 1000:
                    raise RateLimited(90)
                raise AuthorizationRequired()

        clock = [1000.0]
        telegram = FloodedTelegram()

        def wait(seconds):
            self.assertEqual(seconds, 90)
            with open_store(self.path) as reopened:
                self.assertEqual(reopened.rate_delay(), 90)
            clock[0] += seconds

        telegram.on_idle = wait
        with patch("scout.store.time.time", side_effect=lambda: clock[0]):
            with open_store(self.path) as store:
                store.select_source(CHANNEL, 0)
                with self.assertRaises(AuthorizationRequired):
                    await monitor(lambda: telegram, store, interval=300)
                self.assertEqual(store.sources()[0].checkpoint, 0)
                self.assertTrue(telegram.closed)


class CommandTests(unittest.TestCase):
    def test_auth_list_select_backfill_and_remove_against_synthetic_channel(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            environment = {
                "SCOUT_DATA_DIR": str(path / "data"),
                "SCOUT_TELEGRAM_SESSION_PATH": str(path / "secrets" / "scout.session"),
                "SCOUT_TELEGRAM_API_ID": "1",
                "SCOUT_TELEGRAM_API_HASH": "a" * 32,
            }
            telegram = FakeTelegram(range(1, 4))
            output = StringIO()
            previous_umask = os.umask(0o077)
            try:
                with (
                    patch.dict(os.environ, environment),
                    patch.object(sys.stdin, "isatty", return_value=True),
                    patch("scout.cli.TelegramCollector", return_value=telegram),
                    redirect_stdout(output),
                ):
                    for command in (
                        ("auth",), ("channels",), ("sources", "add", "10"), ("backfill", "10", "--limit", "2"),
                        ("sources", "list"), ("sources", "remove", "10"),
                    ):
                        self.assertEqual(main(command), 0, command)
            finally:
                os.umask(previous_umask)
            self.assertIn('10 "Synthetic test channel" checkpoint=3 posts=2', output.getvalue())
            self.assertNotIn(environment["SCOUT_TELEGRAM_API_HASH"], output.getvalue())
            with open_store(path / "data" / "scout.sqlite3") as store:
                self.assertEqual(store.sources(), [])
                self.assertEqual(stored_ids(store), [2, 3])
