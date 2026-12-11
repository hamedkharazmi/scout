"""Run bounded Telegram history scans and continuous recovery."""

import asyncio
import math
import sys
from datetime import datetime

from .local import ScoutError
from .store import Backfill, Source, Store
from .telegram import ConnectionLost, RateLimited, SourceUnavailable

BATCH_SIZE = 50


async def backfill(telegram, store: Store, channel_id: int, limit: int, since: datetime | None, until: datetime | None):
    since_at = since.isoformat() if since is not None else None
    until_at = until.isoformat() if until is not None else None
    job = store.backfill(channel_id)
    if job is None:
        head = await telegram.head(channel_id, before_date=until)
        job = Backfill(channel_id, since_at, until_at, head + 1, limit, limit)
        store.start_backfill(job)
    elif (job.limit, job.since, job.until) != (limit, since_at, until_at):
        raise ScoutError("This channel has an unfinished backfill. Re-run it with the original limit and date range.")

    remaining = job.remaining
    before_id = job.before_id
    posts = []
    async for item in telegram.history(channel_id, before_id=before_id):
        if since is not None and item.posted_at < since:
            break
        before_id = item.message_id
        if item.post is None or (until is not None and item.posted_at >= until):
            continue
        posts.append(item.post)
        remaining -= 1
        if remaining == 0:
            break
        if len(posts) == BATCH_SIZE:
            store.save_backfill(channel_id, posts, before_id=before_id, remaining=remaining)
            posts.clear()

    store.save_backfill(channel_id, posts, before_id=before_id, remaining=0)
    return limit - remaining


async def reconcile(telegram, store: Store, source: Source):
    channel_id = source.channel.id
    through_id = await telegram.head(channel_id)
    if through_id <= source.checkpoint:
        return
    posts = []
    last_id = source.checkpoint
    async for item in telegram.history(
        channel_id, after_id=source.checkpoint, before_id=through_id + 1, oldest_first=True
    ):
        last_id = item.message_id
        if item.post is not None:
            posts.append(item.post)
        if len(posts) == BATCH_SIZE:
            store.save_posts(posts, progress=(channel_id, last_id))
            posts.clear()
    # The scan reached its fixed end. A post may no longer be visible by this point.
    store.save_posts(posts, progress=(channel_id, through_id))


async def monitor(make_telegram, store: Store, interval: float):
    if not store.sources():
        raise ScoutError("Select a channel first with 'scout sources add CHANNEL_ID'.")
    retry = 1
    unavailable: set[int] = set()
    while True:
        await asyncio.sleep(store.rate_delay())
        telegram = make_telegram()
        reconnect_delay = 0
        try:
            telegram.listen(lambda post: store.save_posts((post,)))
            await telegram.connection()
            print("Connected to Telegram. Reconciling selected channels.", file=sys.stderr)
            while True:
                try:
                    sources = store.sources()
                    await telegram.channels({source.channel.id for source in sources})
                    for source in sources:
                        channel_id = source.channel.id
                        try:
                            await reconcile(telegram, store, source)
                        except SourceUnavailable:
                            if channel_id not in unavailable:
                                print(f"Channel {channel_id} is unavailable or protected.", file=sys.stderr)
                            unavailable.add(channel_id)
                        else:
                            if channel_id in unavailable:
                                print(f"Channel {channel_id} is available again.", file=sys.stderr)
                            unavailable.discard(channel_id)
                except RateLimited as error:
                    store.defer_requests(error.seconds)
                    print(error, file=sys.stderr)
                    await telegram.idle(store.rate_delay())
                else:
                    retry = 1
                    await telegram.idle(interval)
        except RateLimited as error:
            store.defer_requests(error.seconds)
            print(error, file=sys.stderr)
        except ConnectionLost:
            reconnect_delay = max(retry, store.rate_delay())
            print(f"Telegram disconnected. Reconnecting in {math.ceil(reconnect_delay)} seconds.", file=sys.stderr)
            retry = min(retry * 2, 60)
        finally:
            await telegram.close()
        await asyncio.sleep(reconnect_delay)
