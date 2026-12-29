"""Select and reserve a combined channel post."""

import hashlib
import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from scout.local import ScoutError, prepare_database

from .links import POSSIBLE_LINK, TELEGRAM_HOSTS, TELEGRAM_MENTION, is_x_post_link, proxy_link, split_link, text_links


RETENTION_SECONDS = 30 * 86400
CHANNEL_USERNAME = re.compile(r"[a-zA-Z0-9_]{1,32}")
PROMOTION = re.compile(
    r"(?<!\w)(?:sponsored|paid promotion|affiliate link|promo code|تبلیغات|اسپانسر|خرید اشتراک|ثبت سفارش)(?!\w)"
)
POSITIVE_REACTIONS = frozenset({"👍", "❤", "🔥", "👏", "🤩", "💯", "🏆", "🥰", "❤\u200d🔥"})
NEGATIVE_REACTIONS = frozenset({"👎", "🤮", "💩", "🤬", "🤡"})
PUBLISHER_DECORATION = re.compile(
    r"》[^《》\n]{1,80}《|〉[^〈〉\n]{1,80}〈|»[^«»\n]{1,80}«"
)
RTL_PUBLISHER_BRACKETS = {("<", ">"), (">", "<"), ("《", "》"), ("〈", "〉")}


def search_text(text):
    return unicodedata.normalize("NFKC", text).casefold().translate(str.maketrans("يك\u200c", "یک "))


def is_channel_id(value):
    return type(value) is int and 0 < value < 2**63


@dataclass(frozen=True)
class Config:
    proxy_sources: tuple[int, ...]
    x_sources: tuple[int, ...]
    destination: int
    keywords: tuple[str, ...] = ()
    proxy_max_age_hours: int = 12
    x_max_age_hours: int = 48
    messages_per_source: int = 30
    include_photos: bool = False
    include_videos: bool = False
    publish_enabled: bool = False

    @classmethod
    def read(cls, path):
        try:
            with path.open("rb") as file:
                raw = file.read(8193)
            if len(raw) > 8192:
                raise ValueError
            values = json.loads(raw)
            if not isinstance(values, dict):
                raise ValueError
            values.pop("max_proxies", None)  # Older configurations had a per-post link cap.
            config = cls(**values)
        except (OSError, ValueError, TypeError):
            raise ScoutError("Load a valid relay JSON configuration before running the relay.") from None

        for name in ("proxy_sources", "x_sources"):
            sources = getattr(config, name)
            if (not isinstance(sources, list) or not 1 <= len(sources) <= 10
                    or not all(map(is_channel_id, sources)) or len(set(sources)) != len(sources)):
                raise ScoutError(f"Configure 1–10 distinct positive channel IDs in {name}.")
            values[name] = tuple(sources)
        if not is_channel_id(config.destination) or config.destination in (*config.proxy_sources, *config.x_sources):
            raise ScoutError("Configure a positive destination channel ID outside the source lists.")
        if "keywords" in values:
            keywords = values["keywords"]
            if (not isinstance(keywords, list) or len(keywords) > 20
                    or not all(isinstance(word, str) and 0 < len(word.strip()) <= 80 for word in keywords)):
                raise ScoutError("Configure up to 20 nonempty keyword phrases.")
            values["keywords"] = tuple(dict.fromkeys(search_text(word).strip() for word in keywords))
            if "" in values["keywords"]:
                raise ScoutError("Keyword phrases must contain visible text.")
        for name, low, high in (
            ("proxy_max_age_hours", 1, 168),
            ("x_max_age_hours", 1, 168),
            ("messages_per_source", 1, 50),
        ):
            value = getattr(config, name)
            if type(value) is not int or not low <= value <= high:
                raise ScoutError(f"Set {name} between {low} and {high}.")
        for name in ("include_photos", "include_videos", "publish_enabled"):
            if type(getattr(config, name)) is not bool:
                raise ScoutError(f"Set {name} to true or false.")
        return cls(**values)


@dataclass(frozen=True)
class Attachment:
    kind: str
    file: object = field(repr=False)


@dataclass(frozen=True)
class Message:
    channel_id: int
    message_id: int
    date: datetime
    body: str = field(repr=False)
    urls: tuple[str, ...] = field(repr=False)
    username: str | None = None
    footer_urls: tuple[str, ...] = field(default=(), repr=False)
    reactions: tuple[tuple[str, int], ...] = ()
    aliases: tuple[str, ...] = ()
    attachment: Attachment | None = None
    group_id: int | None = None
    unsupported_media: bool = False

    def links(self):
        return dict.fromkeys((*self.urls, *text_links(self.body)))


@dataclass(frozen=True)
class Item:
    kind: str
    key: str
    url: str = field(repr=False)
    origin: Message


@dataclass(frozen=True)
class Editorial:
    key: str
    origin: Message
    body: str = field(repr=False)
    attachments: tuple[Attachment, ...] = field(repr=False)
    kind = "x"


def footer_start(body):
    # One trailing line can be a signature; a blank line can separate a longer footer.
    body = body.rstrip()
    block = body.rfind("\n\n")
    if block >= 0 and body[block + 2:].count("\n") <= 2:
        return block + 2
    return body.rfind("\n") + 1


def normalize_publisher_lines(body):
    def replace_decoration(match):
        name = match[0][1:-1].strip()
        return f"«{name}»" if name else match[0]

    body = PUBLISHER_DECORATION.sub(replace_decoration, body)
    lines = []
    for line in body.split("\n"):
        text = line.strip()
        if 3 <= len(text) <= 82 and (text[0], text[-1]) in RTL_PUBLISHER_BRACKETS:
            name = text[1:-1].strip()
            if any(unicodedata.bidirectional(char) in {"R", "AL"} for char in name):
                line = f"«{name}»"
        lines.append(line)
    return "\n".join(lines)


def looks_promotional(message):
    if PROMOTION.search(search_text(POSSIBLE_LINK.sub(" ", message.body))):
        return True
    start = footer_start(message.body)
    footer = message.body[start:]
    allowed = {name.casefold() for name in message.aliases}
    if message.username:
        allowed.add(message.username.casefold())
    for url in message.links():
        if is_x_post_link(url):
            author = split_link(url).path.split("/")[1].lower()
            if author != "i":
                allowed.add(author)
    if start and any(name.casefold() not in allowed
                     for name in TELEGRAM_MENTION.findall(POSSIBLE_LINK.sub(" ", footer))):
        return True
    for url in (*message.footer_urls, *text_links(footer)):
        if proxy_link(url) or is_x_post_link(url):
            continue
        link = split_link(url)
        if link and link.scheme in {"http", "https"}:
            own_channel = (link.netloc.lower() in TELEGRAM_HOSTS
                           and link.path.lstrip("/").split("/", 1)[0].lower() in allowed)
            if not own_channel:
                return True
        if link and link.scheme == "tg":
            return True
    return False


def reaction_score(message):
    score = 0
    for emoji, count in message.reactions:
        emoji = emoji.replace("\ufe0f", "")
        if emoji in POSITIVE_REACTIONS:
            score += 3 * count
        elif emoji in NEGATIVE_REACTIONS:
            score -= 4 * count
        else:
            score += count
    return score


def proxy_items(message):
    items = {}
    for url in message.links():
        canonical = proxy_link(url)
        if canonical is not None and canonical not in items:
            key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            items[canonical] = Item("proxy", key, canonical, message)
    return list(items.values())


def choose_proxies(config, messages, used_messages, now, *, newest_first=False):
    for message in sorted(messages, key=lambda item: (item.date, item.channel_id, item.message_id),
                          reverse=newest_first):
        age = now - message.date.timestamp()
        if (not 0 <= age <= config.proxy_max_age_hours * 3600
                or (message.channel_id, message.message_id) in used_messages or looks_promotional(message)):
            continue
        proxies = proxy_items(message)
        if proxies:
            yield proxies


def choose_editorial(config, messages, seen, used_messages, now):
    keyword_pattern = None
    if config.keywords:
        phrases = "|".join(map(re.escape, config.keywords))
        keyword_pattern = re.compile(rf"(?<!\w)(?:{phrases})(?!\w)")
    groups = {}
    for message in messages:
        if not 0 <= now - message.date.timestamp() <= config.x_max_age_hours * 3600:
            continue
        group = (message.channel_id, message.group_id, None if message.group_id else message.message_id)
        groups.setdefault(group, []).append(message)

    enabled_media = {"photo": config.include_photos, "video": config.include_videos}
    ranked = {}
    for members in groups.values():
        members.sort(key=lambda message: message.message_id)
        if any(looks_promotional(message) or (message.channel_id, message.message_id) in used_messages
               for message in members):
            continue
        attachments = tuple(message.attachment for message in members if message.attachment is not None)
        if (any(message.unsupported_media for message in members)
                or any(not enabled_media[item.kind] for item in attachments)):
            continue
        origin = members[0]
        body = "\n\n".join(dict.fromkeys(message.body.strip() for message in members if message.body.strip()))
        searchable = search_text(POSSIBLE_LINK.sub(" ", body))
        if keyword_pattern and not keyword_pattern.search(searchable):
            continue
        score = max((reaction_score(message) for message in members if message.reactions), default=0)
        if score < 0:
            continue
        # Service messages and bare links have no editorial text to reproduce.
        content = " ".join(searchable.split())
        has_text = any(char.isalnum() for char in content)
        if not attachments and not has_text:
            continue
        if not has_text:
            body = ""
        if attachments and len(content) < 25:
            if all(item.kind == "photo" for item in attachments):
                identity = "photos:" + ",".join(map(str, sorted({item.file.id for item in attachments})))
            else:
                identity = "media:" + ",".join(sorted({f"{item.kind}:{item.file.id}" for item in attachments}))
        else:
            identity = "text:" + content
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        if ("x", key) in seen:
            continue
        rank = (score, origin.date, origin.channel_id, origin.message_id)
        if key not in ranked or rank > ranked[key][0]:
            ranked[key] = (rank, Editorial(key, origin, body, attachments))
    return [item for _, item in sorted(ranked.values(), key=lambda entry: entry[0], reverse=True)]


class State:
    def __init__(self, path: Path, *, read_only=False):
        if read_only:
            self.db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            return
        prepare_database(path)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS deliveries (
                id INTEGER PRIMARY KEY,
                destination INTEGER NOT NULL,
                attempted_at INTEGER NOT NULL,
                confirmed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS delivered_items (
                delivery_id INTEGER NOT NULL REFERENCES deliveries(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                source_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                PRIMARY KEY (delivery_id, kind, fingerprint)
            );
            CREATE TABLE IF NOT EXISTS flood_wait (
                singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
                resume_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS activation (
                destination INTEGER PRIMARY KEY,
                started_at INTEGER NOT NULL
            );
        """)

    def wait_until(self):
        row = self.db.execute("SELECT resume_at FROM flood_wait").fetchone()
        return row[0] if row else 0

    def activated_since(self, destination, now):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO activation VALUES (?, ?)", (destination, now))
            row = self.db.execute("SELECT started_at FROM activation WHERE destination = ?", (destination,)).fetchone()
        return row[0]

    def seen(self, config, now):
        rows = self.db.execute("""
            SELECT kind, fingerprint, source_id, message_id
            FROM delivered_items JOIN deliveries ON deliveries.id = delivery_id
            WHERE destination = ? AND attempted_at >= ?
        """, (config.destination, now - RETENTION_SECONDS)).fetchall()
        return ({(kind, key) for kind, key, _, _ in rows},
                {(source, message) for kind, _, source, message in rows if kind == "proxy"},
                {(source, message) for kind, _, source, message in rows if kind == "x"})

    def reserve(self, destination, items, now):
        with self.db:
            delivery_id = self.db.execute(
                "INSERT INTO deliveries(destination, attempted_at) VALUES (?, ?)", (destination, now)
            ).lastrowid
            self.db.executemany("""
                INSERT INTO delivered_items(delivery_id, kind, fingerprint, source_id, message_id)
                VALUES (?, ?, ?, ?, ?)
            """, [(delivery_id, item.kind, item.key, item.origin.channel_id, item.origin.message_id) for item in items])
        return delivery_id

    def confirm(self, delivery_id):
        with self.db:
            self.db.execute("UPDATE deliveries SET confirmed = 1 WHERE id = ?", (delivery_id,))

    def defer(self, resume_at, delivery_id):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO flood_wait VALUES (1, ?)", (resume_at,))
            if delivery_id is not None:
                self.db.execute("DELETE FROM deliveries WHERE id = ?", (delivery_id,))

    def trim(self, now):
        with self.db:
            self.db.execute("DELETE FROM deliveries WHERE attempted_at < ?", (now - RETENTION_SECONDS,))

    def counts(self, destination, now):
        confirmed, unconfirmed = self.db.execute("""
            SELECT count(*) FILTER (WHERE confirmed = 1), count(*) FILTER (WHERE confirmed = 0)
            FROM deliveries WHERE destination = ? AND attempted_at >= ?
        """, (destination, now - RETENTION_SECONDS)).fetchone()
        return confirmed, unconfirmed
