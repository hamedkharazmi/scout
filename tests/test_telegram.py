import asyncio
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon import errors, types
from telethon.crypto import AuthKey
from telethon.sessions import SQLiteSession

from scout.cli import utc_date
from scout.local import ScoutError, TelegramConfig, exclusive_use, prepare_database
from scout.telegram import AuthorizationRequired, ConnectionLost, TelegramCollector, hidden_input, normalize, telegram_errors

NOW = datetime(2026, 12, 10, tzinfo=UTC)
CHANNEL = types.Channel(10, "Synthetic channel", types.ChatPhotoEmpty(), NOW, broadcast=True)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    def collector(self):
        mock = patch("scout.telegram.TelegramClient").start()
        self.addCleanup(mock.stop)
        config = TelegramConfig(1, "0" * 32, Path("unused.session"))
        return TelegramCollector(config)

    async def test_authentication_requests_hidden_code_and_two_step_password(self):
        collector = self.collector()
        collector.client.connect = AsyncMock()
        collector.client.get_me = AsyncMock(side_effect=(None, SimpleNamespace(bot=False)))
        collector.client.send_code_request = AsyncMock(return_value=SimpleNamespace(phone_code_hash="test only"))
        collector.client.sign_in = AsyncMock(side_effect=(errors.SessionPasswordNeededError(None), None))
        with patch("scout.telegram.hidden_input", side_effect=("+10000000000", "00000", "synthetic")) as prompt:
            await collector.connection(authenticate=True)
        self.assertEqual(prompt.call_count, 3)
        self.assertEqual(collector.client.sign_in.await_args.kwargs, {"password": "synthetic"})

    async def test_missing_or_revoked_session_does_not_start_interactive_login(self):
        collector = self.collector()
        collector.client.connect = AsyncMock()
        for result in (
            {"return_value": None},
            {"side_effect": errors.SessionRevokedError(None)},
            {"side_effect": errors.AuthKeyNotFound()},
        ):
            collector.client.get_me = AsyncMock(**result)
            with self.assertRaises(AuthorizationRequired):
                await collector.connection()
        collector.client.send_code_request.assert_not_called()

    async def test_listing_includes_joined_broadcasts_only(self):
        collector = self.collector()

        async def dialogs(**_kwargs):
            yield SimpleNamespace(entity=CHANNEL)
            yield SimpleNamespace(entity=types.Channel(11, "Left", types.ChatPhotoEmpty(), NOW, broadcast=True, left=True))
            yield SimpleNamespace(entity=types.Channel(12, "Group", types.ChatPhotoEmpty(), NOW, megagroup=True))

        collector.client.iter_dialogs = dialogs
        self.assertEqual([channel.id for channel in await collector.channels()], [10])

    async def test_live_handler_only_accepts_selected_broadcast_posts(self):
        collector = self.collector()
        collector.entities[10] = CHANNEL
        captured = []
        collector.listen(captured.append)
        handler = collector.client.add_event_handler.call_args.args[0]
        for channel_id in (11, 10):
            message = types.Message(2, types.PeerChannel(channel_id), date=NOW, message="synthetic")
            await handler(SimpleNamespace(message=message, chat=None))
        self.assertEqual([(post.channel_id, post.message_id) for post in captured], [(10, 2)])

    async def test_idle_timeout_preserves_transport_wait_and_disconnect_wakes_monitor(self):
        collector = self.collector()
        collector.listen(lambda _post: None)
        disconnect = asyncio.get_running_loop().create_future()
        collector.client.disconnected = asyncio.shield(disconnect)
        await collector.idle(0)
        self.assertFalse(disconnect.cancelled())
        disconnect.set_exception(errors.SessionRevokedError(None))
        collector.client.disconnected = asyncio.shield(disconnect)
        with self.assertRaises(AuthorizationRequired):
            await collector.idle(1)

    async def test_peer_eof_requests_reconnection(self):
        collector = self.collector()
        collector.listen(lambda _post: None)
        disconnect = asyncio.get_running_loop().create_future()
        collector.client.disconnected = asyncio.shield(disconnect)
        disconnect.set_exception(asyncio.IncompleteReadError(b"", 8))
        with self.assertRaises(ConnectionLost):
            await collector.idle(1)

    def test_message_normalization_preserves_document_and_utf16_link_entities(self):
        document = types.Document(
            123, 999, b"private reference", NOW, "text/plain", 24, 1,
            [types.DocumentAttributeFilename("test.txt")],
        )
        message = types.Message(
            3, types.PeerChannel(10), date=NOW, message="🧪 https://example.test note",
            media=types.MessageMediaDocument(document=document),
            entities=[types.MessageEntityUrl(3, 20), types.MessageEntityTextUrl(24, 4, "https://example.org")],
            grouped_id=456,
        )
        post = normalize(CHANNEL, message)
        self.assertEqual(post.links, ("https://example.test", "https://example.org"))
        self.assertEqual(post.permalink, "https://t.me/c/10/3")
        self.assertEqual(
            post.media,
            {"type": "MessageMediaDocument", "grouped_id": 456, "name": "test.txt", "mime_type": "text/plain", "size": 24},
        )

    def test_telegram_protected_and_ephemeral_messages_are_skipped(self):
        peer = types.PeerChannel(10)
        for flags in ({"noforwards": True}, {"ttl_period": 10}, {"media": types.MessageMediaPhoto(ttl_seconds=2)}):
            self.assertIsNone(normalize(CHANNEL, types.Message(2, peer, date=NOW, **flags)))

    def test_noninteractive_auth_refuses_to_echo_secrets(self):
        with patch("scout.telegram.sys.stdin.isatty", return_value=False):
            with self.assertRaises(ScoutError):
                hidden_input("Synthetic code: ")

    def test_rpc_failure_reports_sanitized_error(self):
        from scout.telegram import RateLimited

        with self.assertRaisesRegex(RateLimited, "75 seconds"):
            with telegram_errors():
                raise errors.FloodWaitError(None, capture=75)
        with self.assertRaisesRegex(RateLimited, "60 seconds"):
            with telegram_errors():
                raise errors.InvalidBufferError(struct.pack("<i", -429))


class LocalTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_state_is_private_and_locked(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory) / "secrets" / "scout.session"
            lock = session.with_suffix(".session.lock")
            with exclusive_use(lock):
                prepare_database(session)
                self.assertEqual(stat.S_IMODE(session.parent.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(session.stat().st_mode), 0o600)
                with self.assertRaises(ScoutError):
                    with exclusive_use(lock):
                        self.fail("The same session must be exclusive")
            session.chmod(0o644)
            with self.assertRaises(ScoutError):
                prepare_database(session)

    def test_cli_missing_session_fails_without_network_or_secret_output(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            env = {
                **os.environ,
                "SCOUT_DATA_DIR": str(path / "data"),
                "SCOUT_TELEGRAM_SESSION_PATH": str(path / "secrets" / "scout.session"),
                "SCOUT_TELEGRAM_API_ID": "1",
                "SCOUT_TELEGRAM_API_HASH": "a" * 32,
            }
            run = subprocess.run([sys.executable, "-m", "scout", "channels"], env=env, text=True, capture_output=True)
            self.assertEqual(run.returncode, 3)
            self.assertIn("Run 'scout auth'", run.stderr)
            self.assertNotIn(env["SCOUT_TELEGRAM_API_HASH"], run.stderr + run.stdout)
            self.assertFalse(Path(env["SCOUT_TELEGRAM_SESSION_PATH"]).exists())

    def test_cli_normalizes_date_offsets(self):
        self.assertEqual(utc_date("2026-12-10"), NOW)
        self.assertEqual(utc_date("2026-12-09T20:00:00-04:00"), NOW)

    def test_telethon_session_reopens_with_the_persisted_key(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "scout.session"
            prepare_database(path)
            synthetic_key = bytes(range(256))
            session = SQLiteSession(str(path))
            try:
                session.auth_key = AuthKey(synthetic_key)
                session.save()
            finally:
                session.close()
            reopened = SQLiteSession(str(path))
            try:
                self.assertEqual(reopened.auth_key.key, synthetic_key)
            finally:
                reopened.close()
