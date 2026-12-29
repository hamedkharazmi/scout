"""Opt-in delivery of completed, evidence-backed recommendations."""

import json
import time
from dataclasses import dataclass

from .control import transaction
from .bot_access import Team, TEAM_INPUT
from .source_permissions import ELIGIBLE_INPUT


RECOMMENDATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS recommendation_subscriptions (
    user_id INTEGER PRIMARY KEY REFERENCES telegram_notification_users(user_id)
);
CREATE TABLE IF NOT EXISTS recommendation_outbox (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES telegram_notification_users(user_id),
    input_id INTEGER NOT NULL REFERENCES editorial_inputs(id),
    job_id INTEGER NOT NULL REFERENCES investigation_reports(job_id),
    created_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    ready_at REAL NOT NULL DEFAULT 0,
    finished_at REAL,
    UNIQUE (user_id, input_id)
);
CREATE INDEX IF NOT EXISTS recommendation_ready ON recommendation_outbox(ready_at, id) WHERE status='pending';
"""


@dataclass(frozen=True)
class Recommendation:
    id: int
    user_id: int
    job_id: int
    name: str
    report: dict


class Recommendations:
    def __init__(self, db):
        self.db = db

    def subscribed(self, user_id):
        return (self.db.execute("SELECT 1 FROM recommendation_subscriptions WHERE user_id=?", (user_id,)).fetchone() is not None
                or (self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='bot_team'").fetchone() is not None
                    and Team(self.db).subscribed(user_id)))

    def subscribe(self, user_id, enabled):
        with transaction(self.db):
            if enabled:
                self.db.execute("INSERT OR IGNORE INTO telegram_notification_users VALUES (?)", (user_id,))
                self.db.execute("INSERT OR IGNORE INTO recommendation_subscriptions VALUES (?)", (user_id,))
            else:
                self.db.execute("DELETE FROM recommendation_subscriptions WHERE user_id=?", (user_id,))
                self.db.execute("""UPDATE recommendation_outbox SET status='skipped', finished_at=?
                    WHERE user_id=? AND status='pending'""", (time.time(), user_id))

    def counts(self, user_id):
        return dict(self.db.execute("SELECT status,count(*) FROM recommendation_outbox WHERE user_id=? GROUP BY status", (user_id,)))

    def enqueue(self, input_id, job_id):
        """Called in the report completion transaction."""
        self.db.execute("""INSERT INTO recommendation_outbox(user_id,input_id,job_id,created_at)
            SELECT user_id,?,?,? FROM recommendation_subscriptions WHERE 1
            ON CONFLICT (user_id,input_id) DO NOTHING""", (input_id, job_id, time.time()))

    def recover(self):
        with self.db:
            self.db.execute("UPDATE recommendation_outbox SET status='uncertain', finished_at=? WHERE status='sending'", (time.time(),))

    def claim(self, allowed, *, owners=None):
        with transaction(self.db):
            row = self.db.execute(f"""SELECT o.id,o.user_id,o.job_id,j.name,r.report,{ELIGIBLE_INPUT} AS eligible, ({TEAM_INPUT}) AS team_eligible
                FROM recommendation_outbox o JOIN investigation_reports r USING(job_id)
                JOIN investigation_jobs j ON j.id=o.job_id
                JOIN editorial_inputs i ON i.id=o.input_id
                WHERE o.status='pending' AND o.ready_at<=? ORDER BY o.ready_at,o.id LIMIT 1""", (time.time(),)).fetchone()
            if row is None:
                return None
            send = row["eligible"] and row["user_id"] in allowed and self.subscribed(row["user_id"])
            if owners is not None and row["user_id"] not in owners:
                send = send and row["team_eligible"] and Team(self.db).subscribed(row["user_id"])
            self.db.execute("UPDATE recommendation_outbox SET status=?, finished_at=? WHERE id=?",
                            ("sending" if send else "skipped", None if send else time.time(), row["id"]))
            if send:
                return Recommendation(*tuple(row)[:4], json.loads(row["report"]))
        return None

    def finish(self, item_id, status, retry_after=0):
        if status not in {"sent", "pending", "uncertain", "skipped"}:
            raise ValueError("Unknown recommendation status")
        with transaction(self.db):
            row = self.db.execute("SELECT user_id FROM recommendation_outbox WHERE id=? AND status='sending'", (item_id,)).fetchone()
            if row is not None:
                if status == "pending" and not self.subscribed(row[0]):
                    status = "skipped"
                now = time.time()
                self.db.execute("UPDATE recommendation_outbox SET status=?, ready_at=?, finished_at=? WHERE id=?",
                                (status, now + retry_after, None if status == "pending" else now, item_id))
