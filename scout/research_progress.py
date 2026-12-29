"""Durable investigation usage, evidence identity and approved destinations."""

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

from .control import transaction
from .local import ScoutError
from .public_research import FetchError, PublicFetcher
from .research import public_url

RESEARCH_PROGRESS_SCHEMA = """
CREATE TABLE IF NOT EXISTS research_sessions (
    job_id INTEGER PRIMARY KEY REFERENCES investigation_jobs(id),
    limits TEXT NOT NULL,
    expires_at REAL NOT NULL,
    phase TEXT NOT NULL DEFAULT 'retrieval',
    model_state TEXT,
    stop TEXT
);
CREATE TABLE IF NOT EXISTS research_events (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES investigation_jobs(id),
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    started_at REAL NOT NULL,
    duration_ms INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_input_tokens INTEGER,
    error TEXT
);
CREATE TABLE IF NOT EXISTS research_pauses (
    job_id INTEGER PRIMARY KEY REFERENCES research_sessions(job_id), paused_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS research_events_job ON research_events (job_id, kind, target);
CREATE TABLE IF NOT EXISTS research_native_searches (
    event_id INTEGER PRIMARY KEY REFERENCES research_events(id),
    completed_events INTEGER NOT NULL,
    result_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS research_material (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES investigation_jobs(id),
    url TEXT NOT NULL,
    title TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    checked_at REAL NOT NULL,
    published_at TEXT,
    UNIQUE (job_id, url, sha256)
);
CREATE TABLE IF NOT EXISTS research_leads (
    job_id INTEGER NOT NULL REFERENCES investigation_jobs(id),
    url TEXT NOT NULL,
    origin TEXT NOT NULL,
    PRIMARY KEY (job_id, url)
);
CREATE TABLE IF NOT EXISTS research_url_approvals (
    job_id INTEGER NOT NULL REFERENCES investigation_jobs(id),
    url TEXT NOT NULL,
    kind TEXT NOT NULL,
    approved_by INTEGER,
    approved_at REAL NOT NULL,
    PRIMARY KEY (job_id, url)
);
"""


@dataclass(frozen=True)
class ResearchLimits:
    rounds: int = 2
    searches: int = 1
    pages: int = 5
    ai_calls: int = 2
    tokens: int = 40_000
    seconds: int = 150

    def __post_init__(self):
        for name, low, high in (("rounds", 1, 6), ("searches", 0, 6), ("pages", 1, 12),
                                ("ai_calls", 1, 6), ("tokens", 1, 200_000), ("seconds", 1, 600)):
            if not low <= getattr(self, name) <= high:
                raise ScoutError(f"Investigation {name} must be between {low} and {high}.")


def reviewable_url(value):
    url = public_url(value)
    host = urlsplit(url).hostname
    if not re.fullmatch(r"[a-z0-9.-]+\.[a-z][a-z0-9-]*", host) or host.endswith((".localhost", ".local", ".internal")):
        raise ScoutError("Supply an exact public HTTPS document URL.")
    try:
        PublicFetcher([host])._validate_url(url)
    except (ValueError, FetchError):
        raise ScoutError("Supply an exact public HTTPS document URL.") from None
    return url


class ResearchProgress:
    def __init__(self, db):
        self.db = db

    def begin(self, job_id, limits):
        with self.db:
            now = time.time()
            self.db.execute("INSERT OR IGNORE INTO research_sessions (job_id, limits, expires_at) VALUES (?, ?, ?)",
                            (job_id, json.dumps(asdict(limits)), now + limits.seconds))
            paused = self.db.execute("DELETE FROM research_pauses WHERE job_id=? RETURNING paused_at", (job_id,)).fetchone()
            if paused:
                self.db.execute("UPDATE research_sessions SET expires_at=expires_at+? WHERE job_id=?",
                                (max(0, now - paused[0]), job_id))
        row = self.db.execute("SELECT * FROM research_sessions WHERE job_id = ?", (job_id,)).fetchone()
        return ResearchLimits(**json.loads(row["limits"])), row["expires_at"], json.loads(row["model_state"] or "null")

    def pause(self, job_id, now):
        self.db.execute("INSERT OR IGNORE INTO research_pauses SELECT job_id,? FROM research_sessions WHERE job_id=?", (now, job_id))

    def phase(self, job_id, phase, model_state=None, stop=None):
        with self.db:
            self.db.execute("UPDATE research_sessions SET phase = ?, model_state = coalesce(?, model_state), stop = ? WHERE job_id = ?",
                            (phase, json.dumps(model_state) if model_state is not None else None, stop, job_id))

    def lead(self, job_id, url, origin):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO research_leads VALUES (?, ?, ?)", (job_id, url, origin))

    def approval(self, job_id, url):
        row = self.db.execute("SELECT kind FROM research_url_approvals WHERE job_id = ? AND url = ?", (job_id, url)).fetchone()
        return row[0] if row else None

    def material(self, job_id, document, text):
        digest = hashlib.sha256(text.encode()).hexdigest()
        with transaction(self.db):
            self.db.execute("""INSERT OR IGNORE INTO research_material
                (job_id, url, title, sha256, checked_at, published_at) VALUES (?, ?, ?, ?, ?, ?)""",
                (job_id, document.url, document.title, digest, document.checked_at, document.published_at))
            return self.db.execute("SELECT id FROM research_material WHERE job_id = ? AND url = ? AND sha256 = ?",
                                   (job_id, document.url, digest)).fetchone()[0]

    def targets(self, job_id, kind):
        return {row[0] for row in self.db.execute("SELECT target FROM research_events WHERE job_id = ? AND kind = ?", (job_id, kind))}

    def native_errors(self, job_id):
        return [row[0] for row in self.db.execute("""SELECT error FROM research_events
            WHERE job_id = ? AND kind = 'ai' AND target LIKE 'native:%' AND error IS NOT NULL""", (job_id,))]

    def reserve(self, job_id, kind, target):
        with self.db:
            return self.db.execute("INSERT INTO research_events (job_id, kind, target, started_at) VALUES (?, ?, ?, ?)",
                                   (job_id, kind, target, time.time())).lastrowid

    def finish(self, event, *, usage=None, error=None):
        with self.db:
            self._finish(event, usage, error)

    def _finish(self, event, usage, error):
        self.db.execute("""UPDATE research_events SET duration_ms = max(0, CAST((? - started_at) * 1000 AS INTEGER)),
            input_tokens = ?, output_tokens = ?, cached_input_tokens = ?, error = ? WHERE id = ?""",
            (time.time(), getattr(usage, "input_tokens", None), getattr(usage, "output_tokens", None),
             getattr(usage, "cached_input_tokens", None), error, event))

    def finish_native(self, event, job_id, *, result, usage, error, urls):
        with transaction(self.db):
            self._finish(event, usage, error)
            if result is not None:
                self.db.execute("INSERT INTO research_native_searches VALUES (?, ?, ?)", (event, result.events, len(result.urls)))
                self.db.executemany("INSERT OR IGNORE INTO research_leads VALUES (?, ?, 'native')", ((job_id, url) for url in urls))

    def status(self, job_id):
        session = self.db.execute("SELECT limits, phase, stop FROM research_sessions WHERE job_id = ?", (job_id,)).fetchone()
        if not session:
            return None
        totals = self.db.execute("""SELECT count(CASE WHEN kind = 'ai' AND error IS NOT 'deferred' THEN 1 END) AS ai_calls,
            count(CASE WHEN kind = 'ai' AND target LIKE 'native:%' AND error IS NOT 'deferred' THEN 1 END) AS native_calls,
            coalesce(sum(completed_events), 0) AS native_events,
            count(CASE WHEN kind = 'search' THEN 1 END) AS searches, count(DISTINCT CASE WHEN kind = 'page' THEN target END) AS pages,
            coalesce(sum(input_tokens), 0) AS input_tokens, coalesce(sum(output_tokens), 0) AS output_tokens,
            coalesce(sum(cached_input_tokens), 0) AS cached_input_tokens,
            count(CASE WHEN kind = 'ai' AND duration_ms IS NOT NULL AND input_tokens IS NULL AND output_tokens IS NULL THEN 1 END) AS unmetered,
            coalesce(sum(duration_ms), 0) AS duration_ms
            FROM research_events LEFT JOIN research_native_searches ON event_id = research_events.id WHERE job_id = ?""", (job_id,)).fetchone()
        sources = [dict(row) for row in self.db.execute("SELECT url, origin FROM research_leads WHERE job_id = ? ORDER BY rowid LIMIT 24", (job_id,))]
        evidence = self.db.execute("SELECT count(*) FROM research_material WHERE job_id = ?", (job_id,)).fetchone()[0]
        return {**dict(totals), "limits": json.loads(session["limits"]), "phase": session["phase"], "stop": session["stop"],
                "sources": sources, "evidence": evidence}
