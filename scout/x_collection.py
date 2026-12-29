"""Isolated, allowance-limited collection of authorized individual X timelines."""

import time

from .control import transaction
from .local import ScoutError
from .x_provider import POST_ID, ProviderFailure, credential
from .x_quota import XQuota

X_COLLECTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS x_collection_state (
    source_id INTEGER PRIMARY KEY REFERENCES x_sources(id),
    retention_days INTEGER NOT NULL CHECK (retention_days BETWEEN 1 AND 90),
    authorized INTEGER NOT NULL DEFAULT 1,
    author_id TEXT,
    checkpoint TEXT,
    poll_head TEXT,
    poll_cursor TEXT,
    poll_pages INTEGER NOT NULL DEFAULT 0,
    poll_finished REAL,
    gaps INTEGER NOT NULL DEFAULT 0,
    history_cursor TEXT,
    history_remaining INTEGER NOT NULL DEFAULT 0,
    history_status TEXT NOT NULL DEFAULT 'idle',
    failures INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ready'
);
CREATE TABLE IF NOT EXISTS x_timeline_posts (
    source_id INTEGER NOT NULL REFERENCES x_sources(id),
    post_id TEXT NOT NULL,
    posted_at INTEGER NOT NULL,
    text TEXT NOT NULL,
    last_seen REAL NOT NULL,
    edited_at REAL,
    PRIMARY KEY (source_id, post_id)
);
CREATE INDEX IF NOT EXISTS x_post_retention ON x_timeline_posts(source_id, posted_at);
CREATE TABLE IF NOT EXISTS x_timeline_tombstones (
    source_id INTEGER NOT NULL REFERENCES x_sources(id),
    post_id TEXT NOT NULL,
    PRIMARY KEY (source_id, post_id)
);
CREATE TABLE IF NOT EXISTS x_provider_holds (
    account TEXT PRIMARY KEY REFERENCES x_provider_accounts(label),
    until_at REAL NOT NULL
);
"""

PAGE_SIZE = 20
MAX_LIVE_PAGES = 50
DAY = 86_400


def revoke_source_collection(db, source_id):
    db.execute("DELETE FROM x_timeline_posts WHERE source_id=?", (source_id,))
    db.execute("""
        UPDATE x_collection_state SET authorized=0, checkpoint=NULL, poll_head=NULL, poll_cursor=NULL,
            poll_pages=0, poll_finished=NULL, history_cursor=NULL, history_remaining=0,
            history_status='idle', failures=0, retry_at=0, status='revoked' WHERE source_id=?
    """, (source_id,))


class XCollection:
    def __init__(self, db, provider=None, credentials=None):
        self.db = db
        self.provider = provider
        self.credentials = credentials
        self.quota = XQuota(db)

    def authorize(self, source_id, days):
        if not 1 <= days <= 90:
            raise ScoutError("Use an approved retention window of 1 to 90 days.")
        with transaction(self.db):
            if not self.db.execute("SELECT 1 FROM x_sources WHERE id=? AND removed=0", (source_id,)).fetchone():
                raise ScoutError("This X source is not configured.")
            self.db.execute("""
                INSERT INTO x_collection_state (source_id, retention_days) VALUES (?, ?)
                ON CONFLICT(source_id) DO UPDATE SET retention_days=excluded.retention_days, authorized=1
            """, (source_id, days))
            self._expire_source(source_id, time.time() - days * DAY)

    def revoke(self, source_id):
        with transaction(self.db):
            revoke_source_collection(self.db, source_id)

    def reset_cursors(self, source_id):
        with self.db:
            changed = self.db.execute("""
                UPDATE x_collection_state SET poll_cursor=NULL, poll_head=NULL, poll_pages=0,
                    poll_finished=NULL, history_cursor=NULL, failures=0, retry_at=0, status='ready'
                WHERE source_id=? AND authorized=1
            """, (source_id,)).rowcount
            if not changed:
                raise ScoutError("This X source is not authorized.")

    def queue_backfill(self, source_id, pages):
        if not 1 <= pages <= MAX_LIVE_PAGES:
            raise ScoutError("Request 1 to 50 pages of authorized history.")
        with transaction(self.db):
            changed = self.db.execute("""
                UPDATE x_collection_state SET history_cursor=NULL, history_remaining=?, history_status='queued'
                WHERE source_id=? AND authorized=1 AND history_remaining=0
                  AND EXISTS (SELECT 1 FROM x_sources WHERE id=? AND removed=0)
            """, (pages, source_id, source_id)).rowcount
            if not changed:
                raise ScoutError("Authorize this source first or let its current backfill finish.")

    def delete_post(self, source_id, post_id):
        if not POST_ID.fullmatch(post_id):
            raise ScoutError("Use the numeric X post ID.")
        with transaction(self.db):
            if not self.db.execute("SELECT 1 FROM x_sources WHERE id=?", (source_id,)).fetchone():
                raise ScoutError("This X source is not configured.")
            self.db.execute("INSERT OR IGNORE INTO x_timeline_tombstones VALUES (?, ?)", (source_id, post_id))
            self.db.execute("DELETE FROM x_timeline_posts WHERE source_id=? AND post_id=?", (source_id, post_id))

    def status(self, source_id):
        row = self.db.execute("""
            SELECT authorized, status, poll_finished, gaps, history_status, history_remaining, retention_days
            FROM x_collection_state WHERE source_id=?
        """, (source_id,)).fetchone()
        return dict(row) if row else None

    def test_free(self, source_id):
        active = self._active(source_id)
        if not active:
            raise ScoutError("The test requires an authorized, enabled source with an approved Free allocation.")
        source = active[0]
        account = self.db.execute("SELECT plan FROM x_provider_accounts WHERE label=?", (source["account"],)).fetchone()
        if account["plan"] != "free":
            raise ScoutError("The live test requires the Free allocation.")
        selected = self._key(source["account"])
        if selected is None:
            raise ScoutError("No registered Free credential file is readable.")
        slot, key = selected
        if self.quota.reserve(source_id, "poll", expected_account=source["account"], key_slot=slot) is None:
            raise ScoutError("The Free allocation is unavailable or has no polling credit.")
        try:
            page = self.provider.timeline(key, source["handle"], None, 5)
            if source["author_id"] and page.posts and source["author_id"] != page.author_id:
                raise ProviderFailure("source_identity_changed")
        except ProviderFailure as error:
            self._failure(source, error, time.time())
            raise ScoutError(f"Free timeline test failed ({error.kind}).") from None
        return {"posts_received": len(page.posts), "next_page_available": page.cursor is not None}

    def _expire_source(self, source_id, cutoff):
        self.db.execute("DELETE FROM x_timeline_posts WHERE source_id=? AND posted_at<?", (source_id, cutoff))

    def _expire(self, now):
        with self.db:
            self.db.execute("""
                DELETE FROM x_timeline_posts AS p
                WHERE EXISTS (SELECT 1 FROM x_collection_state c JOIN x_sources s ON s.id=c.source_id
                    WHERE c.source_id=p.source_id
                      AND (c.authorized=0 OR s.removed=1 OR p.posted_at < ? - c.retention_days * ?))
            """, (now, DAY))

    def _active(self, source_id=None):
        return self.db.execute("""
            SELECT c.*, s.handle, s.interval_seconds, a.account FROM x_collection_state c
            JOIN x_sources s ON s.id=c.source_id JOIN x_source_allocations a ON a.source_id=s.id
            JOIN x_provider_accounts q ON q.label=a.account
            WHERE c.authorized=1 AND s.removed=0 AND s.monitoring_requested=1 AND q.approved=1
              AND (? IS NULL OR s.id=?)
            ORDER BY c.source_id
        """, (source_id, source_id)).fetchall()

    def _key(self, account):
        slots = self.db.execute("""
            SELECT name FROM x_provider_key_slots WHERE account=? ORDER BY name <> 'primary', name
        """, (account,))
        for slot in slots:
            name = slot["name"]
            key = credential(self.credentials, account, name)
            if key:
                return name, key
        return None

    def step(self, now=None):
        """Try one page per eligible source. Return the count of charged attempts."""
        if now is None:
            now = time.time()
        self._expire(now)
        return sum(self._step_source(source, now) for source in self._active())

    def _step_source(self, source, now):
        if source["retry_at"] > now:
            return False
        hold = self.db.execute("SELECT until_at FROM x_provider_holds WHERE account=?", (source["account"],)).fetchone()
        if hold and hold["until_at"] > now:
            self._status(source["source_id"], "provider_hold")
            return False
        poll = (source["poll_cursor"] is not None or source["poll_finished"] is None
                or source["poll_finished"] + source["interval_seconds"] <= now)
        if not poll and not source["history_remaining"]:
            return False
        selected = self._key(source["account"])
        if selected is None:
            self._status(source["source_id"], "credential_missing")
            return False
        slot, key = selected
        cursor = source["poll_cursor" if poll else "history_cursor"]
        kind = "retry" if source["failures"] else "poll" if poll else "backfill"
        reserved = self.quota.reserve(source["source_id"], kind, expected_account=source["account"], key_slot=slot)
        if reserved is None and poll and source["history_remaining"] and not source["failures"]:
            # Poll reserves cannot consume the protected history allocation.
            poll = False
            cursor = source["history_cursor"]
            reserved = self.quota.reserve(source["source_id"], "backfill", expected_account=source["account"], key_slot=slot)
        if reserved is None:
            self._status(source["source_id"], "quota_wait")
            return False
        try:
            page = self.provider.timeline(key, source["handle"], cursor, PAGE_SIZE)
            if page.cursor and page.cursor == cursor:
                raise ProviderFailure("cursor_repeated")
            if source["author_id"] and page.posts and page.author_id != source["author_id"]:
                raise ProviderFailure("source_identity_changed")
        except ProviderFailure as error:
            self._failure(source, error, now)
            return True
        with transaction(self.db):
            active = self._active(source["source_id"])
            if active and active[0]["account"] == source["account"] and active[0]["retention_days"] == source["retention_days"]:
                self._commit(source, page, poll, now)
        return True

    def _status(self, source_id, status):
        with self.db:
            self.db.execute("UPDATE x_collection_state SET status=? WHERE source_id=? AND status<>?",
                            (status, source_id, status))

    def _failure(self, source, error, now):
        delay = max(error.delay, min(3600, 30 * 2 ** min(source["failures"], 7)))
        with transaction(self.db):
            active = self._active(source["source_id"])
            if not active or active[0]["account"] != source["account"]:
                return
            if error.kind in ("quota_exhausted", "rate_limited", "authorization", "tool_error"):
                account = self.db.execute("SELECT ends_at FROM x_provider_accounts WHERE label=?", (source["account"],)).fetchone()
                reset = account["ends_at"] or (int(now) // DAY + 1) * DAY
                until = max(now + delay, reset if error.kind in ("quota_exhausted", "tool_error")
                            or (error.kind == "rate_limited" and not error.delay) else now + 900)
                self.db.execute("""
                    INSERT INTO x_provider_holds VALUES (?, ?) ON CONFLICT(account) DO UPDATE SET
                        until_at=max(until_at, excluded.until_at)
                """, (source["account"], until))
            self.db.execute("""
                UPDATE x_collection_state SET failures=failures+1, retry_at=?, status=? WHERE source_id=?
            """, (now + delay, error.kind, source["source_id"]))

    def _commit(self, source, page, poll, now):
        source_id = source["source_id"]
        cutoff = now - source["retention_days"] * DAY
        conflict = """
            DO UPDATE SET edited_at=CASE WHEN x_timeline_posts.text<>excluded.text
                THEN excluded.last_seen ELSE x_timeline_posts.edited_at END,
                text=excluded.text, last_seen=excluded.last_seen
        """ if poll else "DO NOTHING"
        for post in page.posts:
            if cutoff <= post.created_at <= now + 300:
                self.db.execute(f"""
                    INSERT INTO x_timeline_posts (source_id, post_id, posted_at, text, last_seen)
                    SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (
                        SELECT 1 FROM x_timeline_tombstones WHERE source_id=? AND post_id=?
                    ) ON CONFLICT(source_id, post_id) {conflict}
                """, (source_id, post.id, post.created_at, post.text, now, source_id, post.id))
        self.db.execute("""
            UPDATE x_collection_state SET author_id=coalesce(author_id, ?), failures=0, retry_at=0, status='ok'
            WHERE source_id=?
        """, (page.author_id, source_id))
        if not poll:
            remaining = source["history_remaining"] - 1
            if not page.cursor or (page.posts and all(post.created_at < cutoff for post in page.posts)):
                cursor = None
                remaining = 0
                state = "end_of_available_history"
            else:
                cursor = page.cursor if remaining else None
                state = "running" if remaining else "page_limit_reached"
            self.db.execute("""
                UPDATE x_collection_state SET history_cursor=?, history_remaining=?, history_status=? WHERE source_id=?
            """, (cursor, remaining, state, source_id))
            return

        observed = {post.id for post in page.posts}
        boundary = source["checkpoint"]
        head = max(observed | {value for value in (source["poll_head"], boundary) if value}, key=int, default=None)
        reached = boundary in observed
        pages = source["poll_pages"] + 1
        if boundary is None or reached or not page.cursor or pages >= MAX_LIVE_PAGES:
            gap = boundary is not None and not reached
            self.db.execute("""
                UPDATE x_collection_state SET checkpoint=?, poll_head=NULL, poll_cursor=NULL, poll_pages=0,
                    poll_finished=?, gaps=gaps+?, status=? WHERE source_id=?
            """, (head, now, gap, "history_gap" if gap else "ok", source_id))
        else:
            self.db.execute("UPDATE x_collection_state SET poll_head=?, poll_cursor=?, poll_pages=? WHERE source_id=?",
                            (head, page.cursor, pages, source_id))
