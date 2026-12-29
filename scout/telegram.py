"""Read-only Telegram adapter and interactive sign-in."""

import asyncio
import getpass
import logging
import sys
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from telethon import TelegramClient, errors, events, types

from .control import JoinedChannel, history_offset
from .local import ScoutError, TelegramConfig
from .store import Channel, Post

RPC_TIMEOUT_SECONDS = 45


class AuthorizationRequired(ScoutError):
    exit_code = 3

    def __init__(self):
        super().__init__("Telegram authorization is missing or expired. Run 'scout auth' to authorize.")


class ConnectionLost(ScoutError):
    exit_code = 4

    def __init__(self):
        super().__init__("The Telegram connection is unavailable.")


class RateLimited(ScoutError):
    exit_code = 4

    def __init__(self, seconds: int):
        self.seconds = max(1, seconds)
        super().__init__(f"Telegram rate limited requests. Waiting at least {self.seconds} seconds before retry.")


class SourceUnavailable(ScoutError):
    def __init__(self):
        super().__init__("The source is unavailable. Choose a joined broadcast channel that allows saving content.")


@dataclass(frozen=True)
class HistoryItem:
    message_id: int
    posted_at: datetime
    post: Post | None


@contextmanager
def telegram_errors():
    try:
        yield
    except (errors.ApiIdInvalidError, errors.ApiIdPublishedFloodError):
        raise ScoutError("Telegram rejected the application credentials.") from None
    except (errors.UnauthorizedError, errors.AuthKeyError, errors.AuthKeyNotFound):
        raise AuthorizationRequired() from None
    except errors.InvalidBufferError as error:
        if error.code == 429:
            raise RateLimited(60) from None
        if error.code == 404:
            raise AuthorizationRequired() from None
        raise ConnectionLost() from None
    except (OSError, asyncio.IncompleteReadError, errors.ServerError, errors.TimedOutError):
        raise ConnectionLost() from None
    except errors.FloodError as error:
        raise RateLimited(getattr(error, "seconds", 60)) from None
    except (errors.ChannelPrivateError, errors.ChannelInvalidError):
        raise SourceUnavailable() from None
    except errors.RPCError:
        raise ScoutError("Telegram rejected the request. Check the account and source configuration.") from None


def hidden_input(prompt: str) -> str:
    if not sys.stdin.isatty():
        raise ScoutError("Run 'scout auth' in an interactive terminal.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except (getpass.GetPassWarning, EOFError):
            raise ScoutError("A terminal with hidden input is required for Telegram login.") from None


def broadcast_channel(entity):
    return isinstance(entity, types.Channel) and entity.broadcast and not entity.left


def describe(entity) -> Channel:
    return Channel(entity.id, entity.title, entity.username)


def normalize(entity, message) -> Post | None:
    if not isinstance(message, types.Message):
        return None
    media = message.media
    if entity.noforwards or message.noforwards or message.ttl_period or getattr(media, "ttl_seconds", None):
        return None

    urls = [
        item.url if isinstance(item, types.MessageEntityTextUrl) else label
        for item, label in message.get_entities_text()
        if isinstance(item, (types.MessageEntityTextUrl, types.MessageEntityUrl))
    ]
    details = None
    if media is not None or message.grouped_id:
        details = {}
        if media is not None:
            details["type"] = type(media).__name__
        if message.grouped_id:
            details["grouped_id"] = message.grouped_id
        file = message.file
        if file is not None:
            for key in ("name", "mime_type", "size", "width", "height", "duration"):
                value = getattr(file, key)
                if value is not None:
                    details[key] = value
        preview = message.web_preview
        if preview is not None and preview.url:
            urls.append(preview.url)

    # The numeric form continues to link to the same channel if its username changes.
    return Post(
        entity.id,
        message.id,
        message.date,
        message.message or "",
        f"https://t.me/c/{entity.id}/{message.id}",
        tuple(dict.fromkeys(urls)),
        details,
        forwarded=message.fwd_from is not None,
    )


class TelegramCollector:
    def __init__(self, config: TelegramConfig, *, receive_updates=False, allowed=None):
        logger = logging.getLogger("scout.telegram.client")
        logger.setLevel(logging.CRITICAL + 1)
        logger.propagate = False
        self.client = TelegramClient(
            str(config.session_path),
            config.api_id,
            config.api_hash,
            receive_updates=receive_updates,
            auto_reconnect=False,
            connection_retries=0,
            request_retries=1,
            retry_delay=1,
            flood_sleep_threshold=0,
            sequential_updates=True,
            raise_last_call_error=True,
            device_model="Scout Telegram collector",
            base_logger=logger,
        )
        self.client.session.save_entities = False
        self.allowed = allowed
        self.entities: dict[int, types.Channel] = {}
        self.heads: dict[int, int] = {}
        self.callback_error = None

    async def connection(self, *, authenticate=False):
        """Connect and validate the user session before any collection."""
        with telegram_errors():
            await asyncio.wait_for(self.client.connect(), RPC_TIMEOUT_SECONDS)
            if authenticate:
                await self._sign_in()
            user = await asyncio.wait_for(self.client.get_me(), RPC_TIMEOUT_SECONDS)
            if user is None or user.bot:
                raise AuthorizationRequired()

    async def close(self):
        await self.client.disconnect()

    async def _sign_in(self):
        if await asyncio.wait_for(self.client.get_me(), RPC_TIMEOUT_SECONDS) is not None:
            return
        phone = hidden_input("Telegram phone number (with country code): ").strip()
        try:
            code_info = await asyncio.wait_for(self.client.send_code_request(phone), RPC_TIMEOUT_SECONDS)
            try:
                for _ in range(3):
                    code = hidden_input("Telegram login code: ").strip()
                    try:
                        await asyncio.wait_for(
                            self.client.sign_in(phone, code, phone_code_hash=code_info.phone_code_hash),
                            RPC_TIMEOUT_SECONDS,
                        )
                        return
                    except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError):
                        print("Telegram rejected the code.", file=sys.stderr)
            except errors.SessionPasswordNeededError:
                for _ in range(3):
                    password = hidden_input("Telegram two-step verification password: ")
                    try:
                        await asyncio.wait_for(self.client.sign_in(password=password), RPC_TIMEOUT_SECONDS)
                        return
                    except errors.PasswordHashInvalidError:
                        print("Telegram rejected the two-step verification password.", file=sys.stderr)
        except (errors.PhoneCodeExpiredError, errors.PhoneNumberInvalidError, errors.PhoneNumberUnoccupiedError):
            raise ScoutError("Telegram could not finish sign-in. Check the account and request a new code.") from None
        raise ScoutError("Telegram sign-in failed. Run 'scout auth' to try again.")

    async def channels(self, wanted: set[int] | None = None) -> list[Channel]:
        found = {}
        heads = {}
        with telegram_errors():
            async for dialog in timed_iteration(self.client.iter_dialogs(ignore_migrated=True)):
                entity = dialog.entity
                if broadcast_channel(entity) and (wanted is None or entity.id in wanted):
                    found[entity.id] = entity
                    heads[entity.id] = getattr(getattr(dialog, "message", None), "id", 0)
                    if found.keys() == wanted:
                        break
        self.entities = found
        self.heads = heads
        return [describe(entity) for entity in found.values()]

    async def catalog(self) -> list[JoinedChannel]:
        return [
            JoinedChannel(channel.id, channel.title, channel.username, self.heads[channel.id])
            for channel in await self.channels()
            if not self.entities[channel.id].noforwards
        ]

    def entity(self, channel_id: int) -> types.Channel:
        entity = self.entities.get(channel_id)
        if entity is None or entity.noforwards:
            raise SourceUnavailable()
        return entity

    async def head(self, channel_id: int, *, before_date: datetime | None = None) -> int:
        entity = self.entity(channel_id)
        offset = history_offset(before_date)
        with telegram_errors():
            messages = aiter(self.client.iter_messages(entity, limit=1, offset_date=offset))
            message = await asyncio.wait_for(anext(messages, None), RPC_TIMEOUT_SECONDS)
            return message.id if message is not None else 0

    async def history(self, channel_id: int, *, after_id=0, before_id=0, oldest_first=False):
        entity = self.entity(channel_id)
        with telegram_errors():
            messages = self.client.iter_messages(
                entity, min_id=after_id, max_id=before_id, reverse=oldest_first, wait_time=1
            )
            async for message in timed_iteration(messages):
                yield HistoryItem(message.id, message.date, normalize(entity, message))
                if self.callback_error is not None and self.callback_error.done():
                    raise self.callback_error.result()

    def listen(self, receive_post):
        self.callback_error = asyncio.get_running_loop().create_future()

        async def handle(event):
            peer = event.message.peer_id
            if not isinstance(peer, types.PeerChannel):
                return
            entity = self.entities.get(peer.channel_id)
            if entity is None or (event.chat is not None and getattr(event.chat, "noforwards", False)):
                return
            try:
                if self.allowed is not None and not self.allowed(peer.channel_id):
                    return
                post = normalize(entity, event.message)
                if post is not None:
                    receive_post(post)
            except Exception as error:
                if not self.callback_error.done():
                    self.callback_error.set_result(error)

        self.client.add_event_handler(handle, events.NewMessage())

    async def idle(self, seconds: float):
        disconnected = self.client.disconnected
        try:
            with telegram_errors():
                done, _ = await asyncio.wait(
                    (disconnected, self.callback_error), timeout=seconds, return_when=asyncio.FIRST_COMPLETED
                )
                if self.callback_error in done:
                    raise self.callback_error.result()
                if disconnected in done:
                    await disconnected
                    raise ConnectionLost()
        finally:
            if not disconnected.done():
                disconnected.cancel()


async def timed_iteration(values):
    iterator = aiter(values)
    while True:
        try:
            item = await asyncio.wait_for(anext(iterator), RPC_TIMEOUT_SECONDS)
        except StopAsyncIteration:
            return
        yield item
