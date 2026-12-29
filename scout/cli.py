"""Command line for local source management and Telegram collection."""

import argparse
import asyncio
import json
import math
import os
import signal
import sqlite3
import sys
from datetime import UTC, date, datetime
from pathlib import Path

from .collection import backfill, monitor
from .editorial_cli import add_parser as add_editorial_parser, run_command as run_editorial_command
from .feed_cli import add_parser as add_feed_parser, run as run_feed_command
from .investigation_cli import add_parser as add_investigation_parser, run_command as run_investigation_command
from .local import ScoutError, TelegramConfig, exclusive_use, prepare_database
from .operations import Operations
from .store import Store, open_store
from .telegram import AuthorizationRequired, RateLimited, SourceUnavailable, TelegramCollector
from .x_cli import add_parser as add_x_quota_parser, run as run_x_quota
from .x_cli import run_collector as run_x_collector


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if not 0 < number < 2**63:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def utc_date(value: str) -> datetime:
    try:
        date = datetime.fromisoformat(value)
        return date.astimezone(UTC) if date.tzinfo is not None else date.replace(tzinfo=UTC)
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError("expected an ISO date or timestamp") from None


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="scout", description="Collect selected Telegram broadcast channels.")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("auth", help="authorize a local Telegram user session")
    commands.add_parser("channels", help="list joined broadcast channels")
    commands.add_parser("bot", help="run the private Telegram Bot API controls")

    sources = commands.add_parser("sources", help="manage the monitored channel allowlist")
    actions = sources.add_subparsers(dest="source_action", required=True)
    actions.add_parser("list", help="list enabled channels, checkpoints, and stored counts")
    actions.add_parser("add", help="select a joined broadcast channel").add_argument("channel_id", type=positive_int)
    actions.add_parser("remove", help="stop monitoring a channel").add_argument("channel_id", type=positive_int)

    permissions = commands.add_parser("telegram-ai", help="manage downstream permission for collected Telegram text")
    grants = permissions.add_subparsers(dest="grant_action", required=True)
    grants.add_parser("list", help="list grants and intake counts without message bodies")
    grants.add_parser("revoke", help="stop downstream use for a channel").add_argument("channel_id", type=positive_int)
    grant = grants.add_parser("authorize", help="record a reviewed, channel-specific downstream permission")
    grant.add_argument("channel_id", type=positive_int)
    grant.add_argument("--basis", required=True, help="reference to the documented permission and retention decision")
    grant.add_argument("--since", required=True, type=utc_date, help="inclusive message time")
    grant.add_argument("--until", required=True, type=utc_date, help="exclusive message time")
    grant.add_argument("--expires", required=True, type=utc_date, help="end of processing and delivery permission")
    grant.add_argument("--permitted", required=True, action="store_true",
                       help="attest that the exact use and retention have a documented basis")

    history = commands.add_parser("backfill", help="collect older posts for a selected channel")
    history.add_argument("channel_id", type=positive_int)
    history.add_argument("--limit", type=positive_int, default=20, help="maximum eligible posts (default 20)")
    history.add_argument("--since", type=utc_date, help="inclusive ISO date or timestamp (UTC by default)")
    history.add_argument("--until", type=utc_date, help="exclusive ISO date or timestamp (UTC by default)")

    watch = commands.add_parser("monitor", help="collect live posts and recover missed history")
    watch.add_argument("--interval", type=positive_int, default=300, help="seconds between reconciliations (default 300)")
    add_editorial_parser(commands, positive_int)
    add_investigation_parser(commands, positive_int)
    add_feed_parser(commands, positive_int, utc_date)
    add_x_quota_parser(commands, positive_int)
    ops = commands.add_parser("ops", help="manage bounded operations and UTC counters").add_subparsers(dest="ops_action", required=True)
    ops.add_parser("status")
    daily = ops.add_parser("day", help="show operational counts for a UTC day")
    daily.add_argument("--date", type=date.fromisoformat)
    limits = ops.add_parser("configure")
    limits.add_argument("--editorial-queue", type=int)
    limits.add_argument("--research-queue", type=int)
    limits.add_argument("--admissions", type=int, help="maximum unique editorial admissions per UTC day")
    limits.add_argument("--codex-calls", type=int, help="shared Codex execution budget per UTC day")
    limits.add_argument("--investigations", type=int, help="investigation attempts per UTC day (0 removes the cap)")
    limits.add_argument("--auto-recover", choices=("on", "off"))
    deadline = limits.add_mutually_exclusive_group()
    deadline.add_argument("--stop-at", type=utc_date)
    deadline.add_argument("--clear-stop", action="store_true")
    ops.add_parser("recover-codex", help="check included usage for held Codex queues without inference")
    return root


def channel_line(channel):
    username = f" @{channel.username}" if channel.username else ""
    return f"{channel.id}{username} {json.dumps(channel.title)}"


async def telegram_command(args, config: TelegramConfig, store: Store):
    if args.command == "monitor":
        await monitor(
            lambda: TelegramCollector(config, receive_updates=True, allowed=store.control.can_collect),
            store,
            args.interval,
        )
        return

    delay = store.rate_delay()
    if delay:
        raise ScoutError(f"Telegram requests are paused. Retry in {math.ceil(delay)} seconds.")
    telegram = TelegramCollector(config)
    try:
        await telegram.connection(authenticate=args.command == "auth")
        if args.command == "auth":
            print("Telegram authorization verified.")
        elif args.command == "channels":
            for channel in await telegram.channels():
                print(channel_line(channel))
        elif args.command == "sources":
            channels = await telegram.channels({args.channel_id})
            if not channels:
                raise SourceUnavailable()
            head = await telegram.head(args.channel_id)
            store.select_source(channels[0], head)
            print(f"Selected channel {args.channel_id}.")
        elif args.command == "backfill":
            if not any(source.channel.id == args.channel_id for source in store.sources()):
                raise ScoutError("Select the channel first with 'scout sources add CHANNEL_ID'.")
            if store.control.active_backfill(args.channel_id) is not None:
                raise ScoutError("This channel has a queued bot backfill. Run 'scout monitor' to process it.")
            await telegram.channels({args.channel_id})
            count = await backfill(telegram, store, args.channel_id, args.limit, args.since, args.until)
            print(f"Backfill covered {count} eligible posts in channel {args.channel_id}.")
    except RateLimited as error:
        store.defer_requests(error.seconds)
        raise
    finally:
        await telegram.close()


async def run_with_signals(work):
    loop = asyncio.get_running_loop()
    loop.set_exception_handler(lambda _loop, _context: print("A background Telegram task failed.", file=sys.stderr))
    stopping = False
    task = asyncio.current_task()

    def stop():
        nonlocal stopping
        stopping = True
        task.cancel()

    if os.name != "nt":
        loop.add_signal_handler(signal.SIGTERM, stop)
    try:
        await work
    except asyncio.CancelledError:
        if not stopping:
            raise
    finally:
        if os.name != "nt":
            loop.remove_signal_handler(signal.SIGTERM)


def main(argv=None) -> int:
    cli = parser()
    args = cli.parse_args(argv)
    if args.command == "backfill" and args.since and args.until and args.since >= args.until:
        cli.error("--since must be earlier than --until")

    if os.name != "nt":
        os.umask(0o077)
    default_dir = Path("data")
    if os.name == "nt":
        app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        default_dir = app_data / "Scout" / "data"
    data_dir = Path(os.environ.get("SCOUT_DATA_DIR") or default_dir).expanduser().absolute()
    db_path = data_dir / "scout.sqlite3"
    try:
        if args.command == "telegram-ai":
            with open_store(db_path) as store:
                intake = store.telegram_intake
                if args.grant_action == "authorize":
                    grant_id = intake.authorize(args.channel_id, args.basis, args.since, args.until, args.expires)
                    print(f"Telegram AI grant #{grant_id} recorded for channel {args.channel_id}.")
                elif args.grant_action == "revoke":
                    print("Telegram AI permission revoked." if intake.revoke(args.channel_id) else "No current grant.")
                else:
                    print(json.dumps(intake.status(), indent=2))
            return 0
        if args.command == "ops":
            run_operations(args, data_dir, db_path)
            return 0
        if args.command == "feeds":
            run_feed_command(args, data_dir, db_path, run_with_signals)
            return 0
        if args.command == "x-quota":
            run_x_quota(args, db_path)
            return 0
        if args.command == "x":
            run_x_collector(args, data_dir, db_path)
            return 0
        if args.command == "research":
            run_investigation_command(args, data_dir, db_path, run_with_signals)
            return 0
        if args.command == "ai":
            run_editorial_command(args, data_dir, db_path, run_with_signals)
            return 0
        if args.command == "bot":
            try:
                from .bot import run_bot
            except ImportError:
                raise ScoutError("Install Scout with its bot extra before running 'scout bot'.") from None
            with exclusive_use(data_dir / "scout.bot.lock"), open_store(db_path) as store:
                asyncio.run(run_with_signals(run_bot(store.control)))
            return 0
        if args.command == "sources" and args.source_action == "list":
            with open_store(db_path) as store:
                for source in store.sources(counts=True):
                    print(f"{channel_line(source.channel)} checkpoint={source.checkpoint} posts={source.post_count}")
            return 0

        with exclusive_use(data_dir / "scout.sqlite3.lock"), open_store(db_path) as store:
            if args.command == "sources" and args.source_action == "remove":
                if not store.disable_source(args.channel_id):
                    raise ScoutError("That channel is not selected.")
                print(f"Stopped monitoring channel {args.channel_id}.")
                return 0

            if args.command == "auth" and not sys.stdin.isatty():
                raise ScoutError("Run 'scout auth' in an interactive terminal.")
            config = TelegramConfig.from_environment()
            path = config.session_path
            with exclusive_use(path.with_name(path.name + ".lock")):
                if args.command != "auth" and not path.is_file():
                    if args.command == "monitor":
                        store.control.set_state("auth_required")
                    raise AuthorizationRequired()
                prepare_database(path)
                asyncio.run(run_with_signals(telegram_command(args, config, store)))
        return 0
    except (KeyboardInterrupt, EOFError):
        print("Scout stopped.", file=sys.stderr)
        return 130
    except ScoutError as error:
        print(error, file=sys.stderr)
        return error.exit_code
    except (OSError, sqlite3.Error):
        print("Scout could not access its local state. Check permissions, disk space, and database integrity.", file=sys.stderr)
        return 1
    except Exception:
        print("Scout stopped after an unexpected error.", file=sys.stderr)
        return 1


def run_operations(args, data_dir, db_path):
    if args.ops_action == "recover-codex":
        from .codex_allowance import recover_allowance

        with exclusive_use(data_dir / "scout.allowance.lock"), open_store(db_path) as store:
            print(asyncio.run(recover_allowance(store, data_dir)))
        return
    with open_store(db_path) as store:
        ops = Operations(store.db)
        if args.ops_action == "configure":
            ops.configure(editorial_queue=args.editorial_queue, research_queue=args.research_queue,
                          deadline=args.stop_at.timestamp() if args.stop_at else None, clear_deadline=args.clear_stop,
                          auto_recover=None if args.auto_recover is None else args.auto_recover == "on",
                          admissions=args.admissions, codex_calls=args.codex_calls, investigations=args.investigations)
        value = ops.daily(args.date or datetime.now(UTC).date()) if args.ops_action == "day" else ops.settings()
        print(json.dumps(value, indent=2))
