"""Process boundary for DNS, TLS and response reading timeouts."""

import asyncio
import json
import signal
import sys
from dataclasses import asdict
from pathlib import Path


def main():
    if hasattr(signal, "alarm"):
        signal.alarm(11)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scout.public_research import FetchError, PublicFetcher

    value, hosts, operation = json.load(sys.stdin)
    from scout.feed_format import MAX_FEED_BYTES, MAX_FEED_ITEMS

    # Limits apply to these exact endpoints only. They do not authorize collection.
    reviewed_feed_limits = {
        "https://www.oneusefulthing.org/feed": (1_300_000, MAX_FEED_ITEMS),
        "https://www.bensbites.com/feed": (1_300_000, MAX_FEED_ITEMS),
        "https://latent.space/feeds/all.xml": (1_300_000, MAX_FEED_ITEMS),
        "https://podcast.latent.space/eng.xml": (MAX_FEED_BYTES, 400),
        "https://openai.com/news/rss.xml": (1_500_000, 2_000),
        "https://mshibanami.github.io/GitHubTrendingRSS/daily/all.xml": (1_200_000, MAX_FEED_ITEMS),
        "https://blog.google/innovation-and-ai/technology/ai/rss/": (1_500_000, 500),
    }
    # A reservation authorizes one GET. Review the canonical URL instead of following redirects.
    limits = reviewed_feed_limits.get(value[0], (MAX_FEED_BYTES, MAX_FEED_ITEMS)) if operation == "feed" else (
        MAX_FEED_BYTES, MAX_FEED_ITEMS
    )
    fetcher = PublicFetcher(hosts, timeout=9, max_bytes=limits[0], max_redirects=0)
    try:
        if operation == "github_search":
            result = {"results": asyncio.run(fetcher.search_github(value))}
        elif operation == "github_revision":
            import re
            from scout.project_discovery import repository_url
            repository = repository_url(value)
            if repository is None or hosts != ["api.github.com"]:
                raise FetchError("invalid_url")
            slug = repository.removeprefix("https://github.com/")
            meta_status, _, meta_body, meta_media = fetcher._request("api.github.com", f"/repos/{slug}")
            if meta_status != 200 or (meta_media or "").split(";", 1)[0].strip() != "application/json":
                raise FetchError("invalid_evidence")
            try:
                meta = json.loads(meta_body)
                if not isinstance(meta, dict):
                    raise ValueError
            except (ValueError, TypeError, RecursionError):
                raise FetchError("invalid_evidence") from None
            path = f"/repos/{slug}/commits?per_page=1"
            status, _, body, media = fetcher._request("api.github.com", path)
            if status != 200 or (media or "").split(";", 1)[0].strip() != "application/json":
                raise FetchError("invalid_evidence")
            try:
                revision = json.loads(body)[0]["sha"]
                if not re.fullmatch(r"[0-9a-f]{40}", revision):
                    raise ValueError
            except (ValueError, TypeError, KeyError, IndexError, RecursionError):
                raise FetchError("invalid_evidence") from None
            lic = meta.get("license") if isinstance(meta.get("license"), dict) else {}
            result = {
                "revision": revision,
                "stars": int(meta.get("stargazers_count") or 0),
                "archived": bool(meta.get("archived")),
                "fork": bool(meta.get("fork")),
                "license": lic.get("spdx_id") if isinstance(lic.get("spdx_id"), str) else None,
            }
        elif operation == "x_short_link":
            result = {"destination": fetcher.x_short_link(value)}
        elif operation == "tavily":
            from scout.tavily import tavily_http
            result = tavily_http(value, fetcher)
        elif operation == "feed":
            result = fetcher.fetch_feed(value, max_items=limits[1])
        else:
            result = asdict(asyncio.run(fetcher.fetch(value)))
    except FetchError as error:
        result = {"error": error.code, "retry_at": error.retry_at}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
