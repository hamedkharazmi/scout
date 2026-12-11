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
    # A reservation authorizes one GET. Review the canonical URL instead of following redirects.
    fetcher = PublicFetcher(hosts, timeout=9, max_bytes=650_000, max_redirects=0)
    try:
        if operation == "github_search":
            result = {"results": asyncio.run(fetcher.search_github(value))}
        elif operation == "tavily":
            from scout.tavily import tavily_http
            result = tavily_http(value, fetcher)
        else:
            result = asdict(asyncio.run(fetcher.fetch(value)))
    except FetchError as error:
        result = {"error": error.code, "retry_at": error.retry_at}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
