import tempfile
import json
import os
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

from scout.bot import recommendation_message, send_notice
from scout.codex_allowance import included_capacity, recover_allowance
from scout.investigation_worker import MockResearchProvider
from scout.operations import CODEX_RESEARCH_HOLD, Operations, QueueFull
from scout.providers import Evaluation, ProviderError, ProviderResult
from scout.recommendations import Recommendations
from scout.research import Claim, ResearchDocument, Source, build_report
from scout.store import Channel, Post, open_store


def editorial_result(store, name, score):
    draft_id = store.editorial.stage_candidate({"name": name, "summary": f"A workflow for {name}",
        "claims": [{"text": f"{name} works offline.", "check": "features"}]})
    identifier, _ = store.editorial.submit_candidate(draft_id, 123)
    work = store.editorial.claim("mock")
    assert work.id == identifier
    store.editorial.complete(work, ProviderResult(Evaluation(score, score, score, "workflow", "Summary",
        ["Practical workflow"], [f"{name} works offline."], "investigate")), 2)
    return identifier


def report_for(job, status="supported"):
    claim = job.candidate.claims[0]
    counterstatement = "The workflow requires an internet connection."
    checked = replace(claim, supports=(claim.text,), contradicts=(counterstatement,))
    candidate = replace(job.candidate, claims=(checked, Claim("CPU throughput meets the latency target")))
    source = Source("https://example.org/docs", "official")
    document = ResearchDocument(source.url, "Synthetic manual",
                                claim.text if status == "supported" else counterstatement, time.time())
    report = build_report(candidate, [(source, document)], 0, MockResearchProvider())
    report.update(summary="Documented offline workflow", practical_value="Keep audio local",
                  limitations=["Performance needs a hands-on check"])
    return report


class OperationsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "scout.sqlite3"

    def test_operations_cli_budget_status_and_recovery_need_no_telegram_credentials(self):
        environment = {**os.environ, "SCOUT_DATA_DIR": str(self.path.parent)}
        environment.pop("SCOUT_TELEGRAM_API_ID", None)
        environment.pop("SCOUT_TELEGRAM_API_HASH", None)

        def run(*args):
            return subprocess.run([sys.executable, "-m", "scout", "ops", *args], env=environment,
                                  capture_output=True, text=True, check=True).stdout

        self.assertEqual(json.loads(run("configure", "--editorial-queue", "30"))["editorial_queue"], 30)
        self.assertEqual(json.loads(run("status"))["editorial_queue"], 30)
        self.assertEqual(json.loads(run("day"))["collected_posts"], 0)
        self.assertIn("inactive", run("recover-codex"))

    def test_editorial_duplicate_at_capacity_and_deadline_leaves_pending_work(self):
        with open_store(self.path) as store:
            ops = Operations(store.db)
            ops.configure(editorial_queue=1, deadline=time.time() - 1)
            store.editorial.set_enabled(True)
            first = store.editorial.admit_fixture("Local draft", "A fixture for the active queue.")
            self.assertEqual(store.editorial.admit_fixture("Replay", "A fixture for the active queue."), (first[0], False))
            with self.assertRaises(QueueFull):
                store.editorial.admit_fixture("Another draft", "A different fixture for the active queue.")
            self.assertIsNone(store.editorial.claim("mock"))
            self.assertEqual(store.db.execute("SELECT count(*) FROM editorial_inputs").fetchone()[0], 1)
            ops.configure(clear_deadline=True)
            self.assertEqual(store.editorial.claim("mock").id, first[0])

    def test_research_priority_and_backpressure_defer_without_marking_seen(self):
        with open_store(self.path) as store:
            ops = Operations(store.db)
            ops.configure(research_queue=1)
            store.editorial.set_enabled(True)
            low = editorial_result(store, "Local OCR", 80)
            high = editorial_result(store, "Capture foreground audio", 92)
            research = store.investigation
            research.settings_update(enabled=1, auto=1)
            research.enqueue_qualified()
            self.assertIsNone(research.editorial_job(low))
            self.assertIsNotNone(research.editorial_job(high))
            self.assertIsNone(store.db.execute("SELECT 1 FROM investigation_editorial_seen WHERE editorial_id=?", (low,)).fetchone())
            with self.assertRaises(QueueFull):
                research.request_editorial(low, "manual request")
            work = research.take("mock")
            research.complete(work, report_for(work), 4)
            research.enqueue_qualified()
            self.assertIsNotNone(research.editorial_job(low))

    async def test_recommendation_round_trip_replay_and_uncertain_recovery(self):
        with open_store(self.path) as store:
            store.editorial.set_enabled(True)
            editorial = editorial_result(store, "Offline captions", 92)
            ctl = store.investigation
            ctl.set_enabled(True)
            job, _ = ctl.request_editorial(editorial, None)
            notices = Recommendations(store.db)
            notices.subscribe(123, True)
            work = ctl.take("mock")
            ctl.complete(work, report_for(work), 4)
            item = notices.claim(frozenset({123}))
            self.assertEqual(item.job_id, job)
            body, buttons = recommendation_message(item)
            bot = AsyncMock()
            await send_notice(bot, item, body, notices.finish, reply_markup=buttons)
            self.assertIn("Keep audio local", body)
            self.assertIn("1 supported", body)
            self.assertIn("CPU throughput meets the latency target", body)
            self.assertIn("https://example.org/docs", body)
            self.assertTrue(bot.send_message.call_args.kwargs["protect_content"])
            self.assertIn(f"investigation:decision:{job}:hands_on", [b.callback_data for row in buttons.inline_keyboard for b in row])
            ctl.complete(work, report_for(work), 4)
            deeper, _ = ctl.request_deeper(job)
            work = ctl.take("mock")
            self.assertEqual(work.id, deeper)
            ctl.complete(work, report_for(work), 4)
            self.assertIsNone(notices.claim(frozenset({123})))
            self.assertEqual(notices.counts(123), {"sent": 1})
            other = editorial_result(store, "Local transcription", 90)
            ctl.request_editorial(other, None)
            work = ctl.take("mock")
            ctl.complete(work, report_for(work), 4)
            item = notices.claim(frozenset({123}))
            self.assertIsNotNone(item)
        with open_store(self.path) as store:
            notices = Recommendations(store.db)
            notices.recover()
            self.assertIsNone(notices.claim(frozenset({123})))
            self.assertEqual(notices.counts(123), {"sent": 1, "uncertain": 1})

    def test_recommendations_require_opt_in_support_and_current_allowlist(self):
        with open_store(self.path) as store:
            store.editorial.set_enabled(True)
            ctl = store.investigation
            ctl.set_enabled(True)
            notices = Recommendations(store.db)
            for name, status in (("Before opting in", "supported"), ("Contradiction", "contradicted"), ("After opting in", "supported")):
                job = editorial_result(store, name, 90)
                ctl.request_editorial(job, None)
                work = ctl.take("mock")
                ctl.complete(work, report_for(work, status), 4)
                notices.subscribe(123, True)
            self.assertEqual(notices.counts(123), {"pending": 1})
            self.assertIsNone(notices.claim(frozenset({456})))
            self.assertEqual(notices.counts(123), {"skipped": 1})

    def test_daily_collection_counts_first_insertion_and_preprocessing(self):
        with open_store(self.path) as store:
            now = datetime.now(UTC)
            store.select_source(Channel(1, "Test channel", None), 0)
            item = Post(1, 1, now, "Record", "https://t.me/example/1", (), None)
            store.save_posts((item,))
            store.save_posts((item,))
            store.control.record_error("A harmless test error.")
            store.editorial.set_enabled(True)
            store.editorial.set_exclusions(["exclude"])
            store.editorial.admit_fixture("Local draft", "Exclude this fixture.")
            self.assertIsNone(store.editorial.claim("mock"))
            counts = Operations(store.db).daily(now.date())
            self.assertEqual((counts["collected_posts"], counts["collection_error_events"], counts["prefiltered"]), (1, 1, 1))

    async def test_recovery_preserves_active_holds_without_positive_included_allowance(self):
        with open_store(self.path) as store:
            store.editorial.set_enabled(True)
            store.editorial.admit_fixture("Local draft", "A fixture placed on provider hold.")
            work = store.editorial.claim("codex")
            store.editorial.fail(work, ProviderError("limit"), 2)
            store.investigation.set_enabled(True)
            store.db.execute("UPDATE editorial_calls SET finished_at=? WHERE id=?", (time.time() - 600, work.call_id))
            store.db.execute("INSERT INTO investigation_holds VALUES (?,?)", (CODEX_RESEARCH_HOLD, time.time() - 1))
            store.db.commit()
            probe = AsyncMock(return_value=False)
            await recover_allowance(store, self.path.parent, probe)
            probe.assert_not_awaited()
            Operations(store.db).configure(auto_recover=True)
            await recover_allowance(store, self.path.parent, probe)
            self.assertTrue(store.investigation.on_hold(CODEX_RESEARCH_HOLD))
            self.assertEqual(store.editorial.provider_hold("codex"), "limit")
            summary = await recover_allowance(store, self.path.parent, AsyncMock(return_value=True))
            self.assertIn("Released 2", summary)
            self.assertFalse(store.investigation.on_hold(CODEX_RESEARCH_HOLD))
            self.assertIsNone(store.editorial.provider_hold("codex"))
            self.assertEqual(store.editorial.status()["queued"], 1)

    def test_meter_must_confirm_both_included_windows_and_no_credits(self):
        rate = {"primary": {"usedPercent": 87}, "secondary": {"remainingPercent": 45}, "credits": {"hasCredits": False}}
        self.assertTrue(included_capacity({"rateLimits": rate}))
        self.assertFalse(included_capacity({"rateLimits": {**rate, "secondary": {"remainingPercent": 0}}}))
        self.assertFalse(included_capacity({"rateLimits": {**rate, "credits": {"hasCredits": True}}}))
        self.assertFalse(included_capacity({"rateLimits": {"primary": rate["primary"]}}))
