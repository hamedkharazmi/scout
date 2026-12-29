"""RSS/Atom poller using Scout's persistent adapter and bounded HTTPS child."""

import asyncio
import time

from .feed_format import FeedEntry
from .feed_store import FeedStore
from .research import ResearchFailure
from .research_transport import public_request


async def poll_one(feeds, fetch=public_request):
    reservation = feeds.reserve_poll()
    if reservation is None:
        return False
    backfill = reservation["backfill_limit"] > 0
    value = (reservation["url"], None if backfill else reservation["etag"], None if backfill else reservation["modified"])
    try:
        result = await fetch(value, [reservation["host"]], "feed")
        if error := result.get("error"):
            retry_at = (result.get("retry_at") or time.time() + 900) if error == "rate_limited" else None
            feeds.fail(reservation, error, retry_at)
        elif result.get("unchanged"):
            if backfill:
                feeds.fail(reservation, "unexpected_not_modified")
            else:
                feeds.complete(reservation, (), unchanged=True)
        else:
            feeds.complete(reservation, tuple(FeedEntry(**row) for row in result["entries"]),
                           etag=result.get("etag"), modified=result.get("modified"))
    except ResearchFailure as error:
        feeds.fail(reservation, error.code)
    except (ValueError, TypeError, KeyError):
        feeds.fail(reservation, "invalid_feed_response")
    return True


async def monitor_feeds(store, *, once=False):
    feeds = FeedStore(store.db)
    while True:
        polled = await poll_one(feeds)
        admitted = feeds.admit(store.editorial)
        if once:
            return
        if not polled and not admitted:
            await asyncio.sleep(5)
