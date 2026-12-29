"""Credential references, source assignments, and durable X provider reservations."""

import re
import time

from .control import transaction
from .local import ScoutError
from .operations import utc_start

X_QUOTA_SCHEMA = """
CREATE TABLE IF NOT EXISTS x_provider_accounts (
    label TEXT PRIMARY KEY,
    account_ref TEXT NOT NULL UNIQUE,
    plan TEXT NOT NULL CHECK (plan IN ('free', 'paid')),
    credits INTEGER NOT NULL,
    external_buffer INTEGER NOT NULL,
    backfill_reserve INTEGER NOT NULL,
    retry_reserve INTEGER NOT NULL,
    starts_at INTEGER,
    ends_at INTEGER,
    approved INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS x_provider_key_slots (
    account TEXT NOT NULL REFERENCES x_provider_accounts(label),
    name TEXT NOT NULL,
    PRIMARY KEY (account, name)
);
CREATE TABLE IF NOT EXISTS x_source_allocations (
    source_id INTEGER PRIMARY KEY REFERENCES x_sources(id),
    account TEXT NOT NULL REFERENCES x_provider_accounts(label)
);
CREATE TABLE IF NOT EXISTS x_quota_reservations (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES x_sources(id),
    account TEXT NOT NULL REFERENCES x_provider_accounts(label),
    started_at REAL NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('poll', 'backfill', 'retry')),
    credits INTEGER NOT NULL CHECK (credits > 0)
);
CREATE INDEX IF NOT EXISTS x_quota_window ON x_quota_reservations(account, started_at);
CREATE TABLE IF NOT EXISTS x_discovery_dispatches (
    account TEXT NOT NULL REFERENCES x_provider_accounts(label),
    day INTEGER NOT NULL,
    started_at REAL NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('search', 'lead_read')),
    outcome TEXT NOT NULL DEFAULT 'reserved',
    results INTEGER,
    queued INTEGER,
    PRIMARY KEY (account, day, kind)
);
"""

KINDS = ("poll", "backfill", "retry")


def _valid_reference(name):
    return re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name) and not name.startswith("sk_live_")


class XQuota:
    def __init__(self, db):
        self.db = db

    def configure(self, label, account_ref, plan, credits, *, external_buffer=None, backfill_reserve=None,
                  retry_reserve=None, starts_at=None, ends_at=None, daily_utc=False, approve=False):
        if label == "off" or not all(map(_valid_reference, (label, account_ref))):
            raise ScoutError("Use short lowercase labels and account references, without any credential material.")
        buffers = {"external_buffer": external_buffer, "backfill_reserve": backfill_reserve, "retry_reserve": retry_reserve}
        limits = (credits, *(value for value in buffers.values() if value is not None))
        if any(type(value) is not int or not 0 <= value <= 1_000_000 for value in limits):
            raise ScoutError("Use nonnegative integer limits up to 1,000,000 credits.")
        if plan not in ("free", "paid"):
            raise ScoutError("Choose the free or paid plan.")
        if plan == "free" or daily_utc:
            if starts_at is not None or ends_at is not None:
                raise ScoutError("Daily UTC windows take no explicit start or end.")
        elif not (type(starts_at) is int and type(ends_at) is int and 0 < starts_at < ends_at):
            raise ScoutError("Set the confirmed paid billing window or explicitly select a confirmed daily UTC reset.")
        with transaction(self.db):
            identity = self.db.execute("SELECT label FROM x_provider_accounts WHERE account_ref=?", (account_ref,)).fetchone()
            if identity and identity["label"] != label:
                raise ScoutError("This provider account already has a credential label. Add key slots under that label.")
            current = self.db.execute("SELECT * FROM x_provider_accounts WHERE label=?", (label,)).fetchone()
            if current and (current["account_ref"] != account_ref or current["plan"] != plan):
                raise ScoutError("The credential label is already bound to a provider account and plan.")
            if current:
                previous_end = current["ends_at"]
                if (ends_at is None) != (previous_end is None):
                    raise ScoutError("Changing reset type could skip accounted usage. Keep the configured reset type.")
                if previous_end is not None and (starts_at, ends_at) != (current["starts_at"], previous_end) and (
                    starts_at < previous_end or time.time() < previous_end
                ):
                    raise ScoutError("Keep the active paid billing window. Record the next window after reset.")
            buffers = {name: value if value is not None else current[name] if current else 0
                       for name, value in buffers.items()}
            if not credits or sum(buffers.values()) > credits:
                raise ScoutError("Set a positive credit allocation that covers the reserves and external buffer.")
            self.db.execute("""
                INSERT INTO x_provider_accounts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(label) DO UPDATE SET credits=excluded.credits,
                    external_buffer=excluded.external_buffer, backfill_reserve=excluded.backfill_reserve,
                    retry_reserve=excluded.retry_reserve, starts_at=excluded.starts_at, ends_at=excluded.ends_at,
                    approved=max(approved, excluded.approved)
            """, (label, account_ref, plan, credits, buffers["external_buffer"], buffers["backfill_reserve"], buffers["retry_reserve"],
                  starts_at, ends_at, int(approve)))

    def revoke(self, label):
        with self.db:
            if not self.db.execute("UPDATE x_provider_accounts SET approved=0 WHERE label=?", (label,)).rowcount:
                raise ScoutError("This X provider account is not configured.")

    def set_key_slot(self, label, name, *, present):
        if not _valid_reference(label) or not _valid_reference(name):
            raise ScoutError("Use short lowercase account labels and key slot names, without any credential material.")
        with transaction(self.db):
            if not self.db.execute("SELECT 1 FROM x_provider_accounts WHERE label=?", (label,)).fetchone():
                raise ScoutError("This X provider account is not configured.")
            if present:
                self.db.execute("""
                    INSERT INTO x_provider_key_slots (account, name) VALUES (?, ?)
                    ON CONFLICT(account, name) DO NOTHING
                """, (label, name))
            else:
                self.db.execute("DELETE FROM x_provider_key_slots WHERE account=? AND name=?", (label, name))

    def allocate(self, source_id, label):
        with transaction(self.db):
            if not self.db.execute("SELECT 1 FROM x_sources WHERE id=? AND removed=0", (source_id,)).fetchone():
                raise ScoutError("This X account is no longer configured.")
            prior = self.db.execute("SELECT account FROM x_source_allocations WHERE source_id=?", (source_id,)).fetchone()
            if prior and prior["account"] != label:
                self.db.execute("""
                    UPDATE x_collection_state SET poll_cursor=NULL, poll_head=NULL, poll_pages=0,
                        poll_finished=NULL, history_cursor=NULL, failures=0, retry_at=0, status='ready'
                    WHERE source_id=? AND authorized=1
                """, (source_id,))
            if label is None:
                self.db.execute("DELETE FROM x_source_allocations WHERE source_id=?", (source_id,))
                return
            if not self.db.execute("SELECT 1 FROM x_provider_accounts WHERE label=?", (label,)).fetchone():
                raise ScoutError("Choose a configured X credential label.")
            self.db.execute("""
                INSERT INTO x_source_allocations VALUES (?, ?)
                ON CONFLICT(source_id) DO UPDATE SET account=excluded.account
            """, (source_id, label))

    def status(self):
        now = time.time()
        accounts = []
        for row in self.db.execute("SELECT * FROM x_provider_accounts ORDER BY label"):
            budget = self._budget(row, now)
            budget["key_slots"] = [slot["name"] for slot in self.db.execute(
                "SELECT name FROM x_provider_key_slots WHERE account=? ORDER BY name", (row["label"],)
            )]
            accounts.append(budget)
        return accounts

    def _budget(self, account, now):
        start, end = account["starts_at"], account["ends_at"]
        daily_utc = start is None
        if daily_utc:
            start = utc_start(now)
            end = start + 86_400
        charged = dict(self.db.execute("""
            SELECT kind, sum(credits) FROM x_quota_reservations
            WHERE account=? AND started_at>=? AND started_at<? GROUP BY kind
        """, (account["label"], start, end)))
        charged.update(self.db.execute("""
            SELECT kind, count(*) FROM x_discovery_dispatches
            WHERE account=? AND started_at>=? AND started_at<? GROUP BY kind
        """, (account["label"], start, end)))
        remaining = account["credits"] - account["external_buffer"] - sum(charged.values())
        reserves = {kind: max(0, account[kind + "_reserve"] - charged.get(kind, 0))
                    for kind in ("backfill", "retry")}
        eligible = account["approved"] and start <= now < end
        return {
            "label": account["label"], "plan": account["plan"], "approved": bool(account["approved"]),
            "reset": "daily_utc" if daily_utc else "confirmed_window",
            "starts_at": start, "ends_at": end, "credits": account["credits"], "charged": charged,
            "external_buffer": account["external_buffer"], "reserves_remaining": reserves,
            "available": {kind: max(0, remaining - sum(value for reserved, value in reserves.items() if reserved != kind))
                          if eligible else 0 for kind in KINDS},
        }

    def reserve(self, source_id, kind, credits=1, *, expected_account=None, key_slot=None):
        """Charge a future dispatch before I/O. This checks allocation and quota only."""
        if kind not in KINDS or type(credits) is not int or credits <= 0:
            raise ScoutError("A reservation needs a valid request kind and positive credit cost.")
        with transaction(self.db):
            account = self.db.execute("""
                SELECT p.* FROM x_sources s JOIN x_source_allocations a ON s.id=a.source_id
                JOIN x_provider_accounts p ON p.label=a.account
                WHERE s.id=? AND s.removed=0 AND s.monitoring_requested=1
            """, (source_id,)).fetchone()
            now = time.time()
            if account is None or self._budget(account, now)["available"][kind] < credits:
                return None
            if expected_account is not None and account["label"] != expected_account:
                return None
            if key_slot is not None and not self.db.execute("""
                SELECT 1 FROM x_provider_key_slots k JOIN x_collection_state c ON c.source_id=?
                WHERE k.account=? AND k.name=? AND c.authorized=1
                  AND NOT EXISTS (SELECT 1 FROM x_provider_holds WHERE account=k.account AND until_at>?)
            """, (source_id, account["label"], key_slot, now)).fetchone():
                return None
            reservation = self.db.execute("""
                INSERT INTO x_quota_reservations (source_id, account, started_at, kind, credits)
                VALUES (?, ?, ?, ?, ?)
            """, (source_id, account["label"], now, kind, credits)).lastrowid
            return reservation, account["label"]

    def reserve_discovery(self, account, kind, slot, now):
        """Called under the writer lock shared by the timeline reservations."""
        day = utc_start(now)
        if self.db.execute("""SELECT 1 FROM x_discovery_dispatches
            WHERE account=? AND day=? AND kind=?""", (account, day, kind)).fetchone():
            return "already_attempted"
        row = self.db.execute("""
            SELECT a.* FROM x_provider_accounts a JOIN x_provider_key_slots k ON k.account=a.label
            WHERE a.label=? AND k.name=? AND a.plan='free' AND a.approved=1
              AND a.starts_at IS NULL AND a.ends_at IS NULL
              AND NOT EXISTS (SELECT 1 FROM x_provider_holds WHERE account=a.label AND until_at>?)
        """, (account, slot, now)).fetchone()
        if row is None:
            return "free_account_or_hold"
        end = day + 86400
        if end - now < 60:
            return "utc_reset_imminent"
        polls = 0
        for source in self.db.execute("""
            SELECT s.interval_seconds,c.poll_finished,c.poll_cursor
            FROM x_sources s JOIN x_source_allocations a ON a.source_id=s.id
            JOIN x_collection_state c ON c.source_id=s.id
            WHERE a.account=? AND s.monitoring_requested=1 AND s.removed=0 AND c.authorized=1
        """, (account,)):
            if source["poll_cursor"] is not None:
                return "timeline_in_progress"
            interval = source["interval_seconds"]
            next_poll = max(now, (source["poll_finished"] or 0) + interval)
            if next_poll < end:
                polls += 1 + int((end - next_poll - 0.000001) // interval)
        if self._budget(row, now)["available"]["poll"] <= polls:
            return "timeline_reserve"
        self.db.execute("""
            INSERT INTO x_discovery_dispatches (account,day,started_at,kind) VALUES (?,?,?,?)
        """, (account, day, now, kind))
        return "reserved"
