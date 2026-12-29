"""Persistent editorial intake, rules, attempts, and evaluation results."""

import hashlib
import json
import time
from dataclasses import asdict, dataclass, replace

from .control import transaction
from .editorial_memory import EditorialMemory
from .editorial_profiles import EditorialProfiles
from .local import ScoutError
from .operations import Operations
from .providers import DEFAULT_RULES, MAX_INPUT, MAX_RULE, EvaluationInput, ProviderError, ProviderResult, Rules, Usage
from .research import read_candidate
from .source_permissions import ELIGIBLE_INPUT
from .x_intake import X_EDITORIAL_TEXT, X_EXPIRY

MAX_ATTEMPTS = 3
MAX_BATCH_BYTES = 48_000

EDITORIAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS editorial_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 0,
    provider_state TEXT NOT NULL DEFAULT 'stopped',
    heartbeat REAL,
    call_budget INTEGER NOT NULL DEFAULT 0,
    token_budget INTEGER NOT NULL DEFAULT 0,
    exclusions TEXT NOT NULL DEFAULT '[]'
);
INSERT OR IGNORE INTO editorial_settings (id) VALUES (1);
CREATE TABLE IF NOT EXISTS editorial_rules (
    version INTEGER PRIMARY KEY,
    priorities TEXT NOT NULL,
    depriorities TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS editorial_inputs (
    id INTEGER PRIMARY KEY,
    digest TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    provenance TEXT NOT NULL CHECK (provenance IN ('independent_fixture','authorized_feed','authorized_telegram','authorized_x'))
);
CREATE TABLE IF NOT EXISTS editorial_jobs (
    id INTEGER PRIMARY KEY,
    input_id INTEGER NOT NULL REFERENCES editorial_inputs(id),
    rule_version INTEGER NOT NULL REFERENCES editorial_rules(version),
    state TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    ready_at REAL NOT NULL DEFAULT 0,
    enqueued_at REAL NOT NULL DEFAULT 0,
    error TEXT,
    UNIQUE (input_id, rule_version)
);
CREATE INDEX IF NOT EXISTS editorial_ready_jobs ON editorial_jobs (ready_at, id) WHERE state = 'queued';
CREATE TABLE IF NOT EXISTS editorial_calls (
    id INTEGER PRIMARY KEY,
    provider TEXT NOT NULL,
    started_at REAL NOT NULL,
    item_count INTEGER NOT NULL,
    duration_ms INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_input_tokens INTEGER,
    error TEXT,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS editorial_call_day ON editorial_calls (started_at);
CREATE TABLE IF NOT EXISTS editorial_attempts (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES editorial_jobs(id),
    provider TEXT NOT NULL,
    started_at REAL NOT NULL,
    duration_ms INTEGER,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_input_tokens INTEGER,
    error TEXT,
    finished_at REAL,
    call_id INTEGER REFERENCES editorial_calls(id)
);
CREATE TABLE IF NOT EXISTS editorial_results (
    job_id INTEGER PRIMARY KEY REFERENCES editorial_jobs(id),
    evaluation TEXT NOT NULL,
    attempt_id INTEGER NOT NULL REFERENCES editorial_attempts(id),
    completed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS editorial_provider_holds (
    provider TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES editorial_jobs(id),
    generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS candidate_drafts (
    id INTEGER PRIMARY KEY,
    digest TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    submitted_by INTEGER,
    submitted_at REAL,
    job_id INTEGER REFERENCES editorial_jobs(id)
);
CREATE TABLE IF NOT EXISTS candidate_review (
    id INTEGER PRIMARY KEY,
    job_id INTEGER NOT NULL REFERENCES editorial_jobs(id),
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('approve', 'reject', 'hands_on')),
    feedback TEXT,
    decided_at REAL NOT NULL
);
"""


@dataclass(frozen=True)
class Work:
    id: int
    attempt_id: int
    attempt: int
    provider: str
    payload: EvaluationInput
    call_id: int
    prior_error: str | None = None


class EditorialStore:
    def __init__(self, db):
        self.db = db
        self.memory = EditorialMemory(db)
        self.profiles = EditorialProfiles(db)

    def initialize_rules(self):
        with transaction(self.db):
            upgrades = {
                "editorial_settings": {
                    "call_budget": "INTEGER NOT NULL DEFAULT 0",
                    "token_budget": "INTEGER NOT NULL DEFAULT 0",
                    "exclusions": "TEXT NOT NULL DEFAULT '[]'",
                },
                "editorial_jobs": {"enqueued_at": "REAL NOT NULL DEFAULT 0"},
                "editorial_attempts": {"call_id": "INTEGER REFERENCES editorial_calls(id)"},
                "editorial_provider_holds": {"generation": "INTEGER NOT NULL DEFAULT 0"},
            }
            for table, additions in upgrades.items():
                columns = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
                for column, definition in additions.items():
                    if column not in columns:
                        self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            legacy = self.db.execute("""
                SELECT id, provider, started_at, duration_ms, input_tokens, output_tokens,
                    cached_input_tokens, error, finished_at FROM editorial_attempts WHERE call_id IS NULL
            """).fetchall()
            for attempt in legacy:
                call_id = self.db.execute("""
                    INSERT INTO editorial_calls (item_count, provider, started_at, duration_ms, input_tokens,
                        output_tokens, cached_input_tokens, error, finished_at) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                """, tuple(attempt)[1:]).lastrowid
                self.db.execute("UPDATE editorial_attempts SET call_id = ? WHERE id = ?", (call_id, attempt["id"]))
            self.db.execute("INSERT OR IGNORE INTO editorial_rules VALUES (?, ?, ?)", (
                DEFAULT_RULES.version, DEFAULT_RULES.priorities, DEFAULT_RULES.depriorities
            ))

    def rules(self) -> Rules:
        return Rules(*self.db.execute("SELECT * FROM editorial_rules WHERE version = ?", (self.profiles.active(),)).fetchone())

    def update_rule(self, field: str, value: str) -> int:
        value = value.strip()
        if field not in ("priorities", "depriorities") or not 1 <= len(value) <= MAX_RULE or "\x00" in value:
            raise ScoutError(f"Provide 1–{MAX_RULE} characters for priorities or depriorities.")
        with transaction(self.db):
            current = self.rules()
            if getattr(current, field) == value:
                return current.version
            return self.profiles.new_version(value if field == "priorities" else current.priorities,
                                             value if field == "depriorities" else current.depriorities,
                                             "manual_edit", current.version)

    def admit_fixture(self, name: str, text: str) -> tuple[int, bool]:
        text = text.strip()
        if not text:
            raise ScoutError("Empty synthetic fixture. No AI work was queued.")
        if len(text) > MAX_INPUT or "\x00" in text:
            raise ScoutError(f"Provide a plain-text fixture with 1–{MAX_INPUT} characters.")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        with transaction(self.db):
            return self._admit_fixture(name, text, digest)

    def _admit_fixture(self, name, text, digest, provenance="independent_fixture"):
        self.db.execute("""
                INSERT INTO editorial_inputs (digest, name, text, provenance) VALUES (?, ?, ?, ?)
                ON CONFLICT (digest) DO NOTHING
            """, (digest, name[:120], text, provenance))
        input_id = self.db.execute("SELECT id FROM editorial_inputs WHERE digest = ?", (digest,)).fetchone()[0]
        version = self.rules().version
        existing = self.db.execute("SELECT id FROM editorial_jobs WHERE input_id=? AND rule_version=?", (input_id, version)).fetchone()
        if existing:
            return existing[0], False
        now = time.time()
        Operations(self.db).require_admission(now)
        created = self.db.execute("""
                INSERT INTO editorial_jobs (input_id, rule_version, enqueued_at) VALUES (?, ?, ?)
                ON CONFLICT (input_id, rule_version) DO NOTHING
            """, (input_id, version, now)).rowcount
        job_id = self.db.execute("""
                SELECT id FROM editorial_jobs WHERE input_id = ? AND rule_version = ?
            """, (input_id, version)).fetchone()[0]
        return job_id, bool(created)

    def stage_candidate(self, payload):
        candidate = read_candidate(payload)
        text = json.dumps(asdict(candidate), ensure_ascii=False, sort_keys=True)
        if len(text) > MAX_INPUT:
            raise ScoutError("The candidate exceeds the editorial input limit.")
        digest = hashlib.sha256(text.encode()).hexdigest()
        with transaction(self.db):
            self.db.execute("INSERT OR IGNORE INTO candidate_drafts (digest, name, text, created_at) VALUES (?, ?, ?, ?)",
                            (digest, candidate.name, text, time.time()))
            return self.db.execute("SELECT id FROM candidate_drafts WHERE digest = ?", (digest,)).fetchone()[0]

    def submit_candidate(self, draft_id, user_id):
        with transaction(self.db):
            row = self.db.execute("SELECT * FROM candidate_drafts WHERE id = ?", (draft_id,)).fetchone()
            if not row:
                raise ScoutError("Stage an independently authored draft locally, then submit its ID here.")
            if row["job_id"] is not None:
                return row["job_id"], False
            job, created = self._admit_fixture(row["name"], row["text"], row["digest"])
            self.db.execute("UPDATE candidate_drafts SET submitted_by = ?, submitted_at = ?, job_id = ? WHERE id = ?",
                            (user_id, time.time(), job, draft_id))
            return job, created

    def candidate_review(self, job_id):
        row = self.db.execute("""SELECT j.id, j.state, j.rule_version, j.error, i.name, i.text, r.evaluation
            FROM editorial_jobs j JOIN editorial_inputs i ON i.id = j.input_id
            LEFT JOIN editorial_results r ON r.job_id = j.id WHERE j.id = ?""", (job_id,)).fetchone()
        if row is None:
            raise ScoutError("This editorial candidate is unavailable.")
        data = dict(row)
        data["evaluation"] = json.loads(data["evaluation"]) if data["evaluation"] else {}
        recent = self.memory.decisions("candidate", job_id, 1)
        data["decision"] = recent[0]["action"] if recent else None
        return data

    def review_candidate(self, job_id, user_id, action, feedback=None):
        self.memory.record_feedback("candidate", job_id, user_id, action, feedback)

    def status(self) -> dict:
        data = dict(self.db.execute("""
            SELECT enabled, provider_state, heartbeat,
                (SELECT count(*) FROM editorial_jobs WHERE state = 'queued') AS queued,
                (SELECT count(*) FROM editorial_jobs WHERE state = 'running') AS running,
                (SELECT count(*) FROM editorial_jobs WHERE state = 'failed') AS failed,
                (SELECT count(*) FROM editorial_jobs WHERE state = 'filtered') AS filtered,
                (SELECT count(*) FROM editorial_results) AS completed,
                (SELECT active_profile FROM memory_settings WHERE id = 1) AS rule_version
            FROM editorial_settings WHERE id = 1
        """).fetchone())
        if data["heartbeat"] is not None and time.time() - data["heartbeat"] > 30:
            data["provider_state"] = "stopped"
        return data

    def set_enabled(self, enabled: bool):
        with self.db:
            self.db.execute("UPDATE editorial_settings SET enabled = ? WHERE id = 1", (enabled,))

    def set_budgets(self, calls: int | None, tokens: int | None):
        with self.db:
            self.db.execute("""
                UPDATE editorial_settings SET call_budget = coalesce(?, call_budget),
                    token_budget = coalesce(?, token_budget) WHERE id = 1
            """, (calls, tokens))

    def set_exclusions(self, literals: list[str]):
        normalized = list(dict.fromkeys(value.strip().casefold() for value in literals if value.strip()))
        if len(normalized) > 30 or any(len(value) > 200 or "\x00" in value for value in normalized):
            raise ScoutError("Use at most 30 exclusion literals with 1–200 characters each.")
        with self.db:
            self.db.execute("UPDATE editorial_settings SET exclusions = ? WHERE id = 1", (json.dumps(normalized),))

    def exclusions(self) -> list[str]:
        return json.loads(self.db.execute("SELECT exclusions FROM editorial_settings WHERE id = 1").fetchone()[0])

    def usage_today(self) -> dict:
        midnight = int(time.time() // 86_400) * 86_400
        values = dict(self.db.execute("""
            SELECT count(*) AS calls, CAST(total(input_tokens) AS INTEGER) AS input_tokens,
                CAST(total(output_tokens) AS INTEGER) AS output_tokens,
                CAST(total(cached_input_tokens) AS INTEGER) AS cached_input_tokens,
                CAST(total(duration_ms) AS INTEGER) AS duration_ms,
                (SELECT count(*) FROM editorial_calls WHERE finished_at IS NULL) AS active_calls
            FROM editorial_calls WHERE started_at >= ? AND error IS NOT 'deferred'
        """, (midnight,)).fetchone())
        values.update(self.db.execute("""
            SELECT call_budget, token_budget,
                (SELECT count(*) FROM editorial_jobs WHERE state = 'filtered') AS filtered
            FROM editorial_settings WHERE id = 1
        """).fetchone())
        return values

    def budget_block(self) -> str | None:
        usage = self.usage_today()
        if usage["call_budget"] and usage["calls"] >= usage["call_budget"]:
            return "daily call budget"
        if usage["token_budget"]:
            if usage["input_tokens"] + usage["output_tokens"] >= usage["token_budget"]:
                return "daily token budget"
            # Reported token counts arrive after a provider finishes. Keep one outstanding call.
            if usage["active_calls"]:
                return "waiting for metered call"
        return None

    def set_state(self, state: str):
        with self.db:
            self.db.execute("UPDATE editorial_settings SET provider_state = ?, heartbeat = ? WHERE id = 1",
                            (state, time.time()))

    def failed_jobs(self, limit: int) -> list[dict]:
        return [dict(row) for row in self.db.execute("""
            SELECT id, input_id, rule_version, attempts, error FROM editorial_jobs
            WHERE state = 'failed' ORDER BY id DESC LIMIT ?
        """, (limit,))]

    def results(self, limit: int) -> list[dict]:
        return [
            {**dict(row), "evaluation": json.loads(row["evaluation"])}
            for row in self.db.execute("""
                SELECT j.id, j.input_id, j.rule_version, p.name, a.provider, a.duration_ms,
                    a.input_tokens, a.output_tokens, a.cached_input_tokens, a.call_id, r.evaluation
                FROM editorial_results r JOIN editorial_jobs j ON r.job_id = j.id
                JOIN editorial_attempts a ON a.id = r.attempt_id JOIN editorial_inputs p ON p.id = j.input_id
                ORDER BY r.completed_at DESC, r.job_id DESC LIMIT ?
            """, (limit,))
        ]

    def attempts(self, limit: int) -> list[dict]:
        return [dict(row) for row in self.db.execute("""
            SELECT job_id, provider, duration_ms, input_tokens, output_tokens, cached_input_tokens, error, call_id
            FROM editorial_attempts ORDER BY id DESC LIMIT ?
        """, (limit,))]

    def calls(self, limit: int) -> list[dict]:
        return [dict(row) for row in self.db.execute("""
            SELECT id, provider, item_count, duration_ms, input_tokens, output_tokens, cached_input_tokens, error
            FROM editorial_calls ORDER BY id DESC LIMIT ?
        """, (limit,))]

    def retry(self, job_id: int) -> bool:
        with transaction(self.db):
            if not self.db.execute("SELECT 1 FROM editorial_jobs WHERE id=? AND state='failed'", (job_id,)).fetchone():
                return False
            Operations(self.db).require_room("editorial")
            changed = self.db.execute("""
                UPDATE editorial_jobs SET state = 'queued', attempts = 0, ready_at = 0, error = NULL
                WHERE id = ? AND state = 'failed'
            """, (job_id,)).rowcount
            if changed:
                self.db.execute("DELETE FROM editorial_provider_holds WHERE job_id = ?", (job_id,))
            return bool(changed)

    def provider_hold(self, provider: str) -> str | None:
        row = self.db.execute("SELECT reason FROM editorial_provider_holds WHERE provider = ?", (provider,)).fetchone()
        return row[0] if row else None

    def limit_generation(self, provider: str) -> int | None:
        row = self.db.execute("""
            SELECT generation FROM editorial_provider_holds WHERE provider = ? AND reason = 'limit'
        """, (provider,)).fetchone()
        return row[0] if row else None

    def resume_limit(self, provider: str, generation: int | None = None) -> bool:
        with self.db:
            return bool(self.db.execute("""
                DELETE FROM editorial_provider_holds WHERE provider = ? AND reason = 'limit'
                AND (? IS NULL OR generation = ?)
            """, (provider, generation, generation)).rowcount)

    def claim(self, provider: str) -> Work | None:
        batch = self.claim_batch(provider, 1, 0, flush=True)
        return batch[0] if batch else None

    def claim_batch(self, provider: str, size: int, max_wait: float, *, flush=False) -> tuple[Work, ...]:
        with transaction(self.db):
            enabled = self.db.execute("SELECT enabled FROM editorial_settings WHERE id = 1").fetchone()[0]
            if not enabled or Operations(self.db).expired() or self.provider_hold(provider) or self.budget_block():
                return ()
            now = time.time()
            rows, full = self._eligible_batch(size, now)
            if not rows:
                return ()
            if not flush and not full and now < rows[0]["eligible_since"] + max_wait:
                return ()
            call_id = self.db.execute("""
                INSERT INTO editorial_calls (provider, started_at, item_count) VALUES (?, ?, ?)
            """, (provider, now, len(rows))).lastrowid
            work = []
            for row in rows:
                attempt = row["attempts"] + 1
                self.db.execute("UPDATE editorial_jobs SET state = 'running', attempts = ? WHERE id = ?", (attempt, row["id"]))
                attempt_id = self.db.execute("""
                    INSERT INTO editorial_attempts (job_id, provider, started_at, call_id) VALUES (?, ?, ?, ?)
                """, (row["id"], provider, now, call_id)).lastrowid
                payload = EvaluationInput(row["text"], Rules(row["version"], row["priorities"], row["depriorities"]))
                work.append(Work(row["id"], attempt_id, attempt, provider, payload, call_id, row["error"]))
            return tuple(work)

    def _eligible_batch(self, size: int, now: float):
        rules = self.exclusions()
        while True:
            head = self.db.execute(f"""
                SELECT j.id, j.rule_version, j.error FROM editorial_jobs j
                JOIN editorial_inputs i ON i.id = j.input_id
                WHERE j.state = 'queued' AND j.ready_at <= ? AND {ELIGIBLE_INPUT}
                ORDER BY {X_EXPIRY} IS NULL,{X_EXPIRY},max(j.enqueued_at, j.ready_at), j.id LIMIT 1
            """, (now,)).fetchone()
            if head is None:
                return (), False
            # A previous timeout or malformed response gets a smaller, independent retry.
            isolated = head["error"] in ("invalid_output", "timeout")
            rows = self.db.execute(f"""
                SELECT j.id, j.attempts, j.error, {X_EDITORIAL_TEXT} AS text, r.version, r.priorities, r.depriorities,
                    max(j.enqueued_at, j.ready_at) AS eligible_since
                FROM editorial_jobs j JOIN editorial_inputs i ON i.id = j.input_id
                JOIN editorial_rules r ON r.version = j.rule_version
                WHERE j.state = 'queued' AND j.ready_at <= ? AND {ELIGIBLE_INPUT}
                AND j.rule_version = ? AND (j.id = ? OR coalesce(j.error, '') NOT IN ('invalid_output', 'timeout'))
                ORDER BY {X_EXPIRY} IS NULL,{X_EXPIRY},eligible_since, j.id LIMIT ?
            """, (now, head["rule_version"], head["id"], 1 if isolated else size)).fetchall()
            excluded = [(row["id"],) for row in rows if not row["text"].strip()
                        or any(literal in row["text"].casefold() for literal in rules)]
            if not excluded:
                byte_count = 0
                for index, row in enumerate(rows):
                    byte_count += len(row["text"].encode())
                    if byte_count > MAX_BATCH_BYTES:
                        return rows[:index], True
                return rows, isolated or len(rows) == size
            self.db.executemany("""
                UPDATE editorial_jobs SET state = 'filtered', error = 'preprocessing' WHERE id = ?
            """, excluded)

    def authorized(self, work):
        return all(self.db.execute(f"""SELECT 1 FROM editorial_jobs j JOIN editorial_inputs i ON i.id=j.input_id
            WHERE j.id=? AND {ELIGIBLE_INPUT}""", (item.id,)).fetchone() for item in work)

    def batch_payloads(self, work):
        cfg = self.memory.settings()
        if not cfg["example_limit"] or not cfg["item_budget"] or not cfg["batch_budget"]:
            return [item.payload for item in work]
        # Allocate each member a fixed share so candidates cannot consume one another's context.
        budget = min(cfg["item_budget"], cfg["batch_budget"] // len(work)) - 24
        payloads = []
        for item in work:
            row = self.db.execute("""SELECT i.id,i.name FROM editorial_inputs i
                JOIN editorial_jobs j ON j.input_id=i.id WHERE j.id=?""", (item.id,)).fetchone()
            context = self.memory.retrieve(item.payload.text, name=row["name"], exclude=f"input:{row['id']}",
                                           limit=cfg["example_limit"], budget=budget)
            payloads.append(replace(item.payload, memory=context))
        return payloads

    def complete(self, work: Work, value: ProviderResult, elapsed: int):
        self.finish_batch((work,), {work.id: value.evaluation}, {}, value.usage, elapsed)

    def fail(self, work: Work, error: ProviderError, elapsed: int):
        self.finish_batch((work,), {}, {work.id: error.code}, error.usage, elapsed, error.code)

    def finish_batch(self, work, results, errors, usage: Usage, elapsed: int, call_error=None):
        with transaction(self.db):
            saved = self.db.execute("""
                UPDATE editorial_calls SET finished_at = ?, duration_ms = ?, input_tokens = ?,
                    output_tokens = ?, cached_input_tokens = ?, error = ?
                WHERE id = ? AND finished_at IS NULL
            """, (time.time(), elapsed, usage.input_tokens, usage.output_tokens, usage.cached_input_tokens,
                  call_error, work[0].call_id)).rowcount
            if not saved:
                return
            if call_error in ("authentication", "limit", "configuration", "unsafe_output"):
                self.db.execute("""
                    INSERT INTO editorial_provider_holds (provider, reason, job_id, generation)
                    VALUES (?, ?, ?, ?) ON CONFLICT (provider) DO NOTHING
                """, (work[0].provider, call_error, work[0].id, work[0].call_id))
            for item in work:
                error = errors.get(item.id)
                self._finish_attempt(item.attempt_id, usage if len(work) == 1 else Usage(), elapsed, error)
                if item.id in results:
                    self.db.execute("INSERT INTO editorial_results VALUES (?, ?, ?, ?)", (
                        item.id, json.dumps(asdict(results[item.id])), item.attempt_id, time.time()
                    ))
                    self.db.execute("UPDATE editorial_jobs SET state = 'done', error = NULL WHERE id = ?", (item.id,))
                else:
                    self._fail_item(item, error or "invalid_output", len(work) > 1)

    def _fail_item(self, work: Work, error: str, batch: bool):
        retryable = error in ("transient", "timeout", "interrupted") or (
            error == "invalid_output" and (batch or work.prior_error == "invalid_output")
        )
        deferred = error in {"limit", "deferred"}
        retrying = deferred or (retryable and work.attempt < MAX_ATTEMPTS)
        delay = 15 if error == "deferred" else 15 * 2 ** (work.attempt - 1) if retrying and not deferred else 0
        self.db.execute("""
            UPDATE editorial_jobs SET state = ?, ready_at = ?, error = ?, attempts = ?
            WHERE id = ?
        """, ("queued" if retrying else "failed", time.time() + delay if retrying else 0,
              error, work.attempt - int(deferred), work.id))

    def recover(self):
        """Recover a former worker's claims while holding its exclusive process lock."""
        with transaction(self.db):
            now = time.time()
            self.db.execute("""
                UPDATE editorial_calls
                SET error = 'interrupted', finished_at = ?, duration_ms = max(0, CAST((? - started_at) * 1000 AS INTEGER))
                WHERE finished_at IS NULL
            """, (now, now))
            self.db.execute("""
                UPDATE editorial_attempts
                SET error = 'interrupted', finished_at = ?, duration_ms = max(0, CAST((? - started_at) * 1000 AS INTEGER))
                WHERE finished_at IS NULL
            """, (now, now))
            self.db.execute("""
                UPDATE editorial_jobs SET state = CASE WHEN attempts >= ? THEN 'failed' ELSE 'queued' END,
                    ready_at = 0, error = 'interrupted' WHERE state = 'running'
            """, (MAX_ATTEMPTS,))

    def _finish_attempt(self, attempt_id: int, usage: Usage, elapsed: int, error: str | None):
        return self.db.execute("""
            UPDATE editorial_attempts
            SET finished_at = ?, duration_ms = ?, input_tokens = ?, output_tokens = ?, cached_input_tokens = ?, error = ?
            WHERE id = ? AND finished_at IS NULL
        """, (time.time(), elapsed, usage.input_tokens, usage.output_tokens, usage.cached_input_tokens, error, attempt_id)).rowcount
