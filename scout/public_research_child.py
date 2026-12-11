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

    url, hosts = json.load(sys.stdin)
    # A reservation authorizes one GET. Review the canonical URL instead of following redirects.
    fetcher = PublicFetcher(hosts, timeout=9, max_bytes=650_000, max_redirects=0)
    try:
        result = asdict(asyncio.run(fetcher.fetch(url)))
    except FetchError as error:
        result = {"error": error.code, "retry_at": error.retry_at}
    print(json.dumps(result))


if __name__ == "__main__":
    main()
