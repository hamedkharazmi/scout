"""SQLite storage for Telegram sources, posts, and recovery progress."""

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .control import CONTROL_SCHEMA, Control, transaction
from .editorial_store import EDITORIAL_SCHEMA, EditorialStore
from .investigation_store import INVESTIGATION_SCHEMA, InvestigationStore
from .local import prepare_database
from .operations import OPERATIONS_SCHEMA
from .feed_store import FEEDS_SCHEMA
from .telegram_intake import TELEGRAM_AI_SCHEMA, TelegramIntake
from .x_sources import X_SOURCES_SCHEMA
from .x_quota import X_QUOTA_SCHEMA
from .x_collection import X_COLLECTION_SCHEMA
from .x_intake import X_AI_SCHEMA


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
    forwarded: bool = False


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
    owner_job: int | None = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_sources (
    channel_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    username TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    checkpoint INTEGER NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0,
    notifications INTEGER NOT NULL DEFAULT 0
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
    initial_limit INTEGER NOT NULL,
    owner_job INTEGER
);
CREATE TABLE IF NOT EXISTS telegram_rate_limit (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    retry_after REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS telegram_newest_posts ON telegram_posts (posted_at DESC, message_id DESC);
"""


class Store:
    def __init__(self, connection: sqlite3.Connection):
        self.db = connection
        self.db.row_factory = sqlite3.Row
        self._migrate_provenance()
        self._migrate_x_accounts()
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA + CONTROL_SCHEMA + EDITORIAL_SCHEMA + INVESTIGATION_SCHEMA
                              + OPERATIONS_SCHEMA + FEEDS_SCHEMA + X_SOURCES_SCHEMA + X_QUOTA_SCHEMA
                              + X_COLLECTION_SCHEMA)
        with transaction(self.db):
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(telegram_sources)")}
            for column in ("removed", "notifications"):
                if column not in columns:
                    self.db.execute(f"ALTER TABLE telegram_sources ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(telegram_backfills)")}
            if "owner_job" not in columns:
                self.db.execute("ALTER TABLE telegram_backfills ADD COLUMN owner_job INTEGER")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(telegram_notifications)")}
            if "retry_canceled" not in columns:
                self.db.execute("ALTER TABLE telegram_notifications ADD COLUMN retry_canceled INTEGER NOT NULL DEFAULT 0")
        self.control = Control(self.db)
        self.db.executescript(TELEGRAM_AI_SCHEMA + X_AI_SCHEMA)
        self.telegram_intake = TelegramIntake(self.db)
        self.editorial = EditorialStore(self.db)
        self.investigation = InvestigationStore(self.db)
        self.editorial.initialize_rules()
        self.editorial.memory.initialize()

    def _migrate_provenance(self):
        legacy = "SELECT sql FROM sqlite_schema WHERE name=? AND instr(sql, 'authorized_x')=0"
        tables = (("editorial_inputs", EDITORIAL_SCHEMA), ("investigation_jobs", INVESTIGATION_SCHEMA))
        if not any(self.db.execute(legacy, (table,)).fetchone() for table, _ in tables):
            return
        self.db.execute("PRAGMA foreign_keys=OFF")
        with transaction(self.db):
            for table, schema in tables:
                if not self.db.execute(legacy, (table,)).fetchone():
                    continue
                start = f"CREATE TABLE IF NOT EXISTS {table} ("
                definition = schema.split(start, 1)[1].split("\n);", 1)[0]
                temporary = f"{table}_provenance_upgrade"
                self.db.execute(f"CREATE TABLE {temporary} ({definition}\n)")
                columns = [row[1] for row in self.db.execute(f"PRAGMA table_info({temporary})")]
                if columns != [row[1] for row in self.db.execute(f"PRAGMA table_info({table})")]:
                    raise sqlite3.IntegrityError("Unexpected Scout provenance schema")
                columns = ",".join(columns)
                self.db.execute(f"INSERT INTO {temporary} ({columns}) SELECT {columns} FROM {table}")
                self.db.execute(f"DROP TABLE {table}")
                self.db.execute(f"ALTER TABLE {temporary} RENAME TO {table}")
            if self.db.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("Scout provenance migration did not preserve relationships")

    def _migrate_x_accounts(self):
        row = self.db.execute(
            "SELECT sql FROM sqlite_schema WHERE type='table' AND name='x_provider_accounts'"
        ).fetchone()
        if not row or "UNIQUE CHECK (plan" not in row[0]:
            return
        self.db.execute("PRAGMA foreign_keys=OFF")
        with transaction(self.db):
            start = "CREATE TABLE IF NOT EXISTS x_provider_accounts ("
            definition = X_QUOTA_SCHEMA.split(start, 1)[1].split("\n);", 1)[0]
            temporary = "x_provider_accounts_multi_upgrade"
            self.db.execute(f"CREATE TABLE {temporary} ({definition}\n)")
            columns = [r[1] for r in self.db.execute(f"PRAGMA table_info({temporary})")]
            if columns != [r[1] for r in self.db.execute("PRAGMA table_info(x_provider_accounts)")]:
                raise sqlite3.IntegrityError("Unexpected x_provider_accounts schema")
            cols = ",".join(columns)
            self.db.execute(f"INSERT INTO {temporary} ({cols}) SELECT {cols} FROM x_provider_accounts")
            self.db.execute("DROP TABLE x_provider_accounts")
            self.db.execute(f"ALTER TABLE {temporary} RENAME TO x_provider_accounts")
            if self.db.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("x_provider_accounts migration did not preserve relationships")

    def sources(self, *, counts=False) -> list[Source]:
        query = """
            SELECT channel_id, title, username, checkpoint, 0 AS post_count
            FROM telegram_sources WHERE enabled = 1 AND removed = 0 ORDER BY channel_id
        """
        if counts:
            query = """
                SELECT s.channel_id, s.title, s.username, s.checkpoint,
                    (SELECT count(*) FROM telegram_posts p WHERE p.channel_id = s.channel_id) AS post_count
                FROM telegram_sources s WHERE s.enabled = 1 AND s.removed = 0 ORDER BY s.channel_id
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
                    title = excluded.title, username = excluded.username, enabled = 1, removed = 0
                """,
                (channel.id, channel.title, channel.username, baseline),
            )

    def disable_source(self, channel_id: int) -> bool:
        return self.control.change_source(channel_id, "disable")

    def save_posts(self, posts, *, progress: tuple[int, int] | None = None, managed_channel=None, notify=False):
        with transaction(self.db):
            if managed_channel is not None and not self.control.can_collect(managed_channel):
                return False
            self._insert_posts(posts, notify=notify)
            if progress is not None:
                channel_id, message_id = progress
                self.db.execute(
                    "UPDATE telegram_sources SET checkpoint = max(checkpoint, ?) WHERE channel_id = ?",
                    (message_id, channel_id),
                )
            return True

    def backfill(self, channel_id: int) -> Backfill | None:
        row = self.db.execute(
            "SELECT * FROM telegram_backfills WHERE channel_id = ?", (channel_id,)
        ).fetchone()
        return Backfill(*row) if row is not None else None

    def start_backfill(self, job: Backfill, *, job_id: int | None = None):
        with transaction(self.db):
            if job_id is not None and not self.control.job_can_run(job_id, job.channel_id):
                return False
            if job_id is None and (
                not self.control.can_collect(job.channel_id) or self.control.active_backfill(job.channel_id) is not None
            ):
                return False
            self.db.execute(
                "INSERT INTO telegram_backfills VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job.channel_id, job.since, job.until, job.before_id, job.remaining, job.limit, job_id),
            )
            return True

    def save_backfill(self, channel_id: int, posts, *, before_id: int, remaining: int, job_id: int | None = None):
        with transaction(self.db):
            if job_id is not None and not self.control.job_can_run(job_id, channel_id):
                return False
            if job_id is None and (
                not self.control.can_collect(channel_id)
                or self.db.execute(
                    "SELECT 1 FROM telegram_backfills WHERE channel_id = ? AND owner_job IS NULL", (channel_id,)
                ).fetchone() is None
            ):
                return False
            self._insert_posts(posts, backfill=True)
            if remaining:
                self.db.execute(
                    "UPDATE telegram_backfills SET before_id = ?, remaining = ? WHERE channel_id = ?",
                    (before_id, remaining, channel_id),
                )
            else:
                self.db.execute("DELETE FROM telegram_backfills WHERE channel_id = ?", (channel_id,))
                if job_id is not None:
                    self.db.execute("UPDATE telegram_backfill_jobs SET status = 'done' WHERE id = ?", (job_id,))
            return True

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

    def _insert_posts(self, posts, *, notify=False, backfill=False):
        insert = """
            INSERT INTO telegram_posts VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (channel_id, message_id) DO NOTHING
        """
        for post in posts:
            row = (
                post.channel_id,
                post.message_id,
                post.posted_at.astimezone(UTC).isoformat(),
                post.text,
                post.permalink,
                json.dumps(post.links),
                json.dumps(post.media) if post.media is not None else None,
            )
            inserted = self.db.execute(insert, row).rowcount
            if not post.forwarded and (inserted or backfill):
                self.telegram_intake.observe(post.channel_id, post.message_id, post.text, backfill=backfill)
            if inserted and notify:
                self.control.enqueue_notifications(row[0], row[1])


@contextmanager
def open_store(path: Path):
    prepare_database(path)
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode = WAL")
        yield Store(connection)
    finally:
        connection.close()
