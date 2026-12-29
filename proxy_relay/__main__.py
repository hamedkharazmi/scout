"""Run the Telegram relay from the command line or a systemd timer."""

import argparse
import asyncio
import os
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path

from scout.local import ScoutError, exclusive_use, private_file
from scout.telegram import RateLimited

from .relay import Config, State, choose_editorial, choose_proxies
from .telegram import RelayTelegram, SendDeferred, public_usernames, relay_credentials


RECONCILE_SECONDS = 300


def arguments(argv):
    parser = argparse.ArgumentParser(description="Publish fresh proxy links alongside a recent Telegram post.")
    parser.add_argument("--state-dir", type=Path, default=Path("data/proxy-relay"))
    parser.add_argument("--config", type=Path, help="defaults to config.json in the state directory")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("auth", help="authorize a separate Telegram user session")
    channels = commands.add_parser("channels", help="list joined broadcast channel IDs")
    channels.add_argument("usernames", nargs="*", help="optionally filter by public @username")
    commands.add_parser("validate", help="check the configuration offline")
    commands.add_parser("check", help="verify channel access and count eligible posts without publishing")
    run_once = commands.add_parser("run", help="check once and publish eligible pairs when enabled")
    run_once.add_argument("--latest", action="store_true", help="publish at most one recent eligible pair")
    commands.add_parser("monitor", help="publish on new source posts with periodic recovery")
    commands.add_parser("status", help="show local delivery counts and timing")
    return parser.parse_args(argv)


async def setup(args, telegram):
    try:
        await telegram.connection(authenticate=args.command == "auth")
        if args.command == "auth":
            print("Relay Telegram session authorized.")
            return
        wanted = {name.lstrip("@").lower() for name in args.usernames}
        channels = await telegram.channels()
        found = set()
        for channel in sorted(channels, key=lambda item: item.id):
            aliases = public_usernames(telegram.entities[channel.id])
            matching = [name for name in aliases if name.lower() in wanted]
            if wanted and not matching:
                continue
            found.update(name.lower() for name in matching)
            label = " ".join(f"@{name}" for name in (matching or aliases)) or "(private channel)"
            print(f"{channel.id}\t{label}")
        if wanted - found:
            raise ScoutError("Some requested usernames were absent from the joined broadcast channels.")
    finally:
        await telegram.close()


async def poll(config, state, telegram, *, preview, latest=False):
    delivery = None
    try:
        await telegram.prepare(config)
        now = time.time()
        since = now - config.proxy_max_age_hours * 3600
        if not preview:
            activation = state.activated_since(config.destination, int(now))
            if not latest:
                since = max(since, activation)
        proxies = await telegram.recent(config.proxy_sources, limit=config.messages_per_source,
                                       since=since)
        selection_time = time.time()
        seen, used_proxy, used_editorial = state.seen(config, int(selection_time))
        batches = choose_proxies(config, proxies, used_proxy, selection_time, newest_first=latest)
        batches = list(islice(batches, 1)) if latest else list(batches)
        if not batches and not preview:
            return
        shares = await telegram.recent(config.x_sources, limit=config.messages_per_source,
                                      since=now - config.x_max_age_hours * 3600)
        picks_editorial = choose_editorial(config, shares, seen, used_editorial, time.time())
        if preview:
            media = sum(bool(post.attachments) for post in picks_editorial)
            print(f"Eligible proxy source posts: {len(batches)}. Eligible editorial posts: {len(picks_editorial)}"
                  f" ({media} with photos or videos).")
            return
        for picks, editorial in zip(batches, picks_editorial):
            delivery = state.reserve(config.destination, [*picks, editorial], int(time.time()))
            await telegram.publish(config.destination, picks, editorial)
            state.confirm(delivery)
            delivery = None
            photos = sum(item.kind == "photo" for item in editorial.attachments)
            videos = len(editorial.attachments) - photos
            print(f"Published one editorial post with {len(picks)} proxy links, {photos} photos and {videos} videos.")
            await asyncio.sleep(1)
    except RateLimited as error:
        state.defer(int(time.time()) + error.seconds + 1, delivery if isinstance(error, SendDeferred) else None)
        if delivery is not None and not isinstance(error, SendDeferred):
            print("Delivery is unconfirmed. A channel post may have been partially published.", file=sys.stderr)
        print(str(error))
    except Exception:
        if delivery is not None:
            print("Delivery is unconfirmed. The reserved links will be skipped on replay.", file=sys.stderr)
        raise


async def serve(config, state, telegram, *, command, latest=False):
    wait = state.wait_until() - time.time()
    if wait > 0:
        print("Waiting for the Telegram flood wait to expire.")
        if command != "monitor":
            return
        await asyncio.sleep(wait)
    wake = asyncio.Event()
    if command == "monitor":
        telegram.watch(config, wake)
    try:
        await telegram.connection()
        if command == "monitor":
            print("Listening for new posts in the configured Telegram sources.")
        while True:
            wake.clear()
            if command != "check":
                state.trim(int(time.time()))
            await poll(config, state, telegram, preview=command == "check", latest=latest)
            if command != "monitor":
                return
            wait = state.wait_until() - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            else:
                await telegram.wait(wake, RECONCILE_SECONDS)
    except RateLimited as error:
        state.defer(int(time.time()) + error.seconds + 1, None)
        raise
    finally:
        await telegram.close()


def run(args):
    state_dir = args.state_dir.expanduser().absolute()
    if args.command in {"auth", "channels"}:
        with exclusive_use(state_dir / "relay.sqlite3.lock"):
            asyncio.run(setup(args, RelayTelegram(relay_credentials(state_dir))))
        return
    config = Config.read(args.config or state_dir / "config.json")
    if args.command == "validate":
        print(f"Relay configuration valid. Publishing {'enabled' if config.publish_enabled else 'disabled'}.")
        return
    if args.command in {"run", "monitor"} and not config.publish_enabled:
        print("Publishing disabled in the relay configuration.")
        return
    database = state_dir / "relay.sqlite3"
    if args.command == "status":
        private_file(database)
        confirmed, unconfirmed, wait_until = 0, 0, 0
        if database.exists():
            state = State(database, read_only=True)
            with closing(state.db):
                confirmed, unconfirmed = state.counts(config.destination, int(time.time()))
                wait_until = state.wait_until()
        print(f"Last 30 days: {confirmed} confirmed, {unconfirmed} unconfirmed.")
        if wait_until > time.time():
            print(f"Telegram flood wait ends at {datetime.fromtimestamp(wait_until, UTC).isoformat()}.")
        return
    with exclusive_use(state_dir / "relay.sqlite3.lock"):
        state = State(database)
        with closing(state.db):
            telegram = RelayTelegram(relay_credentials(state_dir), receive_updates=args.command == "monitor")
            asyncio.run(serve(config, state, telegram, command=args.command, latest=getattr(args, "latest", False)))


def main(argv=None):
    args = arguments(argv)
    os.umask(0o077)
    try:
        run(args)
    except ScoutError as error:
        print(str(error), file=sys.stderr)
        return error.exit_code
    except (OSError, sqlite3.Error):
        print("The relay could not access its local state or session.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as error:
        print(f"The relay failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
