"""SQLite queue, evidence cache and review decisions for investigations."""

import json
import time
from dataclasses import asdict, dataclass, replace

from .control import transaction
from .editorial_memory import EditorialMemory
from .feed_store import FeedStore, digest as source_digest
from .local import ScoutError
from .operations import CODEX_RESEARCH_HOLD, Operations, QueueFull, utc_start
from .recommendations import RECOMMENDATION_SCHEMA, Recommendations
from .research import Candidate, MAX_DEPTH, ResearchDocument, ResearchFailure, Source, editorial_candidate, read_candidate
from .research_progress import RESEARCH_PROGRESS_SCHEMA, ResearchProgress, reviewable_url
from .source_permissions import ELIGIBLE_INPUT, ELIGIBLE_INVESTIGATION
from .tavily import TAVILY_SCHEMA

MAX_ATTEMPTS = 3

INVESTIGATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS investigation_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 0,
    auto INTEGER NOT NULL DEFAULT 0,
    relevance INTEGER NOT NULL DEFAULT 75,
    usefulness INTEGER NOT NULL DEFAULT 70,
    depth INTEGER NOT NULL DEFAULT 3,
    max_depth INTEGER NOT NULL DEFAULT 6,
    call_budget INTEGER NOT NULL DEFAULT 0,
    request_budget INTEGER NOT NULL DEFAULT 25,
    ttl_seconds INTEGER NOT NULL DEFAULT 604800,
    CHECK (depth >= 1)
);
INSERT OR IGNORE INTO investigation_settings (id, call_budget) VALUES (1, 0);
CREATE TABLE IF NOT EXISTS investigation_jobs (
    id INTEGER PRIMARY KEY,
    editorial_id INTEGER REFERENCES editorial_results(job_id),
    digest TEXT NOT NULL,
    name TEXT NOT NULL,
    candidate TEXT NOT NULL,
    provenance TEXT NOT NULL CHECK (provenance IN ('independent_fixture','authorized_feed','authorized_telegram','authorized_x')),
    state TEXT NOT NULL DEFAULT 'queued',
    depth INTEGER NOT NULL,
    ready_at REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    checked_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS investigation_active_digest
    ON investigation_jobs (digest) WHERE state IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS investigation_digest ON investigation_jobs (digest, id DESC);
CREATE TABLE IF NOT EXISTS investigation_requests (
    key TEXT PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES investigation_jobs(id)
);
CREATE TABLE IF NOT EXISTS investigation_editorial_seen (
    editorial_id INTEGER PRIMARY KEY REFERENCES editorial_results(job_id)
);
CREATE TABLE IF NOT EXISTS investigation_attempts (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES investigation_jobs(id),
    provider TEXT NOT NULL,
    started_at REAL NOT NULL,
    duration_ms INTEGER,
    error TEXT
);
CREATE TABLE IF NOT EXISTS investigation_fetches (
    id INTEGER PRIMARY KEY,
    attempt_id INTEGER NOT NULL REFERENCES investigation_attempts(id),
    started_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS investigation_attempt_day ON investigation_attempts (started_at);
CREATE INDEX IF NOT EXISTS investigation_fetch_day ON investigation_fetches (started_at);
CREATE TABLE IF NOT EXISTS investigation_cache (
    provider TEXT NOT NULL,
    url TEXT NOT NULL,
    document TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (provider, url)
);
CREATE TABLE IF NOT EXISTS investigation_progress (
    job_id INTEGER NOT NULL REFERENCES investigation_jobs(id),
    provider TEXT NOT NULL,
    url TEXT NOT NULL,
    document TEXT,
    PRIMARY KEY (job_id, provider, url)
);
CREATE TABLE IF NOT EXISTS investigation_holds (
    provider TEXT PRIMARY KEY,
    until_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS investigation_reports (
    job_id INTEGER PRIMARY KEY REFERENCES investigation_jobs(id),
    report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS investigation_claims (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES investigation_reports(job_id),
    text TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS investigation_evidence (
    id INTEGER PRIMARY KEY,
    claim_id INTEGER NOT NULL REFERENCES investigation_claims(id),
    url TEXT NOT NULL,
    kind TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    observation TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS investigation_decisions (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES investigation_reports(job_id),
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('approve', 'reject', 'hands_on')),
    feedback TEXT,
    decided_at REAL NOT NULL
);
""" + RESEARCH_PROGRESS_SCHEMA + TAVILY_SCHEMA + RECOMMENDATION_SCHEMA


@dataclass(frozen=True)
class ResearchJob:
    id: int
    attempt_id: int
    attempts: int
    depth: int
    candidate: Candidate


def automatic_candidate(name, text, evaluation, settings) -> Candidate | None:
    action = evaluation.get("next_action")
    if (action not in ("review", "investigate") or evaluation.get("relevance_score", 0) < settings["relevance"]
            or evaluation.get("usefulness_score", 0) < settings["usefulness"]):
        return None
    candidate = editorial_candidate(name, text, evaluation, infer_claims=action == "investigate")
    return candidate if action == "investigate" or candidate.claims else None


class InvestigationStore:
    def __init__(self, db):
        self.db = db
        self.progress = ResearchProgress(db)

    def settings(self) -> dict:
        return dict(self.db.execute("SELECT * FROM investigation_settings WHERE id = 1").fetchone())

    def settings_update(self, **values):
        ranges = {
            "enabled": (0, 1), "auto": (0, 1), "relevance": (0, 100), "usefulness": (0, 100),
            "depth": (1, MAX_DEPTH), "max_depth": (1, MAX_DEPTH), "call_budget": (0, 10_000), "request_budget": (0, 50_000),
            "ttl_seconds": (60, 30 * 86_400),
        }
        for name, value in values.items():
            if name not in ranges or not ranges[name][0] <= value <= ranges[name][1]:
                raise ScoutError(f"Invalid investigation setting: {name}.")
        with transaction(self.db):
            settings = self.settings()
            if values.get("depth", settings["depth"]) > values.get("max_depth", settings["max_depth"]):
                raise ScoutError("Initial research depth cannot exceed maximum research depth.")
            for name, value in values.items():
                self.db.execute(f"UPDATE investigation_settings SET {name} = ? WHERE id = 1", (value,))

    def set_enabled(self, enabled: bool):
        self.settings_update(enabled=enabled)

    def status(self) -> dict:
        data = self.settings()
        for state in ("queued", "running", "failed", "done"):
            data[state] = self.db.execute("SELECT count(*) FROM investigation_jobs WHERE state = ?", (state,)).fetchone()[0]
        midnight = self.utc_day()
        totals = self.db.execute("""
            SELECT count(*) AS calls, coalesce(sum(duration_ms), 0) AS duration_ms,
                (SELECT count(*) FROM investigation_fetches WHERE started_at >= ?) AS requests
            FROM investigation_attempts WHERE started_at >= ?
        """, (midnight, midnight)).fetchone()
        data.update(dict(totals))
        data["hold"] = self.db.execute("SELECT max(until_at) FROM investigation_holds WHERE until_at > ?",
                                       (time.time(),)).fetchone()[0]
        data["recovery_pending"] = bool(self.db.execute("""SELECT 1 FROM investigation_holds h CROSS JOIN operation_limits o
            WHERE h.provider=? AND h.until_at<=? AND o.auto_recover=1""", (CODEX_RESEARCH_HOLD, time.time())).fetchone())
        return data

    @staticmethod
    def utc_day() -> int:
        return int(time.time() // 86_400) * 86_400

    def list_jobs(self, state: str, limit: int) -> list[dict]:
        states = ("queued", "running") if state in ("pending", "queued") else (state, state)
        return [dict(row) for row in self.db.execute("""
            SELECT id, editorial_id, name, state, error, depth
            FROM investigation_jobs WHERE state IN (?, ?) ORDER BY id DESC LIMIT ?
        """, (*states, limit))]

    def job(self, job_id: int) -> dict | None:
        row = self.db.execute("""
            SELECT id, editorial_id, name, state, error, depth FROM investigation_jobs WHERE id = ?
        """, (job_id,)).fetchone()
        return dict(row) if row else None

    def editorial_job(self, editorial_id: int):
        return self.db.execute("""
            SELECT id, state FROM investigation_jobs
            WHERE editorial_id = ? OR id = (SELECT job_id FROM investigation_requests WHERE key = ?)
            ORDER BY id DESC LIMIT 1
        """, (editorial_id, f"editorial-result:{editorial_id}")).fetchone()

    def _link_editorial(self, editorial_id, job_id):
        self.db.execute("""
            INSERT INTO investigation_requests VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET job_id = max(excluded.job_id, investigation_requests.job_id)
        """, (f"editorial-result:{editorial_id}", job_id))

    def report(self, job_id: int) -> dict | None:
        row = self.db.execute("""SELECT r.report, er.evaluation AS editorial FROM investigation_reports r
            JOIN investigation_jobs j ON j.id = r.job_id LEFT JOIN editorial_results er ON er.job_id = j.editorial_id
            WHERE r.job_id = ?""", (job_id,)).fetchone()
        if not row:
            return None
        report = json.loads(row[0])
        if row["editorial"]:
            report["editorial"] = json.loads(row["editorial"])
        report["decisions"] = EditorialMemory(self.db).decisions("investigation", job_id)
        return report

    def _eligible_editorial(self, editorial_id: int):
        return self.db.execute(f"""
            SELECT r.job_id, r.evaluation, i.name,
              CASE WHEN i.provenance='authorized_x' THEN
                json_set(i.text,'$.summary',coalesce(json_extract(r.evaluation,'$.summary'),i.name))
              ELSE i.text END AS text, i.id AS input_id, i.provenance
            FROM editorial_results r JOIN editorial_jobs j ON j.id = r.job_id
            JOIN editorial_inputs i ON i.id = j.input_id
            WHERE r.job_id = ? AND {ELIGIBLE_INPUT}
        """, (editorial_id,)).fetchone()

    def request_editorial(self, editorial_id: int, request_key: str, deeper=False) -> tuple[int, bool]:
        with transaction(self.db):
            row = self._eligible_editorial(editorial_id)
            if row is None:
                raise ScoutError("Choose a completed editorial ID with current source authorization.")
            candidate = editorial_candidate(row["name"], row["text"], json.loads(row["evaluation"]))
            result = self._enqueue(candidate, editorial_id, request_key, deeper)
            self._link_editorial(editorial_id, result[0])
            return result

    def request_fixture(self, candidate: Candidate, request_key: str | None = None, deeper=False):
        with transaction(self.db):
            return self._enqueue(candidate, None, request_key, deeper)

    def request_deeper(self, job_id: int, request_key: str | None = None):
        with transaction(self.db):
            row = self.db.execute("""
                SELECT editorial_id, candidate FROM investigation_jobs WHERE id = ? AND state = 'done'
            """, (job_id,)).fetchone()
            if not row:
                raise ScoutError("Choose a completed investigation to request deeper research.")
            candidate = read_candidate(json.loads(row["candidate"]))
            result = self._enqueue(candidate, row["editorial_id"], request_key, True)
            if result[1]:
                self._copy_url_approvals(job_id, result[0])
            return result

    def _copy_url_approvals(self, source_job, target_job):
        self.db.execute("""INSERT OR IGNORE INTO research_url_approvals
            SELECT ?, url, kind, approved_by, approved_at FROM research_url_approvals WHERE job_id = ?""", (target_job, source_job))

    def request_evidence(self, job_id, url, kind="public", request_key=None, user_id=None):
        url = reviewable_url(url)
        if kind not in ("public", "official", "independent"):
            raise ScoutError("Choose public, official, or independent.")
        with transaction(self.db):
            if request_key:
                previous = self.db.execute("SELECT job_id FROM investigation_requests WHERE key = ?", (request_key,)).fetchone()
                if previous:
                    return previous[0], False
            row = self.db.execute(f"""SELECT editorial_id, candidate, state FROM investigation_jobs j
                WHERE id = ? AND {ELIGIBLE_INVESTIGATION}""", (job_id,)).fetchone()
            if not row or row["state"] != "done":
                raise ScoutError("Choose a completed investigation to add a reviewed URL.")
            candidate = read_candidate(json.loads(row["candidate"]))
            known = self.progress.approval(job_id, url)
            if known == kind:
                return job_id, False
            other = tuple(source for source in candidate.sources if source.url != url)
            updated = replace(candidate, sources=(Source(url, kind), *other[:MAX_DEPTH - 1]))
            target, created = self._enqueue(updated, row["editorial_id"], request_key, False, refresh=True)
            if not created and self.job(target)["state"] == "running" and self.progress.approval(target, url) != kind:
                raise ScoutError("A matching investigation is running. Add the URL after it finishes.")
            self._copy_url_approvals(job_id, target)
            self.db.execute("""INSERT INTO research_url_approvals VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (job_id, url) DO UPDATE SET kind = excluded.kind,
                approved_by = excluded.approved_by, approved_at = excluded.approved_at""", (target, url, kind, user_id, time.time()))
            return target, created

    def _enqueue(self, candidate: Candidate, editorial_id, key, deeper, *, refresh=False, priority=101):
        encoded = json.dumps(asdict(candidate))
        candidate = read_candidate(json.loads(encoded))
        if key:
            previous = self.db.execute("SELECT job_id FROM investigation_requests WHERE key = ?", (key,)).fetchone()
            if previous:
                return previous[0], False
        settings = self.settings()
        digest = candidate.fingerprint()
        provenance = "independent_fixture"
        if editorial_id is not None:
            origin = self._eligible_editorial(editorial_id)
            if origin is None:
                raise ScoutError("Source authorization is inactive for this investigation.")
            provenance = origin["provenance"]
            if provenance == "authorized_feed":
                digest = source_digest(f"authorized-feed:{origin['input_id']}:{digest}")
            elif provenance == "authorized_telegram":
                digest = source_digest(f"authorized-telegram:{origin['input_id']}:{digest}")
            elif provenance == "authorized_x":
                digest = source_digest(f"authorized-x:{origin['input_id']}:{digest}")
        existing = self.db.execute("""
            SELECT id, state, depth, checked_at FROM investigation_jobs WHERE digest = ?
            ORDER BY (state IN ('queued', 'running')) DESC, id DESC LIMIT 1
        """, (digest,)).fetchone()
        fresh = existing and existing["checked_at"] and existing["checked_at"] > time.time() - settings["ttl_seconds"]
        created = not existing or (
            existing["state"] not in ("queued", "running")
            and (deeper or refresh or (existing["state"] == "done" and not fresh))
        )
        if refresh and existing and self.progress.approval(existing["id"], candidate.sources[0].url) == candidate.sources[0].kind:
            created = False
        if created:
            Operations(self.db).require_room("research")
            depth = settings["depth"]
            if deeper and existing:
                depth = min(settings["max_depth"], max(depth, existing["depth"] + 1))
                if depth <= existing["depth"]:
                    raise ScoutError("This investigation already reached the configured maximum depth.")
            job_id = self.db.execute("""
                INSERT INTO investigation_jobs (editorial_id, digest, name, candidate, provenance, depth)
                VALUES (?, ?, ?, ?, ?, ?)
            """, (editorial_id, digest, candidate.name, encoded, provenance, depth)).lastrowid
        else:
            job_id = existing["id"]
        if created or existing["state"] == "queued":
            self.db.execute("""INSERT INTO investigation_dispatch VALUES (?,?,?)
                ON CONFLICT(job_id) DO UPDATE SET priority=max(priority,excluded.priority)""", (job_id, priority, time.time()))
        if key:
            self.db.execute("INSERT INTO investigation_requests VALUES (?, ?)", (key, job_id))
        return job_id, bool(created)

    def enqueue_qualified(self):
        with transaction(self.db):
            settings = self.settings()
            if not settings["enabled"] or not settings["auto"] or Operations(self.db).expired():
                return
            rows = self.db.execute(f"""
                SELECT r.job_id, r.evaluation, i.name, i.text FROM editorial_results r
                JOIN editorial_jobs j ON j.id = r.job_id JOIN editorial_inputs i ON i.id = j.input_id
                WHERE {ELIGIBLE_INPUT}
                AND NOT EXISTS (SELECT 1 FROM investigation_editorial_seen WHERE editorial_id = r.job_id)
                ORDER BY (json_extract(r.evaluation,'$.relevance_score') + json_extract(r.evaluation,'$.usefulness_score')) DESC,
                         r.job_id LIMIT 40
            """).fetchall()
            for row in rows:
                value = json.loads(row["evaluation"])
                item = automatic_candidate(row["name"], row["text"], value, settings)
                if item is not None:
                    priority = (value["relevance_score"] + value["usefulness_score"]) // 2
                    try:
                        job_id, _ = self._enqueue(item, row["job_id"], None, False, priority=priority)
                    except QueueFull:
                        continue
                    self._link_editorial(row["job_id"], job_id)
                self.db.execute("INSERT INTO investigation_editorial_seen VALUES (?)", (row["job_id"],))

    def take(self, provider: str) -> ResearchJob | None:
        with transaction(self.db):
            settings = self.settings()
            now = time.time()
            if not settings["enabled"] or Operations(self.db).expired() or self.db.execute("""
                SELECT 1 FROM investigation_holds WHERE provider = ? AND until_at > ?
            """, (provider, now)).fetchone():
                return None
            start = utc_start(now)
            if settings["call_budget"] and self.db.execute("""
                SELECT count(*) FROM investigation_attempts WHERE started_at >= ? AND started_at < ?
            """, (start, start + 86_400)).fetchone()[0] >= settings["call_budget"]:
                return None
            while True:
                row = self.db.execute(f"""
                SELECT j.id, j.attempts, j.depth, j.candidate FROM investigation_jobs j
                LEFT JOIN investigation_dispatch d ON d.job_id=j.id
                WHERE state = 'queued' AND ready_at <= ? AND {ELIGIBLE_INVESTIGATION}
                ORDER BY CASE WHEN coalesce(d.enqueued_at, 0) < ? THEN 102 ELSE d.priority END DESC,
                    j.ready_at, j.id LIMIT 1
            """, (now, now - 86_400)).fetchone()
                if not row:
                    return None
                try:
                    candidate = read_candidate(json.loads(row["candidate"]))
                except (ValueError, ScoutError):
                    self.db.execute("UPDATE investigation_jobs SET state = 'failed', error = 'invalid_candidate' WHERE id = ?",
                                    (row["id"],))
                else:
                    break
            depth = min(row["depth"], settings["max_depth"])
            self.db.execute("UPDATE investigation_jobs SET state = 'running', attempts = attempts + 1, depth = ? WHERE id = ?",
                            (depth, row["id"]))
            attempt = self.db.execute("""
                INSERT INTO investigation_attempts (job_id, provider, started_at) VALUES (?, ?, ?)
            """, (row["id"], provider, now)).lastrowid
            return ResearchJob(row["id"], attempt, row["attempts"] + 1, depth, candidate)

    def authorized(self, job_id):
        return self.db.execute(f"SELECT 1 FROM investigation_jobs j WHERE j.id=? AND {ELIGIBLE_INVESTIGATION}", (job_id,)).fetchone() is not None

    def candidate_url_permitted(self, job, url, reviewed):
        if not self.authorized(job.id):
            raise ResearchFailure("provider_deferred")
        row = self.db.execute("""SELECT j.provenance,e.input_id FROM investigation_jobs j
            LEFT JOIN editorial_jobs e ON e.id=j.editorial_id WHERE j.id=?""", (job.id,)).fetchone()
        return (row["provenance"] == "independent_fixture" or url in reviewed or self.progress.approval(job.id, url)
                or not any(item.url == url for item in job.candidate.sources)
                or (row["provenance"] == "authorized_feed" and FeedStore(self.db).evidence_permitted(row["input_id"], url)))

    def reserve_fetch(self, job: ResearchJob) -> bool:
        with transaction(self.db):
            budget = self.settings()["request_budget"]
            used = self.db.execute("SELECT count(*) FROM investigation_fetches WHERE started_at >= ?", (self.utc_day(),)).fetchone()[0]
            if budget and used >= budget:
                return False
            self.db.execute("INSERT INTO investigation_fetches (attempt_id, started_at) VALUES (?, ?)",
                            (job.attempt_id, time.time()))
            return True

    def cached(self, provider: str, url: str) -> ResearchDocument | None:
        row = self.db.execute("""
            SELECT document FROM investigation_cache WHERE provider = ? AND url = ? AND expires_at > ?
        """, (provider, url, time.time())).fetchone()
        return ResearchDocument(**json.loads(row[0])) if row else None

    def cache(self, provider: str, url: str, document: ResearchDocument):
        now = time.time()
        with self.db:
            self.db.execute("DELETE FROM investigation_cache WHERE expires_at <= ?", (now,))
            self.db.execute("""
                INSERT INTO investigation_cache (provider, url, document, expires_at) VALUES (?, ?, ?, ?)
                ON CONFLICT (provider, url) DO UPDATE SET document = excluded.document, expires_at = excluded.expires_at
            """, (provider, url, json.dumps(asdict(document)), now + self.settings()["ttl_seconds"]))

    def lookup_progress(self, job: ResearchJob, provider: str, url: str):
        row = self.db.execute("""
            SELECT document FROM investigation_progress WHERE job_id = ? AND provider = ? AND url = ?
        """, (job.id, provider, url)).fetchone()
        if row is None:
            return False, None
        return True, ResearchDocument(**json.loads(row[0])) if row[0] is not None else None

    def save_progress(self, job: ResearchJob, provider: str, url: str, document: ResearchDocument | None):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO investigation_progress VALUES (?, ?, ?, ?)", (
                job.id, provider, url, json.dumps(asdict(document)) if document is not None else None,
            ))

    def complete(self, job: ResearchJob, report: dict, duration_ms: int):
        with transaction(self.db):
            if not self._finish(job, duration_ms, None):
                return
            missing = []
            for claim in report["claims"]:
                if claim["status"] == "supported" and not self._has_validated_support(job.id, claim):
                    claim.update(status="unverified", reason="No validated passage establishes this claim.",
                                 independent_corroboration=False)
                    missing.append(f"What evidence can resolve this claim? {claim['text']}")
            if missing:
                report["incomplete"] = True
                report["questions"] = list(dict.fromkeys([*report.get("questions", []), *missing]))
                if report.get("next_action") != "review_contradiction":
                    report["next_action"] = "seek_evidence"
                if not any(claim["status"] == "supported" for claim in report["claims"]):
                    report["practical_value"] = "No practical capability was confirmed by the reviewed material."
            report["verified_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            origin = self.db.execute("""SELECT p.permalink FROM investigation_jobs j
                JOIN editorial_jobs e ON e.id=j.editorial_id JOIN telegram_ai_posts t ON t.input_id=e.input_id
                JOIN telegram_posts p USING(channel_id,message_id) WHERE j.id=?""", (job.id,)).fetchone()
            if origin:
                report["original_source"] = origin["permalink"]
            self.db.execute("INSERT INTO investigation_reports VALUES (?, ?)", (job.id, json.dumps(report)))
            for claim in report["claims"]:
                claim_id = self.db.execute("""
                    INSERT INTO investigation_claims (job_id, text, status, reason) VALUES (?, ?, ?, ?)
                """, (job.id, claim["text"], claim["status"], claim["reason"])).lastrowid
                self.db.executemany("""
                    INSERT INTO investigation_evidence (claim_id, url, kind, checked_at, observation)
                    VALUES (?, ?, ?, ?, ?)
                """, [(claim_id, e["url"], e["kind"], e["checked_at"], json.dumps(e)) for e in claim["evidence"]])
            self.db.execute("UPDATE investigation_jobs SET state = 'done', checked_at = ?, error = NULL WHERE id = ?",
                            (time.time(), job.id))
            self.db.execute("DELETE FROM investigation_progress WHERE job_id = ?", (job.id,))
            self._recommend(job.id, report)

    def _has_validated_support(self, job_id, claim):
        if claim.get("evidence_needed"):
            return False
        for item in claim["evidence"]:
            if (item.get("kind") not in ("official", "independent") or item.get("relation") != "support"
                    or item.get("current") is not True):
                continue
            if item.get("method") != "ai_document_review":
                if item.get("approved_match_rule") is True:
                    return True
                continue
            passage_id = item.get("passage_id")
            if (item.get("direct_claim_match") is True and item.get("quality") == "factual"
                    and type(passage_id) is int and passage_id > 0
                    and type(item.get("evidence_id")) is int and self.db.execute("""
                        SELECT 1 FROM research_material WHERE id = ? AND job_id = ? AND url = ?
                    """, (item["evidence_id"], job_id, item["url"])).fetchone()):
                return True
        return False

    def _recommend(self, job_id, report):
        claims = report["claims"]
        if any(claim["status"] == "contradicted" for claim in claims) or not any(
            claim["status"] == "supported" and self._has_validated_support(job_id, claim) for claim in claims
        ):
            return
        row = self.db.execute(f"""SELECT i.id,i.name,i.text,r.evaluation FROM investigation_jobs t
            JOIN editorial_results r ON r.job_id=t.editorial_id JOIN editorial_jobs j ON j.id=r.job_id
            JOIN editorial_inputs i ON i.id=j.input_id WHERE t.id=? AND {ELIGIBLE_INPUT}""", (job_id,)).fetchone()
        if row and automatic_candidate(row["name"], row["text"], json.loads(row["evaluation"]), self.settings()):
            Recommendations(self.db).enqueue(row["id"], job_id)

    def _finish(self, job: ResearchJob, duration_ms: int, error: str | None):
        return self.db.execute("""
            UPDATE investigation_attempts SET duration_ms = ?, error = ?
            WHERE id = ? AND duration_ms IS NULL
        """, (duration_ms, error, job.attempt_id)).rowcount

    def fail(self, job: ResearchJob, provider: str, error: str, duration_ms: int, retry_at=None):
        defer = error in ("budget", "limit", "provider_deferred")
        retry = defer or (error in ("timeout", "network", "interrupted") and job.attempts < MAX_ATTEMPTS)
        with transaction(self.db):
            if not self._finish(job, duration_ms, error):
                return
            now = time.time()
            ready = now + 20 * 2**(job.attempts - 1) if retry else now
            if error == "budget":
                ready = self.utc_day() + 86_400
            if error == "provider_deferred":
                ready = now + 15
                self.progress.pause(job.id, now)
            if error == "limit":
                ready = max(now + 60, retry_at) if retry_at is not None else now + 3600
                self.db.execute("""
                    INSERT INTO investigation_holds VALUES (?, ?)
                    ON CONFLICT (provider) DO UPDATE SET until_at = max(until_at, excluded.until_at)
                """, (provider, ready))
            self.db.execute("""
                UPDATE investigation_jobs SET state = ?, ready_at = ?, error = ?, attempts = attempts - ?
                WHERE id = ?
            """, ("queued" if retry else "failed", ready, error, int(defer), job.id))
            if not retry:
                self.db.execute("DELETE FROM investigation_progress WHERE job_id = ?", (job.id,))

    def recover(self):
        with transaction(self.db):
            self.db.execute("DELETE FROM investigation_cache WHERE expires_at <= ?", (time.time(),))
            self.db.execute("""
                UPDATE investigation_attempts SET duration_ms = max(0, CAST((? - started_at) * 1000 AS INTEGER)),
                    error = 'interrupted' WHERE duration_ms IS NULL
            """, (time.time(),))
            self.db.execute("UPDATE research_events SET duration_ms = 0, error = 'interrupted' WHERE duration_ms IS NULL")
            self.db.execute("""
                UPDATE investigation_jobs SET state = CASE WHEN attempts >= ? THEN 'failed' ELSE 'queued' END,
                    ready_at = 0, error = 'interrupted' WHERE state = 'running'
            """, (MAX_ATTEMPTS,))
            self.db.execute("""
                DELETE FROM investigation_progress
                WHERE job_id IN (SELECT id FROM investigation_jobs WHERE state = 'failed')
            """)

    def retry(self, job_id: int) -> bool:
        with transaction(self.db):
            if not self.db.execute("SELECT 1 FROM investigation_jobs WHERE id=? AND state='failed'", (job_id,)).fetchone():
                return False
            Operations(self.db).require_room("research")
            return bool(self.db.execute("""
                UPDATE investigation_jobs SET state = 'queued', attempts = 0, ready_at = 0, error = NULL
                WHERE id = ? AND state = 'failed' AND NOT EXISTS (
                    SELECT 1 FROM investigation_jobs AS other
                    WHERE other.digest = investigation_jobs.digest AND other.state IN ('queued', 'running')
                )
            """, (job_id,)).rowcount)

    def on_hold(self, provider: str) -> bool:
        confirm = provider == CODEX_RESEARCH_HOLD and Operations(self.db).settings()["auto_recover"]
        return self.db.execute("SELECT 1 FROM investigation_holds WHERE provider = ? AND (until_at > ? OR ?)",
                               (provider, time.time(), confirm)).fetchone() is not None

    def hold(self, provider: str, retry_at=None):
        now = time.time()
        ready = max(now + 60, retry_at) if retry_at is not None else now + 3600
        with self.db:
            self.db.execute("""INSERT INTO investigation_holds VALUES (?, ?)
                ON CONFLICT (provider) DO UPDATE SET until_at = max(until_at, excluded.until_at)""", (provider, ready))

    def decision(self, job_id: int, user_id: int, action: str, feedback: str | None = None):
        EditorialMemory(self.db).record_feedback("investigation", job_id, user_id, action, feedback)
