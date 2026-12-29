"""CLI controls for the separately authorized feed collector."""

import asyncio
import json

from .feed_collector import monitor_feeds
from .feed_store import FeedStore
from .local import exclusive_use
from .store import open_store


def add_parser(commands, positive_int, utc_date):
    root = commands.add_parser("feeds", help="manage the RSS and Atom collector")
    actions = root.add_subparsers(dest="feed_action", required=True)
    add = actions.add_parser("add", help="record an exact feed URL, disabled pending authorization")
    add.add_argument("url")
    add.add_argument("--interval", type=positive_int, default=1800)
    for name in ("enable", "disable", "inspect", "revoke"):
        actions.add_parser(name).add_argument("id", type=positive_int)
    edit = actions.add_parser("interval")
    edit.add_argument("id", type=positive_int)
    edit.add_argument("seconds", type=positive_int)
    approval = actions.add_parser("authorize")
    approval.add_argument("id", type=positive_int)
    approval.add_argument("--basis", required=True, help="where retrieval and retention were explicitly approved")
    approval.add_argument("--ai", action="store_true", help="attest that AI processing is also approved for feed title and summary")
    approval.add_argument("--expires", type=utc_date)
    approval.add_argument("--evidence-prefix", help="separately authorized item URL or directory URL ending in a slash")
    history = actions.add_parser("backfill")
    history.add_argument("id", type=positive_int)
    history.add_argument("--limit", type=positive_int, required=True)
    history.add_argument("--since", type=utc_date)
    history.add_argument("--until", type=utc_date)
    actions.add_parser("list")
    actions.add_parser("worker").add_argument("--once", action="store_true")


def run(args, data_dir, db_path, run_with_signals):
    action = args.feed_action
    if action == "worker":
        with exclusive_use(data_dir / "scout.feeds.lock"), open_store(db_path) as store:
            asyncio.run(run_with_signals(monitor_feeds(store, once=args.once)))
        return
    with open_store(db_path) as store:
        feeds = FeedStore(store.db)
        if action == "add":
            print(f"Feed #{feeds.add(args.url, args.interval)} recorded. Authorize before enabling.")
        elif action == "authorize":
            feeds.authorize(args.id, args.basis, args.ai, args.expires.timestamp() if args.expires else None,
                            args.evidence_prefix)
            print("Permission recorded. The feed is disabled until explicitly enabled.")
        elif action in ("enable", "disable"):
            feeds.enable(args.id, action == "enable")
        elif action == "revoke":
            feeds.revoke(args.id)
        elif action == "interval":
            feeds.configure_interval(args.id, args.seconds)
        elif action == "backfill":
            feeds.backfill(args.id, args.limit, args.since.timestamp() if args.since else None,
                           args.until.timestamp() if args.until else None)
            print("Backfill queued for the next permitted poll.")
        elif action == "list":
            print(json.dumps([dict(row) for row in feeds.list()], indent=2))
        elif action == "inspect":
            details = dict(feeds.source(args.id))
            details["items_collected"] = store.db.execute("SELECT count(*) FROM feed_occurrences WHERE source_id=?", (args.id,)).fetchone()[0]
            print(json.dumps(details, indent=2))
