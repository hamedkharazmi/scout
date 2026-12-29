import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from scout.project_discovery import ProjectBacklog, ProjectDiscovery, LEAD_LIFETIME
from scout.project_self_review import LIFETIME, MIT_TERMS, ProjectDocuments, mit_notice, urls
from scout.store import open_store
from scout.feed_store import FeedStore
from scout.providers import Evaluation, Usage
from scout.recommendations import Recommendations
from test_scheduled_feeds import FixtureDrix, daily


class ProjectDocumentsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.directory = Path(folder)
        self.store = self.enterContext(open_store(self.directory / "fixture.db"))
        self.db = self.store.db
        self.repo = "https://github.com/fixture/captioner"
        self.revision = "a" * 40
        self.license, self.readme = urls(self.repo, self.revision)
        self.notice = "MIT License\nCopyright (c) 2026 Example\n\n" + MIT_TERMS
        self.projects = ProjectDiscovery(self.db, {}, telegram=(), x=())
        self.now = time.time()
        self.projects._remember([("web", self.repo)])
        self.store.editorial.set_enabled(True)

    async def test_approved_document_reaches_editorial_and_deduplicates(self):
        fetch = AsyncMock(side_effect=[
            {"revision": self.revision},
            {"url": self.license, "text": self.notice},
            {"url": self.readme, "text": "A practical AI captioning tool that exports timing as SRT.\n[MIT](LICENSE)"},
        ])
        docs = ProjectDocuments(self.db, fetch)
        with self.db:
            self.store.editorial.profiles.new_version("Practical AI", "News", "manual_edit", 1)
        self.assertEqual(await docs.verify_one(self.projects.catalog), "eligible")
        self.assertEqual(self.projects.catalog[self.repo].candidate.sources[0].url, self.readme)
        self.assertEqual(self.projects.admit(self.store.editorial), 1)
        self.assertEqual(await docs.verify_one(self.projects.catalog), "idle")
        self.assertEqual(self.projects.admit(self.store.editorial), 0)
        scoped = daily.ScopedEditorial(self.db, {}, self.projects.catalog, docs)
        work = scoped.claim_batch("fixture", 12, 0, flush=True)
        self.assertEqual(len(work), 1)
        payload, = scoped.batch_payloads(work)
        self.assertIn("exports timing as SRT", payload.text)
        self.assertTrue(payload.documented_workflow)
        raw = self.db.execute("SELECT text FROM editorial_inputs").fetchone()[0]
        self.assertNotIn("exports timing as SRT", raw)
        self.assertEqual(json.loads(raw)["sources"][0]["url"], self.readme)
        self.assertEqual(fetch.await_count, 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM recommendation_outbox").fetchone()[0], 0)
        fresh_catalog = {}
        docs.load(fresh_catalog, now=self.now + LIFETIME + 10)
        self.assertEqual(fresh_catalog, {})
        self.assertIsNone(self.db.execute("SELECT excerpt FROM project_document_checks").fetchone()[0])
        self.assertEqual(self.db.execute("SELECT state FROM editorial_jobs").fetchone()[0], "filtered")

    async def test_inferred_claim_reaches_evidence_gate_once(self):
        await self.check_focused_investigation(supported=True)

    async def test_material_gap_still_blocks_recommendation(self):
        await self.check_focused_investigation(supported=False)

    async def check_focused_investigation(self, *, supported):
        claim = "The fixture exports captions as SRT."
        follow_up = "The fixture can export WebVTT captions."
        fetch = AsyncMock(side_effect=[
            {"revision": self.revision}, {"url": self.license, "text": self.notice},
            {"url": self.readme, "text": claim + "\nAI workflow. [MIT](LICENSE)"},
        ])
        docs = ProjectDocuments(self.db, fetch)
        with self.db:
            self.store.editorial.profiles.new_version("Practical AI", "News", "manual_edit", 1)
        self.store.investigation.set_enabled(True)
        self.assertEqual(await docs.verify_one(self.projects.catalog), "eligible")
        self.assertEqual(self.projects.admit(self.store.editorial), 1)
        scoped = daily.ScopedEditorial(self.db, {}, self.projects.catalog, docs)
        work = scoped.claim_batch("fixture", 12, 0, flush=True)
        decision = Evaluation(95, 95, 90, "workflow", claim, ["Concrete result"], [claim], "investigate")
        scoped.finish_batch(work, {work[0].id: decision}, {}, Usage(), 0)
        feed = FeedStore(self.db).add(daily.DRIX)
        config = {"source_id": feed, "grant_id": 1, "began": 0}
        run = daily.ScheduledReview(self.store, {"Run": FixtureDrix}, config, self.directory, {}, {}, self.projects)

        class Analyst:
            name = "fixture"
            calls = 0

            async def research(inner, schema, instructions, payload):
                inner.calls += 1
                self.assertIn("full scope of this one-pass investigation", instructions)
                packet, = payload["evidence"]
                passage = packet["passages"][0]
                return {"new_claims": [follow_up], "findings": [{"claim_id": "C1", "assessment": "supported",
                    "reason": "Direct support." if supported else "The output format is unspecified.",
                    "evidence_needed": "" if supported else "Evidence that it exports SRT.",
                    "citations": [{"evidence_id": packet["evidence_id"],
                    "passage_id": passage["passage_id"], "relation": "support", "quality": "factual"}]}]}, Usage()

        analyst = Analyst()
        evidence = claim if supported else "The fixture exports captions to a file."
        with patch.object(daily.OfferEvidence, "_public_request",
                          AsyncMock(return_value={"url": self.readme, "title": "README", "text": evidence})):
            self.assertTrue(await run.investigate({}, analyst, set()))
            self.assertFalse(await run.investigate({}, analyst, set()))
        self.assertEqual(analyst.calls, 1)
        job, = self.db.execute("SELECT job_id FROM investigation_reports").fetchone()
        report = self.store.investigation.report(job)
        self.assertEqual([c["text"] for c in report["claims"]], [claim])
        self.assertIs(report["incomplete"], not supported)
        self.assertEqual(report["follow_up_claims"], [follow_up])
        self.assertEqual(report["claims"][0]["status"], "supported" if supported else "partially_supported")
        recommendations = Recommendations(self.db)
        recommendations.subscribe(7, True)

        async def bot_poll(_):
            notice = recommendations.claim({7})
            recommendations.finish(notice.id, "sent")

        with patch.object(daily.asyncio, "sleep", bot_poll):
            await run.deliver({}, 7)
            await run.deliver({}, 7)
        self.assertEqual(recommendations.counts(7), {"sent": 1} if supported else {})
        if supported:
            from scout import post_desk
            post_desk.initialize(self.db)
            ready, = post_desk.ready_reports(self.db, 7)
            self.assertEqual(ready[0]["id"], job)
            self.assertTrue(post_desk.writing_batch(self.db, 7)[f"report_{job}"]["draft_allowed"])

    async def test_license_restriction_stops_before_readme(self):
        fetch = AsyncMock(side_effect=[
            {"revision": self.revision},
            {"url": self.license, "text": self.notice + "\nDocumentation excluded."},
        ])
        docs = ProjectDocuments(self.db, fetch)
        self.assertIsNone(mit_notice(self.notice + "\nDocumentation excluded."))
        self.assertEqual(await docs.verify_one(self.projects.catalog), "license_unconfirmed")
        self.assertEqual(fetch.await_count, 2)
        self.assertEqual(self.projects.admit(self.store.editorial), 0)

    async def test_ambiguous_readme_and_redirect_stay_out(self):
        other = "https://github.com/fixture/other"
        self.projects._remember([("web", other)])
        license_url, readme = urls(other, self.revision)
        fetch = AsyncMock(side_effect=[
            {"revision": self.revision}, {"url": license_url, "text": self.notice},
            {"url": readme, "text": "AI docs. [MIT](LICENSE)\nREADME and docs are not covered by the MIT license."},
            {"error": "redirect_limit"},
        ])
        docs = ProjectDocuments(self.db, fetch)
        self.assertEqual(await docs.verify_one(self.projects.catalog), "scope_unclear")
        self.assertEqual(await docs.verify_one(self.projects.catalog), "redirect_limit")
        self.assertFalse(self.projects.catalog)

    async def test_daily_check_budget_and_rate_limit(self):
        rows = [(f"https://github.com/fixture/repo{i}", self.now, "weak") for i in range(4)]
        fetch = AsyncMock(return_value={"error": "rate_limited", "retry_at": self.now + 7200})
        docs = ProjectDocuments(self.db, fetch)
        docs.backlog.configure(4)
        with self.db:
            self.db.executemany("INSERT INTO project_document_checks(repository,attempted_at,status) VALUES (?,?,?)", rows)
        self.assertEqual(await docs.verify_one(self.projects.catalog), "idle")
        with self.db:
            self.db.execute("DELETE FROM project_document_checks")
        self.assertEqual(await docs.verify_one(self.projects.catalog), "rate_limited")
        self.assertEqual(await docs.verify_one(self.projects.catalog), "idle")
        self.assertEqual(fetch.await_count, 1)

    async def test_ranked_discovery_prefers_picked_and_social_projects_to_unrelated_web_links(self):
        from scout.feed_format import FeedEntry
        from scout.x_discovery import XDiscovery
        source = FeedStore(self.db)
        feed = source.add("https://hnrss.org/show")
        source.authorize(feed,"Synthetic title and link discovery",ai=False)
        source.enable(feed,True)
        irrelevant = "https://github.com/fixture/chess"
        practical = "https://github.com/fixture/caption-workflow"
        social = "https://github.com/fixture/comfyui-plugin"
        picked = "https://github.com/fixture/picked"
        source.backfill(feed,2)
        source.complete(source.reserve_poll(),(
            FeedEntry("1",irrelevant,"Chess scoring board","Never pass to model",self.now),
            FeedEntry("2",practical,"Local AI tool for automatic subtitles","Never pass to model",self.now),
        ))
        with patch.object(self.projects,"_source_links",return_value=[("telegram",social)]):
            self.projects.discover()
        discovery=XDiscovery(self.db)
        discovery.pick("123",[picked])
        search="https://github.com/fixture/automatic-transcriber"
        with self.db:
            discovery._save("124",[search],self.now+3600,picked=False,rank=22)
        self.projects.discover_x_leads()
        self.projects.discover_web((("https://hnrss.org/show",feed,1),))
        scores=self.projects.priorities
        self.assertGreater(scores[picked],scores[social])
        self.assertGreater(scores[social],scores[search])
        self.assertGreater(scores[search],scores[practical])
        self.assertNotIn(irrelevant,scores)
        docs = ProjectDocuments(self.db,AsyncMock(return_value={"error":"not_found"}))
        self.assertEqual(docs._reserve({},self.now,scores),picked)
        self.assertEqual(docs._reserve({},self.now,scores),social)
        self.assertEqual(docs._reserve({},self.now,scores),search)
        self.assertEqual(docs._reserve({},self.now,scores),practical)
        self.assertIsNone(docs._reserve({},self.now,scores))
        self.assertEqual(self.db.execute("SELECT count(*) FROM editorial_inputs").fetchone()[0],0)

    async def test_older_backlog_priority_skip_and_replay(self):
        older = "https://github.com/fixture/older-ai-tool"
        untouched = "https://github.com/fixture/older-chess"
        expired = "https://github.com/fixture/expired-ai"
        self.projects.priorities[older] = 85
        self.projects._remember([("web",older),("web",untouched),("telegram",expired)])
        with self.db:
            self.db.execute("UPDATE social_project_leads SET first_seen=?,last_seen=? WHERE repository IN (?,?)",
                            (self.now-2*86400,self.now-2*86400,older,untouched))
            self.db.execute("UPDATE social_project_leads SET last_seen=? WHERE repository=?",
                            (self.now-LEAD_LIFETIME-1,expired))
        backlog = ProjectBacklog(self.db)
        backlog.configure(2)
        self.assertNotIn(expired,{r["repository"] for r in backlog.rows()})
        key = next(r["key"] for r in backlog.rows() if r["repository"]==untouched)
        self.assertTrue(backlog.skip(123,key))
        self.assertEqual(backlog.queue(123,key),1)
        self.assertEqual(backlog.queue(123),2)
        self.assertEqual(backlog.queue(123),0)
        docs = ProjectDocuments(self.db,AsyncMock(return_value={"error":"not_found"}))
        self.assertEqual(docs.backlog.limit(),2)
        self.assertEqual(await docs.verify_one({},{}),"not_found")
        self.assertEqual(await docs.verify_one({},{}),"not_found")
        self.assertEqual(await docs.verify_one({},{}),"idle")
        self.assertEqual(docs.fetch.await_count,2)
        self.assertEqual(backlog.usage(),2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM editorial_jobs").fetchone()[0],0)
        checked = [r[0] for r in self.db.execute("SELECT repository FROM project_document_checks ORDER BY attempted_at")]
        self.assertEqual(checked[0],untouched)
        self.assertNotIn(expired,checked)
        self.assertEqual(len(set(checked)),2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM codex_calls").fetchone()[0],0)

    async def test_previous_priorities_survive_worker_restart(self):
        old = "https://github.com/fixture/captioning"
        self.projects.priorities[old] = 65
        self.projects._remember([("web",old)])
        with self.db:
            self.db.execute("UPDATE social_project_leads SET last_seen=? WHERE repository=?",(self.now-2*86400,old))
        restarted = ProjectDiscovery(self.db,{},telegram=(),x=())
        docs = ProjectDocuments(self.db,AsyncMock(return_value={"error":"not_found"}))
        self.assertEqual(await docs.verify_one(restarted.catalog,restarted.priorities),"not_found")
        self.assertEqual(self.db.execute("SELECT repository FROM project_document_checks").fetchone()[0],old)
        self.assertEqual(await docs.verify_one(restarted.catalog,restarted.priorities),"idle")

    async def test_document_preparation_continues_when_shared_ai_cap_is_spent(self):
        from scout.operations import Operations
        from scout.project_discovery import project_signals
        self.assertTrue(project_signals("https://github.com/fixture/comfyui-plugin")[0])
        with self.db:
            self.store.editorial.profiles.new_version("Useful AI","News","manual_edit",1)
        self.store.investigation.settings_update(enabled=1,auto=0)
        Operations(self.db).configure(codex_calls=1)
        with self.db:
            self.db.execute("INSERT INTO codex_calls(started_at,finished_at,outcome) VALUES (?,?,'done')",(self.now,self.now))
        self.projects.priorities[self.repo]=60
        fetch=AsyncMock(side_effect=[
            {"revision":self.revision},{"url":self.license,"text":self.notice},
            {"url":self.readme,"text":"ComfyUI workflow for editing video. [MIT](LICENSE)"}
        ])
        docs=ProjectDocuments(self.db,fetch)
        feed=FeedStore(self.db).add(daily.DRIX)
        run=daily.ScheduledReview(self.store,{"Run":FixtureDrix},{"source_id":feed,"grant_id":1,"began":0},
                                  self.directory,{}, {},self.projects)
        gate=daily.DailyGate(self.db,self.directory,probe=AsyncMock(return_value=True))
        self.assertFalse(gate.available())
        await run.prepare_documents(docs,gate,collect_only=False)
        self.assertEqual(fetch.await_count,3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM codex_calls").fetchone()[0],1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM editorial_jobs WHERE state='queued'").fetchone()[0],1)
        await run.prepare_documents(docs,gate,collect_only=False)
        self.assertEqual(fetch.await_count,3)
