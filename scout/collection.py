"""Run bounded Telegram history scans and continuous recovery."""

import asyncio
import math
import sys
from datetime import datetime

from .local import ScoutError
from .store import Backfill, Source, Store
from .telegram import AuthorizationRequired, ConnectionLost, RateLimited, SourceUnavailable

BATCH_SIZE = 50
CONTROL_POLL_SECONDS = 2


async def backfill(
    telegram, store: Store, channel_id: int, limit: int, since: datetime | None, until: datetime | None,
    *, job_id: int | None = None,
):
    if job_id is None:
        if not store.control.can_collect(channel_id):
            raise ScoutError("Collection is paused or this source is disabled.")
    elif not store.control.job_can_run(job_id, channel_id):
        return
    since_at = since.isoformat() if since is not None else None
    until_at = until.isoformat() if until is not None else None
    job = store.backfill(channel_id)
    if job is None:
        head = await telegram.head(channel_id, before_date=until)
        job = Backfill(channel_id, since_at, until_at, head + 1, limit, limit)
        if not store.start_backfill(job, job_id=job_id):
            if job_id is None:
                raise ScoutError("Backfill stopped because collection settings or pending work changed.")
            return
    elif (job.limit, job.since, job.until, job.owner_job) != (limit, since_at, until_at, job_id):
        raise ScoutError("This channel has an unfinished backfill. Re-run it with the original limit and date range.")

    remaining = job.remaining
    before_id = job.before_id
    posts = []
    scanned = 0
    async for item in telegram.history(channel_id, before_id=before_id):
        if job_id is not None and not store.control.job_can_run(job_id, channel_id):
            return
        if job_id is None and not store.control.can_collect(channel_id):
            raise ScoutError("Backfill stopped because collection is paused or the source was disabled.")
        if since is not None and item.posted_at < since:
            break
        before_id = item.message_id
        scanned += 1
        if item.post is not None and (until is None or item.posted_at < until):
            posts.append(item.post)
            remaining -= 1
        if remaining == 0:
            break
        if scanned == BATCH_SIZE:
            saved = store.save_backfill(channel_id, posts, before_id=before_id, remaining=remaining, job_id=job_id)
            if job_id is not None:
                return
            if not saved:
                raise ScoutError("Backfill stopped because collection settings changed.")
            posts.clear()
            scanned = 0

    saved = store.save_backfill(channel_id, posts, before_id=before_id, remaining=0, job_id=job_id)
    if job_id is None and not saved:
        raise ScoutError("Backfill stopped because collection settings changed.")
    return limit - remaining


async def reconcile(telegram, store: Store, source: Source, *, managed=False):
    channel_id = source.channel.id
    managed_id = channel_id if managed else None
    if managed and not store.control.can_collect(channel_id):
        return
    through_id = await telegram.head(channel_id)
    if through_id <= source.checkpoint:
        return
    posts = []
    last_id = source.checkpoint
    async for item in telegram.history(
        channel_id, after_id=source.checkpoint, before_id=through_id + 1, oldest_first=True
    ):
        if managed and not store.control.can_collect(channel_id):
            return
        last_id = item.message_id
        if item.post is not None:
            posts.append(item.post)
        if len(posts) == BATCH_SIZE:
            if not store.save_posts(posts, progress=(channel_id, last_id), managed_channel=managed_id):
                return
            posts.clear()
    # The scan reached its fixed end. A post may no longer be visible by this point.
    store.save_posts(posts, progress=(channel_id, through_id), managed_channel=managed_id)


async def monitor(make_telegram, store: Store, interval: float):
    heart = asyncio.create_task(report_heartbeat(store))
    try:
        await supervise_connection(make_telegram, store, interval)
    except AuthorizationRequired as error:
        store.control.set_state("auth_required")
        store.control.record_error(str(error))
        raise
    except asyncio.CancelledError:
        store.control.set_state("stopped")
        raise
    except Exception:
        store.control.set_state("error")
        store.control.record_error("The collector stopped after an unexpected error.")
        raise
    finally:
        heart.cancel()
        await asyncio.gather(heart, return_exceptions=True)


async def report_heartbeat(store: Store):
    while True:
        await asyncio.sleep(10)
        store.control.heartbeat()


async def supervise_connection(make_telegram, store: Store, interval: float):
    retry = 1
    unavailable: set[int] = set()
    while True:
        delay = store.rate_delay()
        if delay:
            store.control.set_state("rate_limited")
            await asyncio.sleep(delay)
        telegram = make_telegram()
        reconnect_delay = 0
        try:
            store.control.set_state("connecting")
            telegram.listen(lambda post: store.save_posts(
                (post,), managed_channel=post.channel_id, notify=True
            ))
            await telegram.connection()
            store.control.set_state("connected")
            print("Connected to Telegram. Reconciling selected channels.", file=sys.stderr)
            next_refresh = 0
            previous = None
            while True:
                try:
                    now = asyncio.get_running_loop().time()
                    due = now >= next_refresh
                    if due:
                        store.control.record_catalog(await telegram.catalog())
                        next_refresh = now + interval
                    sources = store.sources()
                    paused = store.control.settings().paused
                    current = (paused, tuple(source.channel.id for source in sources))
                    if not paused:
                        if due or current != previous:
                            await reconcile_sources(telegram, store, sources, unavailable)
                        await run_pending_backfill(telegram, store)
                    previous = current
                except RateLimited as error:
                    record_flood_wait(store, error)
                    await telegram.idle(store.rate_delay())
                    store.control.set_state("connected")
                    next_refresh = 0
                else:
                    retry = 1
                    await telegram.idle(min(interval, CONTROL_POLL_SECONDS))
        except RateLimited as error:
            record_flood_wait(store, error)
        except ConnectionLost:
            reconnect_delay = max(retry, store.rate_delay())
            store.control.set_state("reconnecting")
            store.control.record_error("The Telegram connection was interrupted. Retrying.")
            print(f"Telegram disconnected. Reconnecting in {math.ceil(reconnect_delay)} seconds.", file=sys.stderr)
            retry = min(retry * 2, 60)
        finally:
            await telegram.close()
        await asyncio.sleep(reconnect_delay)


def record_flood_wait(store: Store, error: RateLimited):
    store.defer_requests(error.seconds)
    store.control.set_state("rate_limited")
    store.control.record_error(str(error))
    print(error, file=sys.stderr)


async def reconcile_sources(telegram, store: Store, sources, unavailable: set[int]):
    for source in sources:
        channel_id = source.channel.id
        try:
            await reconcile(telegram, store, source, managed=True)
        except SourceUnavailable:
            if channel_id not in unavailable:
                detail = f"Channel {channel_id} is unavailable or protected."
                print(detail, file=sys.stderr)
                store.control.record_error(detail)
            unavailable.add(channel_id)
        else:
            unavailable.discard(channel_id)


async def run_pending_backfill(telegram, store: Store):
    job = store.control.claim_backfill()
    if job is None:
        return
    since = datetime.fromisoformat(job.since) if job.since is not None else None
    until = datetime.fromisoformat(job.until) if job.until is not None else None
    try:
        await backfill(telegram, store, job.channel_id, job.limit, since, until, job_id=job.id)
    except (AuthorizationRequired, ConnectionLost, RateLimited):
        raise
    except ScoutError as error:
        store.control.fail_backfill(job.id, str(error))
        store.control.record_error(f"Backfill {job.id} failed: {error}")
