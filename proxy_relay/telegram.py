"""Read approved Telegram channels and publish a combined link post."""

import asyncio
import os
from datetime import UTC, datetime
from html import escape
from pathlib import Path

from telethon import errors, events, types

from scout.local import ScoutError, TelegramConfig, private_file
from scout.telegram import (
    RPC_TIMEOUT_SECONDS,
    AuthorizationRequired,
    ConnectionLost,
    RateLimited,
    TelegramCollector,
    normalize,
    telegram_errors,
    timed_iteration,
)

from .links import strip_source_references
from .relay import Attachment, CHANNEL_USERNAME, Message, footer_start, normalize_publisher_lines


INLINE_URL = getattr(types, "InlineButtonTypeUrl", ())
LEGACY_URL_BUTTON = getattr(types, "KeyboardButtonUrl", ())
MESSAGE_ENTITY_LIMIT = 100
MESSAGE_LENGTH = 4096
CAPTION_LENGTH = 1024


class SendDeferred(RateLimited):
    """Telegram explicitly rejected this send with a flood wait."""


def public_usernames(entity):
    aliases = [item.username for item in (entity.usernames or ()) if item.active]
    return tuple(dict.fromkeys(name for name in (entity.username, *aliases)
                               if name and CHANNEL_USERNAME.fullmatch(name)))


def relay_credentials(state_dir):
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if credential_dir:
        for filename, variable in (("telegram-api-id", "SCOUT_TELEGRAM_API_ID"),
                                   ("telegram-api-hash", "SCOUT_TELEGRAM_API_HASH")):
            try:
                os.environ[variable] = (Path(credential_dir) / filename).read_text(encoding="ascii").strip()
            except (OSError, UnicodeError):
                raise ScoutError("The relay could not load its Telegram application credentials.") from None
    os.environ["SCOUT_TELEGRAM_SESSION_PATH"] = str(state_dir / "telegram.session")
    settings = TelegramConfig.from_environment()
    for suffix in ("", "-journal", "-wal", "-shm"):
        private_file(settings.session_path.with_name(settings.session_path.name + suffix))
    return settings


def reusable_attachment(media):
    if getattr(media, "spoiler", False):
        return None
    if isinstance(media, types.MessageMediaPhoto):
        photo = media.photo
        if isinstance(photo, types.Photo) and photo.file_reference and not getattr(media, "live_photo", False):
            return Attachment("photo", photo)
    if isinstance(media, types.MessageMediaDocument):
        document = media.document
        if (isinstance(document, types.Document) and document.file_reference
                and document.mime_type.startswith("video/")
                and not any(isinstance(item, types.DocumentAttributeAnimated) for item in document.attributes)
                and any(isinstance(item, types.DocumentAttributeVideo) and not item.round_message
                        for item in document.attributes)):
            return Attachment("video", document)
    return None


def copied_links(entity, message):
    post = normalize(entity, message)
    if post is None:
        return None
    urls = list(post.links)
    footer_offset = len(post.text[:footer_start(post.text)].encode("utf-16-le")) // 2
    footer_urls = []
    for item, label in message.get_entities_text():
        if item.offset >= footer_offset:
            if isinstance(item, types.MessageEntityTextUrl):
                footer_urls.append(item.url)
            elif isinstance(item, types.MessageEntityUrl):
                footer_urls.append(label)
    if isinstance(message.reply_markup, types.ReplyInlineMarkup):
        for row in message.reply_markup.rows:
            for button in row.buttons:
                if isinstance(button, LEGACY_URL_BUTTON):
                    footer_urls.append(button.url)
                elif isinstance(getattr(button, "type", None), INLINE_URL):
                    footer_urls.append(button.type.url)
    reaction_counts = getattr(message.reactions, "results", ())
    reactions = tuple((getattr(result.reaction, "emoticon", ""), result.count) for result in reaction_counts)
    urls.extend(footer_urls)
    aliases = public_usernames(entity)
    attachment = reusable_attachment(message.media)
    unsupported = (message.media is not None and attachment is None
                   and not isinstance(message.media, (types.MessageMediaEmpty, types.MessageMediaWebPage)))
    return Message(entity.id, post.message_id, post.posted_at, post.text, tuple(urls), next(iter(aliases), None),
                   tuple(footer_urls), reactions, aliases, attachment, message.grouped_id, unsupported)


def format_posts(proxy_urls, body, *, destination_username=None, with_media=False):
    separator = " · "
    footer = ""
    footer_size = 0
    if destination_username and CHANNEL_USERNAME.fullmatch(destination_username):
        footer = f'\n\n<a href="https://t.me/{destination_username}">@{destination_username}</a>'
        footer_size = 3 + len(destination_username)

    limit = CAPTION_LENGTH if with_media else MESSAGE_LENGTH
    remaining = limit - footer_size - len("Proxy 1") - 2
    body = normalize_publisher_lines(body)
    encoded = body.encode("utf-16-le")
    if len(encoded) // 2 > remaining:
        body = encoded[:(remaining - 1) * 2].decode("utf-16-le", errors="ignore").rstrip() + "…"
    prefix = escape(body) + "\n\n" if body else ""
    size = footer_size + (len(body.encode("utf-16-le")) // 2 + 2 if body else 0)
    link_limit = MESSAGE_ENTITY_LIMIT - bool(footer)

    posts, links = [], []
    for index, url in enumerate(proxy_urls, 1):
        label = f"Proxy {index}"
        if links and (len(links) == link_limit or size + len(separator) + len(label) > limit):
            posts.append(prefix + separator.join(links) + footer)
            prefix, links, size, limit = "", [], footer_size, MESSAGE_LENGTH
        size += len(label) + (len(separator) if links else 0)
        links.append(f'<a href="{escape(url)}">{label}</a>')
    if links:
        posts.append(prefix + separator.join(links) + footer)
    return posts


class RelayTelegram(TelegramCollector):
    async def connection(self, *, authenticate=False):
        try:
            await super().connection(authenticate=authenticate)
        except AuthorizationRequired:
            raise ScoutError("Authorize the relay session with 'python -m proxy_relay auth'.") from None

    async def prepare(self, config):
        sources = {*config.proxy_sources, *config.x_sources}
        await self.channels(sources | {config.destination})
        if any(channel not in self.entities or self.entities[channel].noforwards for channel in sources):
            raise ScoutError("An approved source is missing from joined channels or protects its content.")
        destination = self.entities.get(config.destination)
        if destination is None or not (destination.creator or
                                       (destination.admin_rights and destination.admin_rights.post_messages)):
            raise ScoutError("The relay account needs posting rights in the configured destination channel.")

    def watch(self, config, wake):
        sources = {*config.proxy_sources, *config.x_sources}

        async def on_post(event):
            peer = event.message.peer_id
            if isinstance(peer, types.PeerChannel) and peer.channel_id in sources:
                wake.set()

        self.client.add_event_handler(on_post, events.NewMessage())

    async def wait(self, wake, seconds):
        event = asyncio.create_task(wake.wait())
        disconnected = asyncio.shield(self.client.disconnected)
        try:
            done, _ = await asyncio.wait((event, disconnected), timeout=seconds,
                                         return_when=asyncio.FIRST_COMPLETED)
            if disconnected in done:
                with telegram_errors():
                    await disconnected
                raise ConnectionLost()
        finally:
            event.cancel()
            disconnected.cancel()

    async def recent(self, sources, *, limit, since):
        cutoff = datetime.fromtimestamp(since, UTC)
        selected = []
        for source in sources:
            entity = self.entity(source)
            with telegram_errors():
                async for message in timed_iteration(self.client.iter_messages(entity, limit=limit)):
                    if getattr(message, "date", None) is None:
                        continue
                    if message.date < cutoff:
                        break
                    eligible = copied_links(entity, message)
                    if eligible is not None:
                        selected.append(eligible)
        return selected

    async def publish(self, destination, proxies, editorial):
        entity = self.entities[destination]
        sources = {channel_id: channel for channel_id, channel in self.entities.items() if channel_id != destination}
        names = {name for channel in sources.values() for name in public_usernames(channel)}
        body = strip_source_references(editorial.body, usernames=names, channel_ids=sources)
        username = next(iter(public_usernames(entity)), None)
        files = [item.file for item in editorial.attachments]
        posts = format_posts((item.url for item in proxies), body, destination_username=username,
                             with_media=bool(files))
        with telegram_errors():
            for index, post in enumerate(posts):
                try:
                    if index == 0 and files:
                        media = files[0] if len(files) == 1 else files
                        await asyncio.wait_for(self.client.send_file(entity, media, caption=post, parse_mode="html"),
                                               RPC_TIMEOUT_SECONDS)
                    else:
                        await asyncio.wait_for(self.client.send_message(entity, post, parse_mode="html", link_preview=False),
                                               RPC_TIMEOUT_SECONDS)
                except errors.FloodError as error:
                    error_type = RateLimited if index else SendDeferred
                    raise error_type(getattr(error, "seconds", 60)) from None
