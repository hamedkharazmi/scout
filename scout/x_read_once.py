"""Operator-approved, count-only Free timeline smoke test."""

import argparse
import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from scout.control import transaction
from scout.local import ScoutError, exclusive_use
from scout.x_collection import XCollection
from scout.x_provider import ProviderFailure, SuperpowersTimeline
from scout.x_quota import XQuota


def read_once(db, provider, credentials, source_id, approved_handle, approved_utc_date):
    with transaction(db):
        now = time.time()
        if approved_utc_date != datetime.fromtimestamp(now, UTC).date():
            raise ScoutError("One-off approval must be for the current UTC date.")
        account = db.execute("""
            SELECT p.* FROM x_sources s JOIN x_source_allocations a ON a.source_id=s.id
            JOIN x_provider_accounts p ON p.label=a.account
            WHERE s.id=? AND s.handle=? AND s.removed=0 AND s.monitoring_requested=0
              AND p.plan='free' AND p.approved=1
        """, (source_id, approved_handle)).fetchone()
        if account is None:
            raise ScoutError("Use the exact approved source with monitoring off and an approved Free allocation.")
        budget = XQuota(db)._budget(account, now)
        if budget["available"]["poll"] < 1 or db.execute("""
            SELECT 1 FROM x_provider_holds WHERE account=? AND until_at>?
        """, (account["label"], now)).fetchone():
            raise ScoutError("The Free allocation is held or has no local polling credit.")
        if db.execute("""
            SELECT 1 FROM x_quota_reservations WHERE source_id=? AND started_at>=? AND started_at<?
        """, (source_id, budget["starts_at"], budget["ends_at"])).fetchone():
            raise ScoutError("This source already has a credit reservation today.")
        selected = XCollection(db, credentials=credentials)._key(account["label"])
        if selected is None:
            raise ScoutError("No registered Free credential file is readable.")
        _, key = selected
        db.execute("""
            INSERT INTO x_quota_reservations (source_id, account, started_at, kind, credits)
            VALUES (?, ?, ?, 'poll', 1)
        """, (source_id, account["label"], now))

    try:
        page = provider.timeline(key, approved_handle, None, 5)
    except ProviderFailure as error:
        raise ScoutError(f"Free timeline read failed ({error.kind}). One credit reserved. No retry.") from None
    return {"posts_received": len(page.posts), "credits_reserved": 1}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--source-id", type=int, required=True)
    parser.add_argument("--approve-handle", required=True, help="exact lowercase handle approved for this read")
    parser.add_argument("--approve-utc-date", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory or not Path(directory).is_dir():
        parser.exit(1, "Provide a protected systemd credential directory.\n")
    try:
        with exclusive_use(args.db.parent / "scout.x.lock"), closing(sqlite3.connect(
            f"{args.db.resolve().as_uri()}?mode=rw", uri=True, timeout=10
        )) as db:
            db.row_factory = sqlite3.Row
            result = read_once(db, SuperpowersTimeline(), Path(directory), args.source_id,
                               args.approve_handle, args.approve_utc_date)
    except ScoutError as error:
        parser.exit(1, f"{error}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
