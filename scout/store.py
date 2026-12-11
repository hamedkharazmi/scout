"""SQLite storage for Telegram sources, posts, and recovery progress."""

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .local import prepare_database


@dataclass(frozen=True)
class Channel:
    id: int
    title: str
    username: str | None


@dataclass(frozen=True)
class Post:
    channel_id: int
    message_id: int
    posted_at: datetime
    text: str
    permalink: str
    links: tuple[str, ...]
    media: dict | None


@dataclass(frozen=True)
class Source:
    channel: Channel
    checkpoint: int
    post_count: int


@dataclass(frozen=True)
class Backfill:
    channel_id: int
    since: str | None
    until: str | None
    before_id: int
    remaining: int
    limit: int


SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_sources (
    channel_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    username TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    checkpoint INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_posts (
    channel_id INTEGER NOT NULL REFERENCES telegram_sources(channel_id),
    message_id INTEGER NOT NULL,
    posted_at TEXT NOT NULL,
    text TEXT NOT NULL,
    permalink TEXT NOT NULL,
    links_json TEXT NOT NULL,
    media_json TEXT,
    PRIMARY KEY (channel_id, message_id)
);
CREATE TABLE IF NOT EXISTS telegram_backfills (
    channel_id INTEGER PRIMARY KEY REFERENCES telegram_sources(channel_id),
    since_at TEXT,
    until_at TEXT,
    before_id INTEGER NOT NULL,
    remaining INTEGER NOT NULL,
    initial_limit INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_rate_limit (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    retry_after REAL NOT NULL
);
"""


class Store:
    def __init__(self, connection: sqlite3.Connection):
        self.db = connection
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)

    def sources(self, *, counts=False) -> list[Source]:
        query = """
            SELECT channel_id, title, username, checkpoint, 0 AS post_count
            FROM telegram_sources WHERE enabled = 1 ORDER BY channel_id
        """
        if counts:
            query = """
                SELECT s.channel_id, s.title, s.username, s.checkpoint,
                    (SELECT count(*) FROM telegram_posts p WHERE p.channel_id = s.channel_id) AS post_count
                FROM telegram_sources s WHERE s.enabled = 1 ORDER BY s.channel_id
            """
        return [
            Source(Channel(row["channel_id"], row["title"], row["username"]), row["checkpoint"], row["post_count"])
            for row in self.db.execute(query)
        ]

    def select_source(self, channel: Channel, baseline: int):
        with self.db:
            self.db.execute(
                """
                INSERT INTO telegram_sources (channel_id, title, username, checkpoint)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (channel_id) DO UPDATE SET
                    title = excluded.title, username = excluded.username, enabled = 1
                """,
                (channel.id, channel.title, channel.username, baseline),
            )

    def disable_source(self, channel_id: int) -> bool:
        with self.db:
            return self.db.execute(
                "UPDATE telegram_sources SET enabled = 0 WHERE channel_id = ? AND enabled = 1",
                (channel_id,),
            ).rowcount == 1

    def save_posts(self, posts, *, progress: tuple[int, int] | None = None):
        with self.db:
            self._insert_posts(posts)
            if progress is not None:
                channel_id, message_id = progress
                self.db.execute(
                    "UPDATE telegram_sources SET checkpoint = max(checkpoint, ?) WHERE channel_id = ?",
                    (message_id, channel_id),
                )

    def backfill(self, channel_id: int) -> Backfill | None:
        row = self.db.execute(
            "SELECT * FROM telegram_backfills WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        return Backfill(*row) if row is not None else None

    def start_backfill(self, job: Backfill):
        with self.db:
            self.db.execute(
                "INSERT INTO telegram_backfills VALUES (?, ?, ?, ?, ?, ?)",
                (job.channel_id, job.since, job.until, job.before_id, job.remaining, job.limit),
            )

    def save_backfill(self, channel_id: int, posts, *, before_id: int, remaining: int):
        with self.db:
            self._insert_posts(posts)
            if remaining:
                self.db.execute(
                    "UPDATE telegram_backfills SET before_id = ?, remaining = ? WHERE channel_id = ?",
                    (before_id, remaining, channel_id),
                )
            else:
                self.db.execute("DELETE FROM telegram_backfills WHERE channel_id = ?", (channel_id,))

    def rate_delay(self) -> float:
        row = self.db.execute("SELECT retry_after FROM telegram_rate_limit WHERE id = 1").fetchone()
        return max(0, row[0] - time.time()) if row else 0

    def defer_requests(self, seconds: int):
        with self.db:
            self.db.execute(
                """
                INSERT INTO telegram_rate_limit VALUES (1, ?)
                ON CONFLICT (id) DO UPDATE SET retry_after = max(retry_after, excluded.retry_after)
                """,
                (time.time() + seconds,),
            )

    def _insert_posts(self, posts):
        self.db.executemany(
            """
            INSERT INTO telegram_posts VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (channel_id, message_id) DO NOTHING
            """,
            (
                (
                    post.channel_id,
                    post.message_id,
                    post.posted_at.astimezone(UTC).isoformat(),
                    post.text,
                    post.permalink,
                    json.dumps(post.links),
                    json.dumps(post.media) if post.media is not None else None,
                )
                for post in posts
            ),
        )


@contextmanager
def open_store(path: Path):
    prepare_database(path)
    connection = sqlite3.connect(path)
    try:
        yield Store(connection)
    finally:
        connection.close()
