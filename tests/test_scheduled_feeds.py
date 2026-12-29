import asyncio
from dataclasses import asdict
import importlib.util
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from scout.feed_collector import poll_one
from scout.feed_format import FeedEntry
from scout.feed_store import FeedStore
from scout.operations import Operations, utc_start
from scout.providers import ProviderError
from scout.store import open_store

spec = importlib.util.spec_from_file_location("scheduled_feeds", Path(__file__).resolve().parents[1] / "deploy/scout-daily-feeds.py")
daily = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daily)

DRIX_ITEM = FeedEntry("drix-item:fixture", "https://blogs.drix10.com/articles/workflows/fixture",
                      "Local audio workflow", "A synthetic item on local audio editing.", 40)
OFFER = "https://aifree.dev/offer/fixture"
FREE_ITEMS = (
    FeedEntry("listed", OFFER, "Fixture Free Document Translation: Listed", "Listed", 40),
    FeedEntry("routine", "https://aifree.dev/offer/routine", "Routine Free Transcription: Terms updated", "Terms updated", 39),
    FeedEntry("other", "https://aifree.dev/offer/other", "Generic Free Plan: Listed", "Listed", 38),
    FeedEntry("substantive", "https://aifree.dev/offer/substantive", "Fixture Free Vocal Removal: Terms updated",
              "Now 30 minutes per day.", 37),
    FeedEntry("external", "https://example.com/offer/fake", "Test Free Transcription: Listed", "Listed", 36),
)
PROVIDER = "https://example.com/free"


class FixtureDrix:
    def __init__(self, *args, **kwargs):
        pass

    async def poll(self):
        return await poll_one(self.feeds, fetch=daily.public_request)


class ScheduledFeedTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.store = self.enterContext(open_store(self.directory / "scout.sqlite3"))
        self.store.editorial.set_enabled(True)
        self.store.investigation.settings_update(enabled=1, auto=0)
        self.db = self.store.db
        self.feeds = FeedStore(self.db)
        self.drix = self.enable(daily.DRIX)
        self.free = self.enable(daily.AI_FREE)
        self.config = {"source_id": self.drix, "grant_id": 1, "began": 0,
                       "ai_free": {"source_id": self.free, "grant_id": 1}}
        self.run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, self.config, self.directory, {}, {})
        self.visited = []
        self.fail = set()

    def enable(self, url):
        source = self.feeds.add(url)
        self.feeds.authorize(source, "Synthetic fixture only.", ai=True)
        self.feeds.enable(source, True)
        self.feeds.backfill(source, 5)
        return source

    async def test_extended_review_drains_multiple_batches_with_shared_cap(self):
        gate = daily.DailyGate(self.db, self.directory, probe=AsyncMock(return_value=True))
        provider = SimpleNamespace(gate=gate)
        calls = []

        async def editorial(*args):
            async with gate.call(provider):
                calls.append("editorial")
            return True

        async def investigate(ids, analyst, attempted):
            self.assertEqual(len(attempted), calls.count("research"))
            attempted.add(len(attempted))
            async with gate.call(provider):
                calls.append("research")
            return True

        async def writing(*args):
            async with gate.call(provider):
                calls.append("writing")
            return 3

        delivery = AsyncMock()
        with patch.object(daily, "editorial_batch", side_effect=editorial), \
             patch.object(self.run, "investigate", side_effect=investigate), \
             patch.object(self.run, "deliver", delivery), \
             patch.object(daily.post_desk, "prepare", side_effect=writing):
            Operations(self.db).configure(codex_calls=6)
            await self.run.process_review(self.run.authorized_sources(), provider, 123, None, lambda _: None)
            self.assertEqual(calls, ["editorial"] * 4 + ["research"] * 2)
            self.assertEqual(gate.daily_used(), 6)
            delivery.assert_awaited_once()
            calls.clear()
            Operations(self.db).configure(codex_calls=30)
            await self.run.process_review(self.run.authorized_sources(), provider, 123, None, lambda _: None)
            self.assertEqual(calls, ["editorial"] * 4 + ["research"] * 8 + ["writing"] * 2)
            self.assertEqual(gate.daily_used(), 20)

    async def test_extended_review_stops_on_idle_and_deadline(self):
        gate = daily.DailyGate(self.db, self.directory, probe=AsyncMock(return_value=True))
        provider = SimpleNamespace(gate=gate)
        with patch.object(daily, "editorial_batch", AsyncMock(return_value=False)) as editorial, \
             patch.object(self.run, "investigate", AsyncMock(return_value=False)) as investigate, \
             patch.object(self.run, "deliver", AsyncMock()) as delivery, \
             patch.object(daily.post_desk, "prepare", AsyncMock(return_value=0)) as writing:
            await self.run.process_review(self.run.authorized_sources(), provider, 123, None, lambda _: None)
            for step in (editorial, investigate, delivery, writing):
                step.assert_awaited_once()
                step.reset_mock()
            self.run.deadline = time.time() + daily.AI_STEP_SECONDS - 1
            await self.run.process_review(self.run.authorized_sources(), provider, 123, None, lambda _: None)
            for step in (editorial, investigate, writing):
                step.assert_not_awaited()
            delivery.assert_awaited_once()

    async def test_extended_document_checks_stop_at_run_limit(self):
        with self.db:
            self.store.editorial.profiles.new_version("Useful AI", "News", "manual_edit", 1)
        self.run.projects = SimpleNamespace(catalog={}, priorities={}, admit=lambda _: 0)
        documents = SimpleNamespace(verify_one=AsyncMock(return_value="not_found"))
        gate = daily.DailyGate(self.db, self.directory, probe=AsyncMock(return_value=True))
        await self.run.prepare_documents(documents, gate, collect_only=False)
        self.assertEqual(documents.verify_one.await_count, 8)
        documents.verify_one.reset_mock()
        self.run.deadline = time.time() + 29
        await self.run.prepare_documents(documents, gate, collect_only=False)
        documents.verify_one.assert_not_awaited()

    async def fetch(self, args, hosts, operation):
        url = args[0]
        self.visited.append(url)
        await asyncio.sleep(0)
        if url in self.fail:
            raise RuntimeError("synthetic broken adapter")
        entries = [DRIX_ITEM] if url == daily.DRIX else FREE_ITEMS
        return {"entries": [asdict(entry) for entry in entries]}

    def count(self, table):
        return self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def reset_due(self):
        self.db.execute("UPDATE feed_sources SET next_poll=0")
        self.db.execute("DELETE FROM feed_host_schedule")
        self.db.commit()

    async def test_both_sources_and_replay_keep_attribution_and_one_job_per_item(self):
        with patch.object(daily, "public_request", self.fetch):
            await self.run.collect()
            self.assertCountEqual(self.visited, [daily.DRIX, daily.AI_FREE])
            self.assertEqual(self.count("feed_occurrences"), 5)
            ids = self.run.authorized_sources()
            self.assertEqual(self.run.admit(ids), 3)
            self.assertEqual(self.count("editorial_jobs"), 3)
            payloads = [json.loads(row[0]) for row in self.db.execute("SELECT text FROM editorial_inputs")]
            free = next(p for p in payloads if p.get("discovery_url") == OFFER)
            self.assertEqual(free["attribution"]["author"], "aifree.dev")
            self.assertEqual(free["attribution"]["canonical_url"], OFFER)
            self.assertEqual(free["attribution"]["license"], daily.LICENSE)
            self.assertEqual(free["name"], "[Both] Fixture Free Document Translation: Listed")
            self.assertEqual(free["sources"], [{"url": OFFER, "kind": "public"}])
            self.reset_due()
            await self.run.collect()
            self.assertEqual(self.run.admit(ids), 0)
            self.assertEqual(self.count("feed_occurrences"), 5)
            self.assertEqual(self.count("editorial_jobs"), 3)
            self.assertEqual(self.count("recommendation_outbox"), 0)

    async def test_granted_x_and_telegram_join_the_web_batch_and_recheck_source(self):
        from datetime import UTC, datetime, timedelta
        from scout.providers import Evaluation, Usage
        from scout.store import Channel, Post
        from scout.x_collection import XCollection
        from scout.x_intake import admit_x, record_grant, revoke_x_grant
        from scout.x_quota import XQuota
        from scout.x_sources import XSources

        now = datetime.now(UTC)
        ts = int(now.timestamp())
        sources = XSources(self.db)
        x = sources.add("fixture")
        sources.change(x, "enable")
        XCollection(self.db).authorize(x, 1)
        quota = XQuota(self.db)
        quota.configure("free", "fixture", "free", 20, approve=True)
        quota.allocate(x, "free")
        record_grant(self.db, x, "Synthetic X use", ts - 86000, ts + 600, ts + 3600)
        with self.db:
            self.db.execute("INSERT INTO x_timeline_posts VALUES (?,?,?,?,?,NULL)",
                            (x, "42", ts - 85800, "Short-lived X fixture", ts))
            self.store.editorial.profiles.new_version("Tools", "Ads", "manual_edit", 1)
        channel = Channel(321, "Fixture Telegram", "fixture_telegram")
        self.store.select_source(channel, 0)
        grant = self.store.telegram_intake.authorize(channel.id, "Synthetic consent", now - timedelta(minutes=1),
                                                    now + timedelta(minutes=20), now + timedelta(minutes=30))
        tg = Post(channel.id, 1, now, "Telegram workflow", "https://t.me/fixture_telegram/1", (), None)
        self.store.save_posts((tg,))
        with self.db:
            self.store.telegram_intake.observe(channel.id, 1, tg.text, backfill=True)
        with patch.object(daily, "public_request", self.fetch):
            await self.run.collect()
        ids = self.run.authorized_sources()
        self.assertEqual(admit_x(self.db, self.store.editorial), 1)
        self.assertEqual(self.store.telegram_intake.admit(self.store.editorial), 1)
        self.assertEqual(self.run.admit(ids), 3)
        editor = daily.ScopedEditorial(self.db, ids)
        batch = editor.claim_batch("fixture", 12, 0, flush=True)
        self.assertEqual(len(batch), 5)
        self.assertEqual(batch[0].payload.text, "Short-lived X fixture")
        self.assertTrue(editor.authorized(batch))
        evaluation = Evaluation(95, 95, 80, "workflow", "Try the workflow.", ["Practical"], ["It runs locally."], "investigate")
        editor.finish_batch(batch, {work.id: evaluation for work in batch}, {}, Usage(), 0)
        rows = {row["feed"]: row for row in self.run.records(ids)}
        self.assertEqual(rows["telegram"]["grant_id"], grant)
        self.assertEqual(rows["x"]["url"], "https://x.com/fixture/status/42")
        job, _ = self.store.investigation.request_editorial(rows["x"]["editorial_id"], "fixture")
        research = daily.ScopedInvestigation(self.db, job, x, rows["x"]["grant_id"], origin="x")
        self.assertTrue(research.authorized(job))
        revoke_x_grant(self.db, x)
        self.assertFalse(research.authorized(job))
        self.assertNotIn("x", {row["feed"] for row in self.run.records(ids)})

    async def test_each_handler_survives_the_other_failing(self):
        with patch.object(daily, "public_request", self.fetch):
            self.fail = {daily.DRIX}
            await self.run.collect()
            self.assertIsNotNone(self.feeds.source(self.free)["last_success"])
            self.assertIsNone(self.feeds.source(self.drix)["last_success"])
            self.reset_due()
            self.fail = {daily.AI_FREE}
            await self.run.collect()
            self.assertIsNotNone(self.feeds.source(self.drix)["last_success"])
        self.assertCountEqual(self.visited, [daily.DRIX, daily.AI_FREE] * 2)

    async def test_revoked_or_changed_grant_does_not_collect_or_admit(self):
        self.feeds.authorize(self.free, "Replacement fixture only.", ai=True)
        self.feeds.enable(self.free, True)
        with patch.object(daily, "public_request", self.fetch):
            await self.run.collect()
        self.assertEqual(self.visited, [daily.DRIX])
        self.assertEqual(self.run.authorized_sources(), {self.drix: 1})

    async def test_editorial_and_both_source_handlers_share_eight_calls_until_utc_reset(self):
        Operations(self.db).configure(codex_calls=8)
        gate = daily.DailyGate(self.db, self.directory, probe=AsyncMock(return_value=True))
        start = utc_start(time.time())
        with patch.object(daily.time, "time", return_value=start + 1):
            gate.editorial_checkpoint = 0
            async with gate.call(None):
                pass
            with self.assertRaises(ProviderError):
                async with gate.call(None):
                    self.fail("Second editorial call in a single tick")
            gate.editorial_checkpoint = None
            for _ in range(7):
                async with gate.call(None):
                    pass
            with self.assertRaises(ProviderError):
                async with gate.call(None):
                    self.fail("Ninth daily call")
            self.assertEqual(gate.daily_used(), 8)
            with patch.object(daily, "public_request", self.fetch):
                await self.run.collect()
            self.assertCountEqual(self.visited, [daily.DRIX, daily.AI_FREE])
        with patch.object(daily.time, "time", return_value=start + 86401):
            self.assertEqual(gate.daily_used(), 0)
            async with gate.call(None):
                pass

    async def test_only_exact_reviewed_provider_pages_can_verify_offers(self):
        config = self.directory / "catalog.json"
        item = {"offer_url": OFFER, "name": "Fixture", "summary": "Fixture only.",
                "permission_basis": "Synthetic fixture only.",
                "sources": [{"url": PROVIDER, "kind": "official"}]}
        config.write_text(json.dumps([item]))
        approved = daily.official_catalog(config)
        provider = daily.OfferEvidence(approved[OFFER], [OFFER])
        self.assertEqual([source.url for source in await provider.discover(None)], [PROVIDER])
        with patch.object(provider, "_public_request", AsyncMock(return_value={
                "url": PROVIDER, "title": "Official terms", "text": "Free: ten pages per month."})) as fetch:
            self.assertIsNone(await provider.lookup(OFFER, approved=True))
            self.assertIsNone(await provider.lookup(PROVIDER + "/unreviewed", approved=True))
            self.assertEqual((await provider.lookup(PROVIDER)).url, PROVIDER)
            fetch.assert_awaited_once()
        item["sources"] = [{"url": OFFER, "kind": "official"}]
        config.write_text(json.dumps([item]))
        with self.assertRaises(ValueError):
            daily.official_catalog(config)

    async def test_material_followup_to_already_admitted_offer_gets_one_new_job(self):
        with patch.object(daily, "public_request", self.fetch):
            await self.run.collect()
        ids = self.run.authorized_sources()
        self.assertEqual(self.run.admit(ids), 3)
        self.reset_due()
        update = FeedEntry("latest", OFFER, "Fixture Free Document Translation: Terms updated",
                           "Now 25 pages per month.", time.time())
        async def fixture(args, hosts, operation):
            return {"entries": [asdict(update)]} if args[0] == daily.AI_FREE else {"unchanged": True}
        with patch.object(daily, "public_request", fixture):
            await self.run.collect()
            self.assertEqual(self.run.admit(ids), 1)
            self.reset_due()
            await self.run.collect()
            self.assertEqual(self.run.admit(ids), 0)

    async def test_claims_are_source_scoped_and_delivery_requires_full_provider_support(self):
        from scout.providers import Evaluation, Usage
        from scout.research import read_candidate

        claim = "The provider's free plan allows ten translated pages per month."
        with patch.object(daily, "public_request", self.fetch):
            await self.run.collect()
        with self.db:
            self.store.editorial.profiles.new_version("Useful tools", "Generic updates", "manual_edit", 1)
        general, _ = self.store.editorial.admit_fixture("Unrelated", "An independently authored unrelated candidate.")
        ids = self.run.authorized_sources()
        self.assertEqual(self.run.admit(ids), 3)
        editor = daily.ScopedEditorial(self.db, ids)
        batch = editor.claim_batch("fixture", 12, 0, flush=True)
        self.assertEqual(len(batch), 3)
        self.assertNotIn(general, [work.id for work in batch])
        self.assertEqual(self.store.editorial.candidate_review(general)["state"], "queued")
        offer_job = next(work.id for work in batch if OFFER in work.payload.text)
        results = {work.id: Evaluation(90, 90, 80, "workflow", "Fixture", ["Useful"], [claim],
                                       "investigate" if work.id == offer_job else "discard") for work in batch}
        editor.finish_batch(batch, results, {}, Usage(), 0)
        unrelated_research, _ = self.store.investigation.request_fixture(read_candidate(
            {"name": "Unrelated research", "summary": "Must stay untouched."}))
        self.run.free_catalog[OFFER] = read_candidate({
            "name": "Reviewed offer", "summary": "Synthetic permission.", "sources": [
                {"url": PROVIDER, "kind": "official", "quote": True},
            ],
        })

        class Analysis:
            name = "fixture"
            async def research(self, schema, instructions, payload):
                packet, = payload["evidence"]
                self_urls.append(packet["url"])
                passage = next(part for part in packet["passages"] if part["text"] == claim)
                return {"findings": [{"claim_id": "C1", "assessment": "supported", "reason": "Direct support.",
                                      "evidence_needed": "", "citations": [
                                          {"evidence_id": packet["evidence_id"], "passage_id": passage["passage_id"],
                                           "relation": "support", "quality": "factual"}]}]}, Usage(100, 20)

        self_urls = []
        transport = AsyncMock(return_value={"url": PROVIDER, "title": "Provider pricing", "text": claim})
        with patch.object(daily.OfferEvidence, "_public_request", transport):
            self.assertTrue(await self.run.investigate(ids, Analysis(), set()))
        self.assertEqual(self_urls, [PROVIDER])
        self.assertEqual(self.store.investigation.job(unrelated_research)["state"], "queued")
        job = self.store.investigation.editorial_job(offer_job)["id"]
        saved = self.store.investigation.report(job)
        self.assertEqual(saved["claims"][0]["status"], "supported")
        self.assertEqual(saved["original_source"], OFFER)
        self.assertEqual(saved["discovery_attribution"]["license"], daily.LICENSE)
        self.assertIn("aifree.dev (CC BY 4.0)", saved["summary"])
        self.assertEqual(self.count("recommendation_outbox"), 0)
        self.run.recover_delivery(7)
        from scout.recommendations import Recommendations
        rec = Recommendations(self.db)
        rec.subscribe(7, True)
        rec.subscribe(7, False)

        partial = json.loads(json.dumps(saved))
        partial["claims"].append({"status": "unverified", "text": "Material free-tier limit remains unresolved.",
                                  "evidence": []})
        with self.db:
            self.db.execute("UPDATE investigation_reports SET report=? WHERE job_id=?", (json.dumps(partial), job))
        await self.run.deliver(ids, 7)
        self.assertEqual(self.count("recommendation_outbox"), 0)
        self.assertEqual(len(self.store.investigation.report(job)["claims"]), 2)

        with self.db:
            self.db.execute("UPDATE investigation_reports SET report=? WHERE job_id=?", (json.dumps(saved), job))
        from scout import strategy
        strategy.apply(self.db, 7, strategy.propose(self.db, 7, "evidence", "strict"))
        original_mode = strategy.evidence_mode
        def checked(db):
            self.assertTrue(db.in_transaction)
            return original_mode(db)
        with self.db:
            self.db.execute("UPDATE investigation_reports SET report=? WHERE job_id=?",
                            (json.dumps(dict(saved, questions=["Open issue"])), job))
        with patch.object(strategy, "evidence_mode", checked):
            await self.run.deliver(ids, 7)
        self.assertEqual(self.count("recommendation_outbox"), 0)
        with self.db:
            self.db.execute("UPDATE investigation_reports SET report=? WHERE job_id=?", (json.dumps(saved), job))
        strategy.apply(self.db, 7, strategy.propose(self.db, 7, "evidence", "standard"))
        rec.subscribe(7, True)
        async def bot_poll(seconds):
            item = rec.claim({7})
            self.assertEqual(item.job_id, job)
            rec.finish(item.id, "sent")
        with patch.object(daily.asyncio, "sleep", bot_poll):
            await self.run.deliver(ids, 7)
            await self.run.deliver(ids, 7)
        self.assertEqual(self.count("recommendation_outbox"), 1)
        self.assertEqual(self.count("recommendation_subscriptions"), 1)
        self.assertEqual(self.db.execute("SELECT status FROM recommendation_outbox").fetchone()[0], "sent")

    async def test_metadata_sources_retain_only_five_titles_and_never_admit_or_replay_old_entries(self):
        metadata = "https://hnrss.org/show"
        source = self.feeds.add(metadata)
        self.feeds.authorize(source, "Synthetic title/link subscription only.", ai=False)
        self.feeds.enable(source, True)
        self.config["metadata"] = {metadata: {"source_id": source, "grant_id": 1}}
        self.run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, self.config, self.directory, {}, {})
        old = [FeedEntry(str(i), f"https://example.com/project-{i}", f"A project {i}", "Never retain summary.", 100+i)
               for i in range(9)]
        incoming = old[:]

        async def fetch(args, hosts, operation):
            if args[0] == metadata:
                return {"entries": [asdict(entry) for entry in incoming]}
            return await self.fetch(args, hosts, operation)

        def records():
            return [tuple(row) for row in self.db.execute(
                "SELECT entry_key,summary,eligible_grant FROM feed_occurrences WHERE source_id=? ORDER BY entry_key", (source,))]

        with patch.object(daily, "public_request", fetch):
            await self.run.collect()
            self.assertEqual(records(), [(str(i), "", None) for i in range(4, 9)])
            self.reset_due()
            await self.run.collect()
            self.assertEqual(len(records()), 5)
            incoming.append(FeedEntry("new", "https://example.com/new", "Newest", "Never retain.", time.time()+1))
            self.reset_due()
            await self.run.collect()
            self.assertEqual(len(records()), 6)
            self.assertEqual(records()[-1], ("new", "", None))
        self.assertNotIn(source, self.run.authorized_sources())
        self.assertEqual(self.run.admit(self.run.authorized_sources()), 3)
        self.assertEqual(self.count("editorial_jobs"), 3)

    async def test_metadata_repository_reaches_review_without_feed_text(self):
        from scout.project_discovery import ProjectDiscovery, load_catalog

        metadata = "https://hnrss.org/show"
        source = self.feeds.add(metadata)
        self.feeds.authorize(source, "Synthetic title/link subscription only.", ai=False)
        self.feeds.enable(source, True)
        self.config["metadata"] = {metadata: {"source_id": source, "grant_id": 1}}
        path = self.directory / "reviewed.json"
        repo = "https://github.com/fixture/tool"
        official = "https://raw.githubusercontent.com/fixture/tool/main/README.md"
        path.write_text(json.dumps([{
            "repository": repo, "name": "[Both] Make local captions", "summary": "Independent description",
            "claims": [{"text": "The fixture exports an SRT file."}], "permission_basis": "Fixture",
            "license_url": official.replace("README.md", "LICENSE"),
            "sources": [{"url": official, "kind": "official", "quote": True}],
        }]))
        projects = ProjectDiscovery(self.db, load_catalog(path), telegram=(), x=())
        run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, self.config, self.directory, {}, {}, projects)
        entries = [
            FeedEntry("match", repo, "Untrusted headline", "Untrusted body", time.time()),
            FeedEntry("unknown", "https://github.com/fixture/unknown", "Unknown", "", time.time()),
            FeedEntry("outside", "https://example.org/redirect", "Offsite", "", time.time()),
        ]
        async def fetch(args, hosts, operation):
            return {"entries": [asdict(entry) for entry in entries]} if args[0] == metadata else await self.fetch(args, hosts, operation)

        with patch.object(daily, "public_request", fetch):
            await run.collect()
        self.assertEqual(projects.discover_web(((metadata, source, 99),)), (0, 0))
        self.assertEqual(run.discover_web_projects(), (2, 1))
        self.assertEqual(projects.admit(self.store.editorial), 1)
        self.assertEqual(run.discover_web_projects(), (2, 1))
        self.assertEqual(projects.admit(self.store.editorial), 0)
        name, payload = self.db.execute("SELECT name,text FROM editorial_inputs").fetchone()
        self.assertIn("[Both]", name)
        self.assertIn(official, payload)
        self.assertNotIn("Untrusted", payload)
        self.assertNotIn("/unknown", payload)
        self.assertEqual(self.count("editorial_jobs"), 1)
        self.assertEqual(self.count("recommendation_outbox"), 0)
        self.feeds.enable(source, False)
        self.assertEqual(run.discover_web_projects(), (0, 0))

    def test_ai_free_filter_recognizes_audiobook_workflows(self):
        self.assertTrue(daily.worthwhile(FeedEntry("audio", OFFER, "AI Audiobook Free Welcome Credits: Listed", "", 40)))
        self.assertFalse(daily.worthwhile(FeedEntry("audio", OFFER, "AI Audiobook: Terms updated", "Terms updated", 40)))

    async def test_metadata_handler_cannot_use_an_ai_grant_even_if_configured(self):
        url = "https://simonwillison.net/atom/entries/"
        source = self.enable(url)
        self.config["metadata"] = {url: {"source_id": source, "grant_id": 1}}
        run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, self.config, self.directory, {}, {})
        with patch.object(daily, "public_request", self.fetch):
            await run.collect()
        self.assertNotIn(url, self.visited)
        self.assertNotIn(source, run.authorized_sources())

    async def test_roster_metadata_handlers_bind_each_endpoint_and_keep_ai_out(self):
        urls = ("https://zenn.dev/topics/ai/feed", "https://qiita.com/tags/ai/feed",
                "https://www.v2ex.com/feed/tab/tech.xml")
        self.config["metadata"] = {}
        for url in urls:
            source = self.feeds.add(url)
            self.feeds.authorize(source, "Synthetic RSS-reader subscription.", ai=False)
            self.feeds.enable(source, True)
            self.config["metadata"][url] = {"source_id": source, "grant_id": 1}
        run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, self.config, self.directory, {}, {})
        seen = []
        async def fetch(args, hosts, operation):
            url, _, _ = args
            if url not in urls:
                return await self.fetch(args, hosts, operation)
            seen.append(url)
            return {"entries": [asdict(FeedEntry("one", "https://example.com/", "Test title", "Drop this.", 50))]}
        with patch.object(daily, "public_request", fetch):
            await run.collect()
        self.assertCountEqual(seen, urls)
        self.assertEqual(run.authorized_sources(), {self.drix: 1, self.free: 1})
        for scope in self.config["metadata"].values():
            row, = self.db.execute("SELECT title,summary,eligible_grant FROM feed_occurrences WHERE source_id=?",
                                   (scope["source_id"],))
            self.assertEqual(tuple(row), ("Test title", "", None))

    async def test_reviewed_publisher_attributes_only_its_newest_five_on_replay(self):
        url = "https://www.abhishek-tiwari.com/rss/"
        source = self.enable(url)
        self.config["publishers"] = {url: {"source_id": source, "grant_id": 1}}
        run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, self.config, self.directory, {}, {})
        entries = [asdict(FeedEntry(str(n), f"https://www.abhishek-tiwari.com/post-{n}/",
                                   f"Article {n}", "Synthetic summary.", float(n))) for n in range(7)]
        entries.append(asdict(FeedEntry("foreign", "https://example.com/foreign", "Foreign", "Discard.", 30)))

        async def fetch(args, hosts, operation):
            return {"entries": entries} if args[0] == url else await self.fetch(args, hosts, operation)

        with patch.object(daily, "public_request", fetch):
            await run.collect()
            self.assertEqual(run.admit({source: 1}), 5)
            self.reset_due()
            with self.db:
                self.db.execute("UPDATE feed_sources SET backfill_limit=5 WHERE id=?", (source,))
            await run.collect()
            self.assertEqual(run.admit({source: 1}), 0)
        rows = [json.loads(row[0]) for row in self.db.execute("SELECT text FROM editorial_inputs")]
        self.assertEqual({item["attribution"]["author"] for item in rows}, {"Abhishek Tiwari"})
        self.assertEqual({item["discovery_url"] for item in rows}, {row["url"] for row in entries[2:7]})

    async def test_project_links_use_one_reviewed_document_without_social_text_or_duplicate_delivery(self):
        from datetime import UTC, datetime
        from scout.project_discovery import ProjectDiscovery, load_catalog
        from scout.providers import Evaluation, Usage
        from scout.recommendations import Recommendations
        from scout.store import Channel, Post
        from scout.x_collection import XCollection
        from scout.x_quota import XQuota
        from scout.x_sources import XSources

        repo = "https://github.com/fixture/project"
        official = "https://raw.githubusercontent.com/fixture/project/main/README.md"
        claim = "The fixture exports an SRT file."
        path = self.directory / "reviewed-projects.json"
        path.write_text(json.dumps([{"repository": repo, "name": "[Both] Export subtitles",
            "summary": "Independently described workflow.", "claims": [{"text": claim}],
            "sources": [{"url": official, "kind": "official", "quote": True}],
            "license_url": "https://raw.githubusercontent.com/fixture/project/main/LICENSE",
            "permission_basis": "Synthetic documentation permission."}]))
        catalog = load_catalog(path)
        now = datetime.now(UTC)
        self.store.select_source(Channel(32, "Fixture channel", "fixture"), 0)
        self.store.save_posts((Post(32, 1, now, "Telegram raw text", "https://t.me/fixture/1",
                                    (repo, "https://github.com/other/unreviewed"), None),))
        sources = XSources(self.db)
        source = sources.add("fixture")
        sources.change(source, "enable")
        XCollection(self.db).authorize(source, 1)
        quota = XQuota(self.db)
        quota.configure("free", "fixture", "free", 20, approve=True)
        quota.allocate(source, "free")
        with self.db:
            self.db.execute("INSERT INTO x_timeline_posts VALUES (?,?,?,?,?,NULL)",
                            (source, "42", int(now.timestamp()), "X raw text " + repo, now.timestamp()))
            self.store.editorial.profiles.new_version("Workflows", "Spam", "manual_edit", 1)
        projects = ProjectDiscovery(self.db, catalog, telegram=("fixture",), x=("fixture",))
        self.assertEqual(projects.discover(), (2, 1))
        self.assertEqual(projects.admit(self.store.editorial), 1)
        self.assertEqual(projects.discover(), (2, 1))
        self.assertEqual(projects.admit(self.store.editorial), 0)
        row = self.db.execute("SELECT seen_x,seen_telegram FROM social_project_leads WHERE repository=?", (repo,)).fetchone()
        self.assertEqual(tuple(row), (1, 1))
        editor = daily.ScopedEditorial(self.db, {}, catalog)
        batch = editor.claim_batch("fixture", 12, 0, flush=True)
        self.assertEqual(len(batch), 1)
        self.assertNotIn("raw text", batch[0].payload.text)
        self.assertNotIn("other/unreviewed", batch[0].payload.text)
        evaluation = Evaluation(95, 95, 80, "workflow", "Try subtitles.", ["Practical"], [claim], "investigate")
        editor.finish_batch(batch, {batch[0].id: evaluation}, {}, Usage(), 0)
        run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, self.config, self.directory, {}, {}, projects)

        class Analyst:
            name = "fixture"

            async def research(self, schema, instructions, payload):
                packet, = payload["evidence"]
                passage, = packet["passages"]
                return {"findings": [{"claim_id": "C1", "assessment": "supported", "reason": "Direct support.",
                    "evidence_needed": "", "citations": [{"evidence_id": packet["evidence_id"],
                    "passage_id": passage["passage_id"], "relation": "support", "quality": "factual"}]}]}, Usage()

        fetched = AsyncMock(return_value={"url": official, "title": "Project README", "text": claim})
        with patch.object(daily.OfferEvidence, "_public_request", fetched):
            self.assertTrue(await run.investigate({}, Analyst(), set()))
        self.assertEqual(fetched.await_args.args[0], official)
        recommendations = Recommendations(self.db)
        recommendations.subscribe(7, True)

        async def bot_poll(_):
            item = recommendations.claim({7})
            recommendations.finish(item.id, "sent")

        with patch.object(daily.asyncio, "sleep", bot_poll):
            await run.deliver({}, 7)
            await run.deliver({}, 7)
        self.assertEqual(self.count("recommendation_outbox"), 1)

    async def test_profile_transition_trial_and_version_isolation(self):
        from scout import strategy
        from scout.bot import callback_view
        from scout.providers import Evaluation, ProviderResult
        from types import SimpleNamespace

        with self.db:
            self.store.editorial.profiles.new_version("Tools", "Ads", "manual_edit", 1)
        with patch.object(daily, "public_request", self.fetch):
            await self.run.collect()
        ids = self.run.authorized_sources()
        self.assertEqual(self.run.admit({self.drix: 1}), 1)
        change = strategy.propose(self.db, 7, "priorities", "کاربرد روزمره")
        strategy.apply(self.db, 7, change)
        self.assertEqual(self.run.admit(ids), 2)
        editor = daily.ScopedEditorial(self.db, ids)
        evaluation = Evaluation(91, 85, 80, "workflow", "Try it", ["Useful"], ["Works"], "investigate")
        batches = []
        for _ in range(2):
            batch = editor.claim_batch("fixture", 12, 0, flush=True)
            self.assertTrue(batch)
            versions = {item.payload.rules.version for item in batch}
            self.assertEqual(len(versions), 1)
            batches.append(versions.pop())
            editor.finish_batch(batch, {item.id: evaluation for item in batch}, {}, ProviderResult(evaluation).usage, 1)
        self.assertCountEqual(batches, [2,3])
        self.assertEqual(len(self.run.records(ids)), 3)
        self.assertEqual(self.run.admit(ids), 0)
        proposal = strategy.propose(self.db, 7, "depriorities", "Routine announcements")
        callback_view(self.store.control, f"strategy:test:{proposal}", user_id=7)
        gate = daily.DailyGate(self.db, self.directory, probe=AsyncMock(return_value=True))
        async def evaluate(packet):
            async with gate.call(provider):
                self.assertEqual(packet.rules.depriorities, "Routine announcements")
                return ProviderResult(evaluation)
        provider = SimpleNamespace(gate=gate, evaluate=evaluate)
        for _ in range(2):
            await strategy.trial(editor, provider, 7)
        self.assertEqual(strategy.pending(self.db, 7, proposal)["trial"], "done")
        self.assertEqual(self.count("codex_calls"), 1)
        self.assertEqual(self.count("editorial_jobs"), 3)
        self.assertEqual(editor.rules().depriorities, "Ads")
        self.assertEqual(self.count("recommendation_outbox"), 0)

