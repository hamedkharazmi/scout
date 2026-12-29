"""Offline coverage of Drix10's bounded item-to-evidence handoff."""

import json
import tempfile
import time
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock

from scout.drix10 import FEED, ItemFeedStore, expand_record, expand_recent
from scout.feed_collector import poll_one
from scout.investigation_worker import PublicResearchProvider, run_investigations
from scout.providers import Evaluation, ProviderResult, Usage
from scout.recommendations import Recommendations
from scout.research import Candidate, Source
from scout.research_progress import ResearchLimits
from scout.store import open_store

DIGEST_URL = "https://blogs.drix10.com/articles/weekly/fixture-digest"
PROJECT = "https://github.com/example-org/local-captions"
NEIGHBOR = "https://github.com/example-org/another-project"
CLAIM = "The caption generator runs entirely on the local machine."
DIGEST = {
    "key": "digest", "url": DIGEST_URL, "slug": "weekly/fixture-digest",
    "title": "Other headlines", "headlines": ["Different project", "Local captions"],
    "content": f"""
### Different project
A neighboring item about another workflow.
🔗 Resources:
- [Different project]({NEIGHBOR})
### Local captions
Generate captions offline.
🔗 Resources:
- [Original post](https://x.com/example/status/45)
- [Official project]({PROJECT})
![Preview](https://example.org/preview.png)
""",
}


class FixtureTransport(PublicResearchProvider):
    def __init__(self, pages, reviewed=()):
        super().__init__(reviewed=reviewed)
        self.pages = pages
        self.lookups = []

    async def _public_request(self, url, hosts, operation="document"):
        self.lookups.append(url)
        assert operation == "document"
        return {"url": url, "title": "Fixture document", "text": self.pages[url]}


class FixtureAnalysis:
    name = "fixture"

    def __init__(self, claim):
        self.claim = claim
        self.packets = []

    async def research(self, contract, instructions, payload):
        self.packets.append(payload)
        packet = payload["evidence"][0]
        direct = next((row for row in packet["passages"] if row["text"] == self.claim), None)
        return {"findings": [{
            "claim_id": "C1", "assessment": "supported" if direct else "unverified",
            "reason": "Fixture evidence analysis.", "evidence_needed": "" if direct else "Find the README.",
            "citations": [{"evidence_id": packet["evidence_id"], "passage_id": direct["passage_id"],
                           "relation": "support", "quality": "factual"}] if direct else [],
        }]}, Usage(100, 30)


async def replay(store, record, detail, title_prefix, project, unrelated, *, reviewed, claim=CLAIM):
    """Use the scheduled poll entry point with stubbed feed and research transports."""
    feeds = ItemFeedStore(store.db)
    source = feeds.add(FEED)
    feeds.authorize(source, "Offline fixture only", ai=True, expires=time.time() + 600)
    feeds.enable(source, True)
    store.editorial.set_enabled(True)
    store.investigation.settings_update(enabled=1, auto=0)
    Recommendations(store.db).subscribe(123, True)

    fetch_detail = Mock(return_value=detail)
    digest_key = record["key"]

    async def fetch(args, hosts, operation):
        [(key, entries, error)] = await expand_recent([record], {digest_key}, fetch_detail=fetch_detail)
        assert key == digest_key and error is None
        # Only admit the item under test. It was expanded alongside its neighbors.
        item, = [row for row in entries if row.title.startswith(title_prefix)]
        return {"entries": [asdict(item)]}

    async def collect():
        feeds.backfill(source, 1)
        with store.db:
            store.db.execute("UPDATE feed_host_schedule SET next_poll=0")
        assert await poll_one(feeds, fetch=fetch)
        return feeds.admit(store.editorial)

    assert await collect() == 1
    editorial = store.editorial.claim("mock")
    payload = json.loads(editorial.payload.text)
    lead_urls = [source["url"] for source in payload["sources"]]
    assert lead_urls[0] == project and unrelated not in lead_urls
    assert payload["discovery_url"] == record["url"] and record["url"] not in lead_urls
    assert payload["sources"][0]["kind"] == "public"

    evaluation = Evaluation(90, 90, 90, "workflow", title_prefix, ["Practical"], [claim], "investigate")
    store.editorial.complete(editorial, ProviderResult(evaluation), 0)
    job, created = store.investigation.request_editorial(editorial.id, "drix-replay")
    assert created
    # Set up exact review for the URL already discovered in intake, only in the reviewed fixture.
    # The production provider receives no such approval from the feed.
    discovered_url = lead_urls[0]
    metadata = discovered_url.replace("https://github.com/", "https://api.github.com/repos/")
    if reviewed:
        entry = Candidate(title_prefix, title_prefix, (), sources=(Source(discovered_url, "official"),))
        provider = FixtureTransport({discovered_url: claim}, reviewed=(entry,))
        target = discovered_url
    else:
        provider = FixtureTransport({metadata: "Full name: " + metadata.split("/repos/")[1]})
        target = metadata
    analysis = FixtureAnalysis(claim)
    limits = ResearchLimits(rounds=1, searches=0, pages=1, ai_calls=1)
    await run_investigations(store.investigation, provider, once=True, analyst=analysis, limits=limits)
    assert provider.lookups == [target]
    assert len(analysis.packets) == 1
    assert analysis.packets[0]["evidence"][0]["url"] == target
    report = store.investigation.report(job)
    assert report["claims"][0]["status"] == ("supported" if reviewed else "unverified")
    if reviewed:
        assert any(row["url"] == project and row.get("direct_claim_match") for row in report["claims"][0]["evidence"])
    else:
        assert "Some source leads need operator approval." in report["limitations"]

    assert await collect() == 0
    assert store.investigation.request_editorial(editorial.id, "drix-replay") == (job, False)
    await run_investigations(store.investigation, provider, once=True, analyst=analysis, limits=limits)
    assert provider.lookups == [target] and len(analysis.packets) == 1
    counts = [store.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in
              ("feed_occurrences", "editorial_jobs", "investigation_jobs", "recommendation_outbox")]
    assert counts == [1, 1, 1, int(reviewed)], counts
    return lead_urls, provider.lookups, counts, fetch_detail.call_count


class DrixItemTests(unittest.IsolatedAsyncioTestCase):
    def test_detail_is_only_requested_for_missing_item_links(self):
        fetch = Mock(return_value=DIGEST)
        self.assertEqual(expand_record(DIGEST, fetch)[1].source_urls,
                         (PROJECT, "https://x.com/example/status/45"))
        fetch.assert_not_called()
        current = {**DIGEST, "content": DIGEST["content"].replace(f"- [Official project]({PROJECT})", "")}
        entries = expand_record(current, fetch)
        fetch.assert_called_once_with(DIGEST_URL)
        self.assertEqual(entries[0].source_urls, (NEIGHBOR,))
        self.assertEqual(entries[1].source_urls, (PROJECT, "https://x.com/example/status/45"))

    async def test_scheduled_replay_carries_only_item_leads_and_obeys_review_gate(self):
        record = {"key": "digest", "url": DIGEST_URL, "published_at": time.time()}
        for reviewed in (False, True):
            with self.subTest(reviewed=reviewed), tempfile.TemporaryDirectory() as state:
                with open_store(Path(state) / "scout.sqlite3") as store:
                    await replay(store, record, DIGEST, "Local captions", PROJECT, NEIGHBOR, reviewed=reviewed)
