"""Shared queue controls and UTC operational counts."""

import time
from contextlib import contextmanager
from datetime import UTC, date, datetime, time as midnight

from .local import ScoutError
from .source_permissions import ELIGIBLE_INPUT, ELIGIBLE_INVESTIGATION

CODEX_RESEARCH_HOLD = "research-analysis-codex"

OPERATIONS_SCHEMA = """
CREATE TABLE IF NOT EXISTS operation_limits (
    id INTEGER PRIMARY KEY CHECK (id=1),
    editorial_queue INTEGER NOT NULL DEFAULT 0,
    research_queue INTEGER NOT NULL DEFAULT 0,
    deadline REAL,
    auto_recover INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO operation_limits(id) VALUES (1);
CREATE TABLE IF NOT EXISTS collection_days (
    day TEXT PRIMARY KEY,
    posts INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS count_collected_post AFTER INSERT ON telegram_posts BEGIN
    INSERT INTO collection_days VALUES(date('now'),1) ON CONFLICT(day) DO UPDATE SET posts=posts+1;
END;
CREATE TABLE IF NOT EXISTS collection_error_days (
    day TEXT PRIMARY KEY,
    failures INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS count_collection_error AFTER INSERT ON telegram_errors BEGIN
    INSERT INTO collection_error_days VALUES(date('now'),1) ON CONFLICT(day) DO UPDATE SET failures=failures+1;
END;
CREATE TABLE IF NOT EXISTS editorial_filter_days (
    day TEXT PRIMARY KEY,
    posts INTEGER NOT NULL
);
CREATE TRIGGER IF NOT EXISTS count_editorial_filter AFTER UPDATE OF state ON editorial_jobs
WHEN NEW.state='filtered' AND OLD.state<>'filtered' BEGIN
    INSERT INTO editorial_filter_days VALUES(date('now'),1) ON CONFLICT(day) DO UPDATE SET posts=posts+1;
END;
CREATE TABLE IF NOT EXISTS investigation_dispatch (
    job_id INTEGER PRIMARY KEY REFERENCES investigation_jobs(id),
    priority INTEGER NOT NULL,
    enqueued_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS shared_limits (
    id INTEGER PRIMARY KEY CHECK (id=1), admissions INTEGER NOT NULL DEFAULT 200, codex_calls INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO shared_limits(id, admissions) VALUES (1, 200);
CREATE TABLE IF NOT EXISTS codex_calls (
    id INTEGER PRIMARY KEY, started_at REAL NOT NULL, finished_at REAL, outcome TEXT
);
CREATE INDEX IF NOT EXISTS codex_calls_day ON codex_calls(started_at);
CREATE TABLE IF NOT EXISTS codex_suspension (
    id INTEGER PRIMARY KEY CHECK (id=1), since REAL NOT NULL
);
"""


class QueueFull(ScoutError):
    pass


def utc_start(now):
    return int(now // 86_400) * 86_400


class Operations:
    def __init__(self, db):
        self.db = db

    def settings(self):
        return dict(self.db.execute("""
            SELECT editorial_queue, research_queue, deadline, auto_recover, admissions, codex_calls,
                   investigation_settings.call_budget AS investigations
            FROM operation_limits CROSS JOIN shared_limits CROSS JOIN investigation_settings
        """).fetchone())

    def configure(self, *, editorial_queue=None, research_queue=None, deadline=None, clear_deadline=False,
                  auto_recover=None, admissions=None, codex_calls=None, investigations=None):
        limits = (editorial_queue, research_queue, admissions, codex_calls, investigations)
        if any(value is not None and not 0 <= value <= 10_000 for value in limits):
            raise ScoutError("Limits must be between 0 and 10,000. Zero removes the limit.")
        with self.db:
            self.db.execute("""UPDATE operation_limits SET editorial_queue=coalesce(?,editorial_queue),
                research_queue=coalesce(?,research_queue), deadline=CASE WHEN ? THEN NULL ELSE coalesce(?,deadline) END,
                auto_recover=coalesce(?,auto_recover)""", (editorial_queue, research_queue, clear_deadline, deadline, auto_recover))
            self.db.execute("UPDATE shared_limits SET admissions=coalesce(?,admissions), codex_calls=coalesce(?,codex_calls)",
                            (admissions, codex_calls))
            if investigations is not None:
                self.db.execute("UPDATE investigation_settings SET call_budget=? WHERE id=1", (investigations,))

    def expired(self):
        deadline = self.db.execute("SELECT deadline FROM operation_limits").fetchone()[0]
        return deadline is not None and time.time() >= deadline

    def queue_count(self, queue):
        # Ineligible queued work stays available for historical review but must
        # not occupy a slot that a currently authorized source could use.
        queries = {
            "editorial": f"""SELECT count(*) FROM editorial_jobs j JOIN editorial_inputs i ON i.id=j.input_id
                WHERE j.state IN ('queued','running')
                AND (j.state='running' OR {ELIGIBLE_INPUT})""",
            "research": f"""SELECT count(*) FROM investigation_jobs j WHERE j.state IN ('queued','running')
                AND (j.state='running' OR {ELIGIBLE_INVESTIGATION})""",
        }
        return self.db.execute(queries[queue]).fetchone()[0]

    def blocked_queue_count(self, queue):
        table = {"editorial": "editorial_jobs", "research": "investigation_jobs"}[queue]
        total = self.db.execute(f"SELECT count(*) FROM {table} WHERE state IN ('queued','running')").fetchone()[0]
        return total - self.queue_count(queue)

    def require_room(self, queue):
        limit = self.settings()[queue + "_queue"]
        if limit and self.queue_count(queue) >= limit:
            raise QueueFull(f"The {queue} queue is full. Retry when existing jobs finish.")

    def require_admission(self, now):
        self.require_room("editorial")
        limit = self.settings()["admissions"]
        start = utc_start(now)
        if limit and self.db.execute("SELECT count(*) FROM editorial_jobs WHERE enqueued_at>=? AND enqueued_at<?",
                                     (start, start + 86_400)).fetchone()[0] >= limit:
            raise QueueFull("The daily candidate admission limit is full. Retry after midnight UTC.")

    def daily(self, day: date):
        start = datetime.combine(day, midnight.min, UTC).timestamp()
        bounds = (start, start + 86_400)

        def count(query, args=bounds):
            row = self.db.execute(query, args).fetchone()
            return row[0] if row else 0

        def groups(query):
            return dict(self.db.execute(query, bounds))

        def ev_usage(table):
            selector = "AND kind='ai'" if table == "research_events" else ""
            return dict(self.db.execute(f"""SELECT count(*) AS calls, coalesce(sum(input_tokens),0) AS input_tokens,
                coalesce(sum(output_tokens),0) AS output_tokens, coalesce(sum(cached_input_tokens),0) AS cached_input_tokens,
                coalesce(sum(CASE WHEN input_tokens IS NULL OR output_tokens IS NULL THEN 1 ELSE 0 END),0) AS unmetered,
                coalesce(sum(duration_ms),0) AS duration_ms FROM {table}
                WHERE started_at>=? AND started_at<? AND error IS NOT 'deferred' {selector}""", bounds).fetchone())

        return {
            "day_utc": day.isoformat(),
            "collected_posts": count("SELECT posts FROM collection_days WHERE day=?", (day.isoformat(),)),
            "feed_items_collected": count("SELECT count(*) FROM feed_occurrences WHERE collected_at>=? AND collected_at<?"),
            "collection_error_events": count("SELECT failures FROM collection_error_days WHERE day=?", (day.isoformat(),)),
            "admitted": count("SELECT count(*) FROM editorial_jobs WHERE enqueued_at>=? AND enqueued_at<?"),
            "prefiltered": count("SELECT posts FROM editorial_filter_days WHERE day=?", (day.isoformat(),)),
            "editorial_actions": groups("""SELECT json_extract(evaluation,'$.next_action'),count(*)
                FROM editorial_results WHERE completed_at>=? AND completed_at<? GROUP BY 1"""),
            "investigations_completed": count("""SELECT count(*) FROM investigation_jobs
                WHERE state='done' AND checked_at>=? AND checked_at<?"""),
            "recommendations_queued": count("SELECT count(*) FROM recommendation_outbox WHERE created_at>=? AND created_at<?"),
            "recommendation_delivery": groups("SELECT status,count(*) FROM recommendation_outbox WHERE finished_at>=? AND finished_at<? GROUP BY 1"),
            "feedback": groups("SELECT action,count(*) FROM memory_feedback WHERE decided_at>=? AND decided_at<? GROUP BY 1"),
            "editorial_usage": ev_usage("editorial_calls"), "research_usage": ev_usage("research_events"),
            "editorial_provider_calls": groups("SELECT provider,count(*) FROM editorial_calls WHERE started_at>=? AND started_at<? AND error IS NOT 'deferred' GROUP BY 1"),
            "shared_codex_calls": count("SELECT count(*) FROM codex_calls WHERE started_at>=? AND started_at<?"),
            "public_requests": count("SELECT count(*) FROM investigation_fetches WHERE started_at>=? AND started_at<?"),
            "native_search_events": count("""SELECT coalesce(sum(n.completed_events),0) FROM research_native_searches n
                JOIN research_events e ON e.id=n.event_id WHERE e.started_at>=? AND e.started_at<?"""),
            "editorial_call_errors": groups("SELECT error,count(*) FROM editorial_calls WHERE started_at>=? AND started_at<? AND error IS NOT NULL GROUP BY 1"),
            "research_attempt_errors": groups("SELECT error,count(*) FROM investigation_attempts WHERE started_at>=? AND started_at<? AND error IS NOT NULL GROUP BY 1"),
            "research_step_errors": groups("SELECT error,count(*) FROM research_events WHERE started_at>=? AND started_at<? AND error IS NOT NULL GROUP BY 1"),
        }


@contextmanager
def scheduled_activity(db):
    """Record scheduled runs and their stage without retaining source content."""
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS scheduled_activity (
            id INTEGER PRIMARY KEY, started REAL NOT NULL, finished REAL, stage TEXT NOT NULL
        )""")
        now = time.time()
        db.execute("UPDATE scheduled_activity SET finished=?,stage='interrupted' WHERE finished IS NULL", (now,))
        db.execute("DELETE FROM scheduled_activity WHERE started<?", (now - 7 * 86400,))
        run = db.execute("INSERT INTO scheduled_activity(started,stage) VALUES (?,'collecting')", (now,)).lastrowid

    def stage(value, *, finished=False):
        with db:
            db.execute("UPDATE scheduled_activity SET stage=?,finished=? WHERE id=?",
                       (value, time.time() if finished else None, run))
    try:
        yield stage
    except BaseException:
        stage("interrupted", finished=True)
        raise
    finally:
        with db:
            db.execute("UPDATE scheduled_activity SET stage='completed',finished=? WHERE id=? AND finished IS NULL",
                       (time.time(), run))


def recent_runs(db, limit=6):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='scheduled_activity'").fetchone():
        return []
    return db.execute("SELECT * FROM scheduled_activity ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
