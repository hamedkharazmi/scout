"""Persistent X source preferences. Provider access is a separate capability."""

import re

from .local import ScoutError
from .x_collection import revoke_source_collection

DEFAULT_X_INTERVAL = 21600
X_SOURCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS x_sources (
    id INTEGER PRIMARY KEY,
    handle TEXT NOT NULL UNIQUE,
    interval_seconds INTEGER NOT NULL,
    monitoring_requested INTEGER NOT NULL DEFAULT 0,
    removed INTEGER NOT NULL DEFAULT 0
);
"""


class XSources:
    def __init__(self, db):
        self.db = db

    def page(self, offset, limit):
        return self.db.execute(
            "SELECT id, handle, interval_seconds, monitoring_requested FROM x_sources "
            "WHERE removed=0 ORDER BY handle LIMIT ? OFFSET ?", (limit, offset)
        ).fetchall()

    def inspect(self, source_id):
        row = self.db.execute(
            "SELECT s.id, handle, interval_seconds, monitoring_requested, a.account "
            "FROM x_sources s LEFT JOIN x_source_allocations a ON a.source_id=s.id WHERE s.id=? AND removed=0",
            (source_id,),
        ).fetchone()
        if row is None:
            raise ScoutError("This X account is no longer configured.")
        return row

    def add(self, value, interval=DEFAULT_X_INTERVAL):
        handle = value.removeprefix("@")
        if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
            raise ScoutError("Enter an X handle such as @example, using up to 15 letters, digits or underscores.")
        self.validate_interval(interval)
        with self.db:
            return self.db.execute("""
                INSERT INTO x_sources (handle, interval_seconds) VALUES (?, ?)
                ON CONFLICT(handle) DO UPDATE SET
                    removed=0,
                    interval_seconds=CASE WHEN removed=1 THEN excluded.interval_seconds ELSE interval_seconds END
                RETURNING id
            """, (handle.lower(), interval)).fetchone()[0]

    @staticmethod
    def validate_interval(interval):
        if not 900 <= interval <= 604800:
            raise ScoutError("Use a polling interval between 900 and 604800 seconds.")

    def set_interval(self, source_id, interval):
        self.validate_interval(interval)
        with self.db:
            changed = self.db.execute(
                "UPDATE x_sources SET interval_seconds=? WHERE id=? AND removed=0", (interval, source_id)
            ).rowcount
        if not changed:
            raise ScoutError("This X account is no longer configured.")

    def change(self, source_id, action):
        settings = {"enable": (1, 0), "disable": (0, 0), "remove": (0, 1)}
        with self.db:
            changed = self.db.execute(
                "UPDATE x_sources SET monitoring_requested=?, removed=? WHERE id=? AND removed=0",
                (*settings[action], source_id),
            ).rowcount
            if changed and action == "remove":
                self.db.execute("DELETE FROM x_source_allocations WHERE source_id=?", (source_id,))
                revoke_source_collection(self.db, source_id)
        if not changed:
            raise ScoutError("This X account is no longer configured.")
