"""Persistent feed checkpoints, source permissions and source-item identity."""

import hashlib
import json
import time
import unicodedata
from urllib.parse import urlsplit

from .control import transaction
from .feed_format import canonical_url
from .local import ScoutError
from .operations import Operations, QueueFull
from .source_permissions import ACTIVE_FEED_GRANT as ACTIVE_GRANT


FEEDS_SCHEMA = """
CREATE TABLE IF NOT EXISTS feed_sources (
    id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, host TEXT NOT NULL, interval INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0, basis TEXT, ai INTEGER NOT NULL DEFAULT 0, expires_at REAL,
    grant_id INTEGER NOT NULL DEFAULT 0, revision INTEGER NOT NULL DEFAULT 0,
    next_poll REAL NOT NULL DEFAULT 0, last_success REAL, error TEXT, etag TEXT, modified TEXT, cursor TEXT,
    backfill_limit INTEGER NOT NULL DEFAULT 0, backfill_since REAL, backfill_until REAL
);
CREATE TABLE IF NOT EXISTS feed_host_schedule (host TEXT PRIMARY KEY, next_poll REAL NOT NULL);
CREATE TABLE IF NOT EXISTS feed_grants (
    source_id INTEGER NOT NULL REFERENCES feed_sources(id), grant_id INTEGER NOT NULL,
    basis TEXT NOT NULL, ai INTEGER NOT NULL, recorded_at REAL NOT NULL, expires_at REAL, evidence_prefix TEXT,
    PRIMARY KEY(source_id,grant_id)
);
CREATE TABLE IF NOT EXISTS feed_items (id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS feed_identities (
    kind TEXT NOT NULL, identity TEXT NOT NULL, item_id INTEGER NOT NULL REFERENCES feed_items(id),
    PRIMARY KEY (kind,identity)
);
CREATE TABLE IF NOT EXISTS feed_occurrences (
    id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES feed_items(id),
    source_id INTEGER NOT NULL REFERENCES feed_sources(id), entry_key TEXT NOT NULL,
    url TEXT NOT NULL, title TEXT NOT NULL, summary TEXT NOT NULL, published_at REAL, collected_at REAL NOT NULL,
    eligible_grant INTEGER, UNIQUE(source_id,entry_key)
);
CREATE INDEX IF NOT EXISTS feed_occurrences_item ON feed_occurrences(item_id,id);
CREATE TABLE IF NOT EXISTS feed_inputs (
    input_id INTEGER PRIMARY KEY REFERENCES editorial_inputs(id), item_id INTEGER NOT NULL UNIQUE REFERENCES feed_items(id),
    occurrence_id INTEGER NOT NULL REFERENCES feed_occurrences(id), grant_id INTEGER NOT NULL
);
"""

def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


class FeedStore:
    def __init__(self, db):
        self.db = db

    def add(self, url, interval=1800):
        url = canonical_url(url)
        if not 300 <= interval <= 86_400:
            raise ScoutError("Choose a polling interval from 300 to 86400 seconds.")
        with transaction(self.db):
            self.db.execute("INSERT OR IGNORE INTO feed_sources(url,host,interval) VALUES (?,?,?)", (url, urlsplit(url).hostname, interval))
            return self.db.execute("SELECT id FROM feed_sources WHERE url=?", (url,)).fetchone()[0]

    def source(self, source_id):
        row = self.db.execute("SELECT * FROM feed_sources WHERE id=?", (source_id,)).fetchone()
        if not row:
            raise ScoutError("Choose an existing feed source ID.")
        return row

    def list(self, offset=0, count=100):
        return self.db.execute("SELECT id,url,enabled,ai,basis,expires_at FROM feed_sources ORDER BY id LIMIT ? OFFSET ?", (count, offset)).fetchall()

    def configure_interval(self, source_id, interval):
        if not 300 <= interval <= 86_400:
            raise ScoutError("Choose a polling interval from 300 to 86400 seconds.")
        with transaction(self.db):
            self.source(source_id)
            self.db.execute("UPDATE feed_sources SET interval=?,revision=revision+1 WHERE id=?", (interval, source_id))

    def authorize(self, source_id, basis, ai=False, expires=None, evidence_prefix=None):
        if not basis.strip() or len(basis) > 1000 or (expires is not None and expires <= time.time()):
            raise ScoutError("Record a current permission basis and an optional future expiry.")
        prefix = canonical_url(evidence_prefix) if evidence_prefix else None
        with transaction(self.db):
            self.source(source_id)
            self.db.execute("""UPDATE feed_sources SET basis=?,ai=?,expires_at=?,grant_id=grant_id+1,
                revision=revision+1,enabled=0,etag=NULL,modified=NULL WHERE id=?""", (basis.strip(), ai, expires, source_id))
            self.db.execute("INSERT INTO feed_grants SELECT id,grant_id,basis,ai,?,expires_at,? FROM feed_sources WHERE id=?",
                            (time.time(), prefix, source_id))

    def revoke(self, source_id):
        with transaction(self.db):
            self.source(source_id)
            self.db.execute("UPDATE feed_sources SET basis=NULL,ai=0,enabled=0,grant_id=grant_id+1,revision=revision+1 WHERE id=?",
                            (source_id,))

    def enable(self, source_id, enabled):
        with transaction(self.db):
            row = self.source(source_id)
            if enabled and (not row["basis"] or row["expires_at"] is not None and row["expires_at"] <= time.time()):
                raise ScoutError("Authorize this exact feed with the local CLI before enabling it.")
            self.db.execute("UPDATE feed_sources SET enabled=?,revision=revision+1 WHERE id=?", (enabled, source_id))

    def backfill(self, source_id, limit, since=None, until=None):
        if not 1 <= limit <= 200 or (since is not None and until is not None and since >= until):
            raise ScoutError("Use 1–200 items and an ordered optional UTC date range.")
        with transaction(self.db):
            self.source(source_id)
            self.db.execute("""UPDATE feed_sources SET backfill_limit=?,backfill_since=?,backfill_until=?,
                next_poll=0,revision=revision+1 WHERE id=?""", (limit, since, until, source_id))

    def reserve_poll(self):
        with transaction(self.db):
            now = time.time()
            row = self.db.execute(f"""SELECT s.* FROM feed_sources s LEFT JOIN feed_host_schedule h USING(host)
                WHERE {ACTIVE_GRANT} AND s.next_poll<=? AND coalesce(h.next_poll,0)<=?
                ORDER BY s.next_poll,s.id LIMIT 1""", (now, now)).fetchone()
            if row:
                self.db.execute("UPDATE feed_sources SET next_poll=? WHERE id=?", (now + row["interval"], row["id"]))
                self.db.execute("""INSERT INTO feed_host_schedule VALUES (?,?)
                    ON CONFLICT(host) DO UPDATE SET next_poll=excluded.next_poll""", (row["host"], now + 15))
            return row

    def fail(self, reservation, error, retry_at=None):
        with transaction(self.db):
            self.db.execute("UPDATE feed_sources SET error=?,next_poll=max(next_poll,?) WHERE id=? AND revision=?",
                            (error, retry_at or 0, reservation["id"], reservation["revision"]))
            if retry_at:
                self.db.execute("UPDATE feed_host_schedule SET next_poll=max(next_poll,?) WHERE host=?", (retry_at, reservation["host"]))

    def complete(self, reservation, entries, *, etag=None, modified=None, unchanged=False):
        with transaction(self.db):
            source_id, now = reservation["id"], time.time()
            active = self.db.execute(f"SELECT s.* FROM feed_sources s WHERE {ACTIVE_GRANT} AND id=? AND revision=?",
                                     (source_id, reservation["revision"])).fetchone()
            if not active:
                return
            if unchanged:
                self.db.execute("UPDATE feed_sources SET last_success=?,error=NULL WHERE id=?", (now, source_id))
                return
            wanted = sorted(entries, key=lambda entry: entry.published_at or 0, reverse=True)
            history_limit = active["backfill_limit"]
            seen_keys = set()
            for entry in wanted:
                if entry.key in seen_keys:
                    continue
                seen_keys.add(entry.key)
                last_success = active["last_success"]
                live = last_success is not None and (
                    not active["backfill_limit"] or entry.published_at is not None and entry.published_at > last_success
                )
                historical = bool(history_limit and not live and self._in_history(entry, active))
                if historical:
                    history_limit -= 1
                self._record(entry, active, live or historical, now)
            self.db.execute("""UPDATE feed_sources SET last_success=?,etag=?,modified=?,cursor=coalesce(?,cursor),
                error=NULL,backfill_limit=0,backfill_since=NULL,backfill_until=NULL WHERE id=?""",
                (now, etag, modified, wanted[0].key if wanted else None, source_id))

    @staticmethod
    def _in_history(entry, source):
        since, until = source["backfill_since"], source["backfill_until"]
        when = entry.published_at
        return (since is None or when is not None and when >= since) and (until is None or when is not None and when < until)

    def _record(self, entry, source, selected, now):
        grant = source["grant_id"] if source["ai"] and selected else None
        prior = self.db.execute("SELECT id FROM feed_occurrences WHERE source_id=? AND entry_key=?", (source["id"], entry.key)).fetchone()
        if prior:
            if grant is not None and source["backfill_limit"]:
                if self.db.execute("""UPDATE feed_occurrences SET eligible_grant=? WHERE id=? AND url=? AND title=? AND summary=?""",
                                   (grant, prior[0], entry.url, entry.title, entry.summary)).rowcount:
                    self.db.execute("UPDATE feed_inputs SET grant_id=? WHERE occurrence_id=?", (grant, prior[0]))
            return
        keys = [("url", entry.url)]
        if len(entry.summary) >= 32:
            text = unicodedata.normalize("NFKC", entry.title + "\n" + entry.summary).casefold()
            keys.append(("text", digest(" ".join(text.split()))))
        item_id = None
        for key in keys:
            row = self.db.execute("SELECT item_id FROM feed_identities WHERE kind=? AND identity=?", key).fetchone()
            if row:
                item_id = row[0]
                break
        if item_id is None:
            item_id = self.db.execute("INSERT INTO feed_items DEFAULT VALUES").lastrowid
        self.db.executemany("INSERT OR IGNORE INTO feed_identities VALUES (?,?,?)", ((*key, item_id) for key in keys))
        self.db.execute("""INSERT INTO feed_occurrences(item_id,source_id,entry_key,url,title,summary,published_at,collected_at,eligible_grant)
            VALUES (?,?,?,?,?,?,?,?,?)""", (item_id, source["id"], entry.key, entry.url, entry.title, entry.summary,
                                         entry.published_at, now, grant))

    def admit(self, editorial, limit=10):
        with transaction(self.db):
            if not editorial.status()["enabled"] or Operations(self.db).expired():
                return 0
            rows = self.db.execute(f"""SELECT o.*,s.grant_id FROM feed_occurrences o JOIN feed_sources s ON s.id=o.source_id
                WHERE {ACTIVE_GRANT} AND s.ai=1 AND o.eligible_grant=s.grant_id
                AND NOT EXISTS (SELECT 1 FROM feed_inputs f WHERE f.item_id=o.item_id)
                ORDER BY o.collected_at,o.id LIMIT ?""", (limit,)).fetchall()
            admitted = 0
            for item in rows:
                identity = digest(f"authorized-feed:{item['item_id']}")
                payload = self.candidate_payload(item)
                try:
                    self.db.execute("SAVEPOINT feed_admission")
                    job_id, created = editorial._admit_fixture(item["title"], json.dumps(payload, ensure_ascii=False), identity, "authorized_feed")
                    self.db.execute("""INSERT OR IGNORE INTO feed_inputs SELECT input_id,?,?,? FROM editorial_jobs WHERE id=?""",
                                    (item["item_id"], item["id"], item["grant_id"], job_id))
                except QueueFull:
                    self.db.execute("ROLLBACK TO feed_admission")
                    break
                finally:
                    self.db.execute("RELEASE feed_admission")
                admitted += int(created)
            return admitted

    def candidate_payload(self, item):
        return {"name": item["title"], "summary": item["summary"] or item["title"],
                "sources": [{"url": item["url"], "kind": "original"}]}

    def evidence_permitted(self, input_id, url):
        row = self.db.execute("""SELECT g.evidence_prefix FROM feed_inputs f JOIN feed_occurrences o ON o.id=f.occurrence_id
            JOIN feed_grants g ON g.source_id=o.source_id AND g.grant_id=f.grant_id WHERE f.input_id=? AND o.url=?""",
                              (input_id, url)).fetchone()
        prefix = row[0] if row else None
        return bool(prefix and (url == prefix or prefix.endswith("/") and url.startswith(prefix)))
