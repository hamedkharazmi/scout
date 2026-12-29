"""Local X credential allocation and quota settings. Accepts no secrets."""

import argparse
import json
import os
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from .local import ScoutError, exclusive_use
from .store import open_store
from .x_collection import XCollection
from .x_provider import SuperpowersTimeline
from .x_quota import XQuota
from .x_intake import record_grant, revoke_x_grant


def billing_time(value):
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is None or date.microsecond:
            raise ValueError
        return int(date.timestamp())
    except (ValueError, OverflowError, OSError):
        raise argparse.ArgumentTypeError("use an ISO timestamp with a UTC offset and whole seconds") from None


def add_parser(commands, positive_int):
    root = commands.add_parser("x-quota", help="manage X credential references and credit limits")
    actions = root.add_subparsers(dest="x_quota_action", required=True)
    configure = actions.add_parser("configure", help="set a provider account's local credit budget")
    configure.add_argument("label", help="non-secret credential label")
    configure.add_argument("account_ref", help="stable operator reference for the provider account")
    configure.add_argument("plan", choices=("free", "paid"))
    configure.add_argument("credits", type=positive_int)
    configure.add_argument("--external-buffer", type=int)
    configure.add_argument("--backfill-reserve", type=int)
    configure.add_argument("--retry-reserve", type=int)
    configure.add_argument("--daily-utc", action="store_true", help="use a confirmed daily midnight UTC allowance")
    configure.add_argument("--starts-at", type=billing_time)
    configure.add_argument("--ends-at", type=billing_time)
    configure.add_argument("--approved", action="store_true", help="record confirmed provider and account-owner permission")
    assign = actions.add_parser("allocate", help="assign a credential label to a configured X source")
    assign.add_argument("source_id", type=positive_int)
    assign.add_argument("label", help="a configured credential label or off")
    actions.add_parser("revoke", help="block reservations for an account").add_argument("label")
    add_key = actions.add_parser("add-key", help="register a non-secret key slot under a provider account")
    remove_key = actions.add_parser("remove-key", help="remove a key slot from a provider account")
    for action in (add_key, remove_key):
        action.add_argument("label", help="configured provider account label")
        action.add_argument("name", help="non-secret key slot name, such as primary")
    actions.add_parser("status", help="show locally estimated allowance and reservations")

    collector = commands.add_parser("x", help="run authorized individual X timeline collection")
    operations = collector.add_subparsers(dest="x_action", required=True)
    authorize = operations.add_parser("authorize", help="record source-specific collection and retention permission")
    authorize.add_argument("source_id", type=positive_int)
    authorize.add_argument("--retention-days", required=True, type=positive_int)
    history = operations.add_parser("backfill", help="queue a bounded historical timeline scan")
    history.add_argument("source_id", type=positive_int)
    history.add_argument("--pages", required=True, type=positive_int)
    deletion = operations.add_parser("mark-deleted", help="purge a confirmed deletion and prevent reingestion")
    deletion.add_argument("source_id", type=positive_int)
    deletion.add_argument("post_id")
    for command, help_text in (
        ("status", "show source collection status without captured content"),
        ("revoke", "withdraw collection permission and purge stored posts"),
        ("reset-cursors", "restart pagination after an expired cursor while retaining the checkpoint"),
    ):
        operations.add_parser(command, help=help_text).add_argument("source_id", type=positive_int)
    worker = operations.add_parser("worker", help="poll and backfill authorized sources")
    worker.add_argument("--once", action="store_true", help="run one scheduling sweep")
    worker.add_argument("--credentials-dir", type=Path, help="protected local credential directory")
    smoke = operations.add_parser("test-free", help="make one Free timeline request and report counts without storing posts")
    smoke.add_argument("source_id", type=positive_int)
    smoke.add_argument("--credentials-dir", type=Path, help="protected local credential directory")
    grant = operations.add_parser("authorize-ai", help="record a separate downstream X editorial permission")
    grant.add_argument("source_id", type=positive_int)
    grant.add_argument("--basis", required=True)
    for option in ("since", "until", "expires"):
        grant.add_argument("--" + option, type=billing_time, required=True)
    revoke = operations.add_parser("revoke-ai", help="withdraw downstream X editorial permission")
    revoke.add_argument("source_id", type=positive_int)


def run_collector(args, data_dir, db_path):
    if args.x_action in ("authorize-ai", "revoke-ai"):
        with open_store(db_path) as store:
            if args.x_action == "authorize-ai":
                print(record_grant(store.db, args.source_id, args.basis, args.since, args.until, args.expires))
            else:
                print(revoke_x_grant(store.db, args.source_id))
        return
    if args.x_action in ("worker", "test-free"):
        directory = args.credentials_dir or os.environ.get("CREDENTIALS_DIRECTORY")
        if not directory or not Path(directory).is_dir():
            raise ScoutError("Provide a protected collector credential directory.")
        with exclusive_use(data_dir / "scout.x.lock"), open_store(db_path) as store:
            collector = XCollection(store.db, SuperpowersTimeline(), Path(directory))
            if args.x_action == "test-free":
                print(json.dumps(collector.test_free(args.source_id), indent=2))
                return
            while True:
                attempted = collector.step()
                if args.once:
                    break
                time.sleep(1 if attempted else 15)
        return
    lock = exclusive_use(data_dir / "scout.x.lock") if args.x_action == "reset-cursors" else nullcontext()
    with lock:
        with open_store(db_path) as store:
            collector = XCollection(store.db)
            if args.x_action == "authorize":
                collector.authorize(args.source_id, args.retention_days)
            elif args.x_action == "backfill":
                collector.queue_backfill(args.source_id, args.pages)
            elif args.x_action == "mark-deleted":
                collector.delete_post(args.source_id, args.post_id)
            elif args.x_action == "revoke":
                collector.revoke(args.source_id)
            elif args.x_action == "reset-cursors":
                collector.reset_cursors(args.source_id)
            print(json.dumps(collector.status(args.source_id), indent=2))


def run(args, db_path):
    with open_store(db_path) as store:
        quota = XQuota(store.db)
        if args.x_quota_action == "configure":
            quota.configure(args.label, args.account_ref, args.plan, args.credits,
                            external_buffer=args.external_buffer, backfill_reserve=args.backfill_reserve,
                            retry_reserve=args.retry_reserve, starts_at=args.starts_at, ends_at=args.ends_at, daily_utc=args.daily_utc,
                            approve=args.approved)
        elif args.x_quota_action == "allocate":
            quota.allocate(args.source_id, None if args.label == "off" else args.label)
        elif args.x_quota_action == "revoke":
            quota.revoke(args.label)
        elif args.x_quota_action in ("add-key", "remove-key"):
            quota.set_key_slot(args.label, args.name, present=args.x_quota_action == "add-key")
        print(json.dumps(quota.status(), indent=2))
