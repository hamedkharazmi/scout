"""Shared state for the collector, Bot API process, and resumable work."""

import re
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .local import ScoutError

HEARTBEAT_STALE_AFTER = 35
CATALOG_MAX_AGE = 600


CONTROL_SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    paused INTEGER NOT NULL DEFAULT 0,
    notifications INTEGER NOT NULL DEFAULT 0,
    raw INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'stopped',
    heartbeat REAL,
    catalog_at REAL
);
INSERT OR IGNORE INTO telegram_control (id) VALUES (1);
CREATE TABLE IF NOT EXISTS telegram_catalog (
    channel_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    username TEXT,
    head INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_backfill_jobs (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES telegram_sources(channel_id),
    post_limit INTEGER NOT NULL,
    since_at TEXT,
    until_at TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    error TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS telegram_one_active_backfill
    ON telegram_backfill_jobs (channel_id) WHERE status IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS telegram_backfill_requests (
    request_key TEXT PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES telegram_backfill_jobs(id)
);
CREATE TABLE IF NOT EXISTS telegram_errors (
    id INTEGER PRIMARY KEY,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_notification_users (
    user_id INTEGER PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS bot_languages (
    user_id INTEGER PRIMARY KEY,
    language TEXT NOT NULL CHECK (language IN ('en', 'fa'))
);
CREATE TABLE IF NOT EXISTS telegram_notifications (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES telegram_notification_users(user_id),
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    raw INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    ready_at REAL NOT NULL DEFAULT 0,
    retry_canceled INTEGER NOT NULL DEFAULT 0,
    UNIQUE (user_id, channel_id, message_id),
    FOREIGN KEY (channel_id, message_id) REFERENCES telegram_posts(channel_id, message_id)
);
CREATE INDEX IF NOT EXISTS telegram_pending_notifications
    ON telegram_notifications (ready_at, id) WHERE status = 'pending';
"""


@dataclass(frozen=True)
class JoinedChannel:
    id: int
    title: str
    username: str | None
    head: int


@dataclass(frozen=True)
class ManagedChannel:
    id: int
    title: str
    username: str | None
    enabled: bool
    notifications: bool


@dataclass(frozen=True)
class Settings:
    paused: bool
    notifications: bool
    raw: bool


@dataclass(frozen=True)
class RecentPost:
    title: str
    text: str
    permalink: str
    posted_at: str


@dataclass(frozen=True)
class BackfillJob:
    id: int
    channel_id: int
    limit: int
    since: str | None
    until: str | None
    status: str
    error: str | None


@dataclass(frozen=True)
class Notification:
    id: int
    user_id: int
    title: str
    text: str
    permalink: str
    raw: bool


@contextmanager
def transaction(db):
    """Reserve the writer before checking shared state."""
    db.execute("BEGIN IMMEDIATE")
    with db:
        yield


def history_offset(until: datetime | None) -> datetime | None:
    if until is None:
        return None
    # Telegram's history RPC encodes UTC epoch seconds in a signed 32-bit field.
    if not datetime(1970, 1, 1, tzinfo=UTC) < until <= datetime(2038, 1, 19, 3, 14, 7, tzinfo=UTC):
        raise ScoutError("UNTIL falls outside Telegram's supported history date range.")
    if until.microsecond:
        return until.replace(microsecond=0) + timedelta(seconds=1)
    return until


class Control:
    def __init__(self, db):
        self.db = db

    def settings(self) -> Settings:
        row = self.db.execute("SELECT paused, notifications, raw FROM telegram_control WHERE id = 1").fetchone()
        return Settings(*map(bool, row))

    def set_setting(self, name: str, value: bool):
        if name not in ("paused", "notifications", "raw"):
            raise ValueError("Unknown Scout setting")
        with self.db:
            self.db.execute(f"UPDATE telegram_control SET {name} = ? WHERE id = 1", (int(value),))
            if name == "notifications" and not value:
                self.db.execute("UPDATE telegram_notifications SET status = 'skipped' WHERE status = 'pending'")
                self.db.execute("UPDATE telegram_notifications SET retry_canceled = 1 WHERE status = 'sending'")
            if name == "raw" and not value:
                self.db.execute("UPDATE telegram_notifications SET raw = 0 WHERE status IN ('pending', 'sending') AND raw = 1")

    def record_catalog(self, channels: list[JoinedChannel]):
        with self.db:
            self.db.execute("DELETE FROM telegram_catalog")
            self.db.executemany(
                "INSERT INTO telegram_catalog VALUES (?, ?, ?, ?)",
                ((c.id, c.title, c.username, c.head) for c in channels),
            )
            self.db.execute("UPDATE telegram_control SET catalog_at = ? WHERE id = 1", (time.time(),))
            self.db.execute("""
                UPDATE telegram_sources SET (title, username) = (
                    SELECT title, username FROM telegram_catalog WHERE channel_id = telegram_sources.channel_id
                ) WHERE EXISTS (
                    SELECT 1 FROM telegram_catalog WHERE channel_id = telegram_sources.channel_id
                )
            """)

    def catalog_page(self, offset: int, limit: int):
        return [ManagedChannel(*row) for row in self.db.execute("""
            SELECT c.channel_id, c.title, c.username, 0, 0
            FROM telegram_catalog c LEFT JOIN telegram_sources s USING (channel_id)
            WHERE s.channel_id IS NULL OR s.removed = 1
            ORDER BY c.title COLLATE NOCASE, c.channel_id LIMIT ? OFFSET ?
        """, (limit, offset))]

    def source_page(self, offset: int, limit: int):
        return [ManagedChannel(*row) for row in self.db.execute("""
            SELECT channel_id, title, username, enabled, notifications FROM telegram_sources
            WHERE removed = 0 ORDER BY title COLLATE NOCASE, channel_id LIMIT ? OFFSET ?
        """, (limit, offset))]

    def source(self, channel_id: int) -> ManagedChannel | None:
        row = self.db.execute("""
            SELECT channel_id, title, username, enabled, notifications FROM telegram_sources
            WHERE channel_id = ? AND removed = 0
        """, (channel_id,)).fetchone()
        return ManagedChannel(*row) if row is not None else None

    def select_joined(self, channel_id: int) -> bool:
        with self.db:
            return self._select_joined(channel_id)

    def select_joined_handle(self, value: str) -> int:
        handle = value.removeprefix("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{1,32}", handle):
            raise ScoutError("Use a Telegram channel username such as @example.")
        with transaction(self.db):
            match = self.db.execute(
                "SELECT channel_id FROM telegram_catalog WHERE username=? COLLATE NOCASE", (handle,)
            ).fetchone()
            if match is None:
                raise ScoutError("Join this broadcast channel with the collector account and wait for its joined list to refresh.")
            channel_id = match[0]
            if self.source(channel_id) is None and not self._select_joined(channel_id):
                raise ScoutError("Wait for a fresh joined channel list from the connected collector.")
            return channel_id

    def _select_joined(self, channel_id: int) -> bool:
        now = time.time()
        return self.db.execute("""
            INSERT INTO telegram_sources (channel_id, title, username, checkpoint)
            SELECT channel_id, title, username, head FROM telegram_catalog CROSS JOIN telegram_control
            WHERE channel_id = ? AND state = 'connected' AND heartbeat >= ? AND catalog_at >= ?
            ON CONFLICT (channel_id) DO UPDATE
            SET title = excluded.title, username = excluded.username, enabled = 1, removed = 0
            WHERE telegram_sources.removed = 1
        """, (channel_id, now - HEARTBEAT_STALE_AFTER, now - CATALOG_MAX_AGE)).rowcount == 1

    def source_progress(self, channel_id: int):
        return self.db.execute("""
            SELECT s.checkpoint, (SELECT count(*) FROM telegram_posts p WHERE p.channel_id=s.channel_id) AS posts
            FROM telegram_sources s WHERE s.channel_id=?
        """, (channel_id,)).fetchone()

    def change_source(self, channel_id: int, action: str) -> bool:
        clauses = {
            "enable": "enabled = 1",
            "disable": "enabled = 0",
            "remove": "enabled = 0, removed = 1, notifications = 0",
            "notify_on": "notifications = 1",
            "notify_off": "notifications = 0",
        }
        if action not in clauses:
            raise ValueError("Unknown source action")
        with self.db:
            changed = self.db.execute(f"""
                UPDATE telegram_sources SET {clauses[action]} WHERE channel_id = ? AND removed = 0
            """, (channel_id,)).rowcount
            if action in ("remove", "disable", "notify_off"):
                self.db.execute("""
                    UPDATE telegram_notifications SET status = 'skipped'
                    WHERE channel_id = ? AND status = 'pending'
                """, (channel_id,))
                self.db.execute("""
                    UPDATE telegram_notifications SET retry_canceled = 1
                    WHERE channel_id = ? AND status = 'sending'
                """, (channel_id,))
            if action == "remove":
                self.db.execute("""
                    UPDATE telegram_backfill_jobs SET status = 'canceled', error = 'Source removed.'
                    WHERE channel_id = ? AND status IN ('queued', 'running')
                """, (channel_id,))
                self.db.execute("DELETE FROM telegram_backfills WHERE channel_id = ?", (channel_id,))
            return bool(changed)

    def can_collect(self, channel_id: int) -> bool:
        return self.db.execute("""
            SELECT 1 FROM telegram_sources s CROSS JOIN telegram_control c
            WHERE s.channel_id = ? AND s.enabled = 1 AND s.removed = 0 AND c.paused = 0
        """, (channel_id,)).fetchone() is not None

    def recent_posts(self, limit: int):
        return [RecentPost(*row) for row in self.db.execute("""
            SELECT s.title, p.text, p.permalink, p.posted_at
            FROM telegram_posts p JOIN telegram_sources s USING (channel_id)
            WHERE s.removed = 0 ORDER BY p.posted_at DESC, p.message_id DESC, p.channel_id LIMIT ?
        """, (limit,))]

    def overview(self) -> dict:
        values = dict(self.db.execute("""
            SELECT state, heartbeat, catalog_at,
                (SELECT count(*) FROM telegram_posts) AS posts,
                (SELECT count(*) FROM telegram_sources WHERE enabled = 1 AND removed = 0) AS sources,
                (SELECT count(*) FROM telegram_backfill_jobs WHERE status IN ('queued', 'running')) AS pending,
                (SELECT max(posted_at) FROM telegram_posts) AS last_post,
                (SELECT count(*) FROM telegram_notifications WHERE status = 'uncertain') AS uncertain
            FROM telegram_control WHERE id = 1
        """).fetchone())
        values["errors"] = [row[0] for row in self.db.execute("SELECT detail FROM telegram_errors ORDER BY id DESC LIMIT 5")]
        return values

    def set_state(self, state: str):
        with self.db:
            self.db.execute("UPDATE telegram_control SET state = ?, heartbeat = ? WHERE id = 1", (state, time.time()))

    def heartbeat(self):
        with self.db:
            self.db.execute("UPDATE telegram_control SET heartbeat = ? WHERE id = 1", (time.time(),))

    def record_error(self, detail: str):
        with self.db:
            self.db.execute("INSERT INTO telegram_errors (detail) VALUES (?)", (detail,))
            self.db.execute("DELETE FROM telegram_errors WHERE id <= (SELECT max(id) - 20 FROM telegram_errors)")

    def queue_backfill(self, channel_id: int, limit: int, since, until, request_key: str) -> tuple[int, bool]:
        if not 1 <= limit <= 5000:
            raise ScoutError("Choose a limit between 1 and 5000 posts.")
        if until is not None:
            history_offset(datetime.fromisoformat(until))
        with transaction(self.db):
            replay = self.db.execute(
                "SELECT job_id FROM telegram_backfill_requests WHERE request_key = ?", (request_key,)
            ).fetchone()
            if replay is not None:
                return replay[0], False
            source = self.source(channel_id)
            if source is None or not source.enabled:
                raise ScoutError("Select and enable the source before requesting a backfill.")
            active = self.active_backfill(channel_id)
            if active is None and self.db.execute("""
                SELECT 1 FROM telegram_backfills WHERE channel_id = ? AND owner_job IS NULL
            """, (channel_id,)).fetchone() is not None:
                raise ScoutError("This source has an unfinished CLI backfill. Resume it from the terminal first.")
            job_id = active if active is not None else self.db.execute("""
                INSERT INTO telegram_backfill_jobs (channel_id, post_limit, since_at, until_at) VALUES (?, ?, ?, ?)
            """, (channel_id, limit, since, until)).lastrowid
            self.db.execute("INSERT INTO telegram_backfill_requests VALUES (?, ?)", (request_key, job_id))
            return job_id, active is None

    def active_backfill(self, channel_id: int) -> int | None:
        row = self.db.execute("""
            SELECT id FROM telegram_backfill_jobs WHERE channel_id = ? AND status IN ('queued', 'running')
        """, (channel_id,)).fetchone()
        return row[0] if row else None

    def recent_jobs(self, limit: int):
        return [BackfillJob(*row) for row in self.db.execute(
            "SELECT * FROM telegram_backfill_jobs ORDER BY id DESC LIMIT ?", (limit,)
        )]

    def claim_backfill(self) -> BackfillJob | None:
        with transaction(self.db):
            row = self.db.execute("""
                SELECT j.* FROM telegram_backfill_jobs j JOIN telegram_sources s USING (channel_id)
                CROSS JOIN telegram_control c
                WHERE j.status IN ('queued', 'running') AND s.enabled = 1 AND s.removed = 0 AND c.paused = 0
                ORDER BY j.id LIMIT 1
            """).fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE telegram_backfill_jobs SET status = 'running' WHERE id = ?", (row["id"],))
            return BackfillJob(*row)

    def job_can_run(self, job_id: int, channel_id: int) -> bool:
        return self.can_collect(channel_id) and self.db.execute("""
            SELECT 1 FROM telegram_backfill_jobs WHERE id = ? AND channel_id = ? AND status = 'running'
        """, (job_id, channel_id)).fetchone() is not None

    def fail_backfill(self, job_id: int, detail: str):
        with self.db:
            changed = self.db.execute("""
                UPDATE telegram_backfill_jobs SET status = 'failed', error = ?
                WHERE id = ? AND status = 'running'
            """, (detail, job_id)).rowcount
            if changed:
                self.db.execute("DELETE FROM telegram_backfills WHERE owner_job = ?", (job_id,))

    def register_user(self, user_id: int):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO telegram_notification_users VALUES (?)", (user_id,))

    def language(self, user_id: int):
        row = self.db.execute("SELECT language FROM bot_languages WHERE user_id=?", (user_id,)).fetchone()
        return row[0] if row else "en"

    def set_language(self, user_id: int, language: str):
        with self.db:
            self.db.execute("""
                INSERT INTO bot_languages VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET language=excluded.language
            """, (user_id, language))

    def enqueue_notifications(self, channel_id: int, message_id: int):
        """Called in the transaction inserting a new live post."""
        self.db.execute("""
            INSERT INTO telegram_notifications (user_id, channel_id, message_id, raw)
            SELECT u.user_id, s.channel_id, ?, c.raw
            FROM telegram_notification_users u CROSS JOIN telegram_sources s CROSS JOIN telegram_control c
            WHERE s.channel_id = ? AND s.notifications = 1 AND c.notifications = 1
            ON CONFLICT (user_id, channel_id, message_id) DO NOTHING
        """, (message_id, channel_id))

    def recover_notifications(self):
        with self.db:
            self.db.execute("UPDATE telegram_notifications SET status = 'uncertain' WHERE status = 'sending'")

    def next_notification(self, allowed: frozenset[int]) -> Notification | None:
        with transaction(self.db):
            row = self.db.execute("""
                SELECT n.id, n.user_id, s.title, p.text, p.permalink, n.raw AND c.raw AS raw,
                    c.notifications AND s.notifications AND s.enabled AND NOT s.removed AS enabled
                FROM telegram_notifications n JOIN telegram_posts p USING (channel_id, message_id)
                JOIN telegram_sources s USING (channel_id) CROSS JOIN telegram_control c
                WHERE n.status = 'pending' AND n.ready_at <= ?
                ORDER BY n.ready_at, n.id LIMIT 1
            """, (time.time(),)).fetchone()
            if row is None:
                return None
            send = row["enabled"] and row["user_id"] in allowed
            self.db.execute("UPDATE telegram_notifications SET status = ? WHERE id = ?",
                            ("sending" if send else "skipped", row["id"]))
            return Notification(*tuple(row)[:-1]) if send else None

    def finish_notification(self, notification_id: int, status: str, retry_after: float = 0):
        if status not in ("sent", "skipped", "uncertain", "pending"):
            raise ValueError("Unknown notification status")
        with self.db:
            self.db.execute("""
                UPDATE telegram_notifications
                SET status = CASE WHEN ? = 'pending' AND retry_canceled = 1 THEN 'skipped' ELSE ? END,
                    ready_at = ?
                WHERE id = ? AND status = 'sending'
            """, (status, status, time.time() + retry_after, notification_id))
