import asyncio
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from scout.codex_allowance import recover_allowance
from scout.codex_gate import CodexGate
from scout.investigation_worker import MockResearchProvider, run_investigations
from scout.operations import Operations, QueueFull, utc_start
from scout.providers import Evaluation, ProviderError, ProviderResult
from scout.research import read_candidate
from scout.research_progress import ResearchLimits
from scout.store import open_store


class SharedLimitsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "scout.sqlite3"

    def test_admission_cap_survives_draining_and_restart_until_utc_rollover(self):
        with open_store(self.path) as store:
            ops = Operations(store.db)
            ops.configure(admissions=1, editorial_queue=10)
            store.editorial.set_enabled(True)
            first = store.editorial.admit_fixture("One", "A new privately authored record.")
            store.editorial.complete(store.editorial.claim("mock"), ProviderResult(Evaluation(1, 1, 1, "other", "Summary", ["Reason"], [], "discard")), 0)
        with open_store(self.path) as store:
            self.assertEqual(store.editorial.admit_fixture("Same", "A new privately authored record."), (first[0], False))
            with self.assertRaises(QueueFull):
                store.editorial.admit_fixture("Two", "Another authored record.")
            with patch("scout.operations.time.time", return_value=utc_start(time.time()) + 86400):
                self.assertTrue(store.editorial.admit_fixture("Two", "Another authored record.")[1])

    def test_default_admission_capacity_is_200_and_persists(self):
        midnight = utc_start(time.time())
        with patch("scout.editorial_store.time.time", return_value=midnight + 1), open_store(self.path) as store:
            ops = Operations(store.db)
            self.assertEqual((ops.settings()["admissions"], ops.settings()["codex_calls"],
                              ops.settings()["investigations"]), (200, 0, 0))
            for number in range(200):
                self.assertTrue(store.editorial.admit_fixture("Synthetic fixture", f"Fixture number {number}")[1])
        with patch("scout.editorial_store.time.time", return_value=midnight + 1), open_store(self.path) as store:
            with self.assertRaisesRegex(QueueFull, "daily candidate"):
                store.editorial.admit_fixture("Synthetic fixture", "Fixture number 200")
            Operations(store.db).configure(admissions=201)
            self.assertTrue(store.editorial.admit_fixture("Synthetic fixture", "Fixture number 200")[1])

    def test_investigation_attempt_cap_can_be_enabled_and_removed(self):
        with open_store(self.path) as store:
            ops = Operations(store.db)
            ops.configure(investigations=1)
            research = store.investigation
            research.set_enabled(True)
            for label in ("First workflow", "Second workflow"):
                research.request_fixture(read_candidate({"name": label, "summary": f"Test of {label}."}))
            self.assertIsNotNone(research.take("mock"))
            self.assertIsNone(research.take("mock"))
            ops.configure(investigations=0)
        with open_store(self.path) as store:
            self.assertEqual(store.investigation.settings()["call_budget"], 0)
            self.assertIsNotNone(store.investigation.take("mock"))

    async def test_default_uncapped_codex_calls_are_still_accounted(self):
        now = utc_start(time.time()) + 1
        with patch("scout.codex_gate.time.time", return_value=now), open_store(self.path) as store:
            probe = AsyncMock(return_value=True)
            gate = CodexGate(store.db, self.directory, probe)
            for _ in range(16):
                async with gate.call(None):
                    pass
            self.assertEqual(probe.await_count, 16)
            self.assertEqual(store.db.execute("SELECT count(*) FROM codex_calls").fetchone()[0], 16)

    async def test_shared_lock_serializes_processes_and_day_budget_charges_retries(self):
        with open_store(self.path) as first, open_store(self.path) as other:
            Operations(first.db).configure(codex_calls=2)
            editor = CodexGate(first.db, self.directory, AsyncMock(return_value=True))
            research = CodexGate(other.db, self.directory, AsyncMock(return_value=True))
            entered, release = asyncio.Event(), asyncio.Event()

            async def editorial():
                async with editor.call(None):
                    entered.set()
                    await release.wait()

            owner = asyncio.create_task(editorial())
            await entered.wait()
            try:
                with self.assertRaisesRegex(ProviderError, "deferred"):
                    async with research.call(None):
                        self.fail("Research overlapped the editorial request")
                command = ("import fcntl,sys; f=open(sys.argv[1],'rb'); "
                           "fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)")
                child = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", command, str(editor.path)], capture_output=True)
                self.assertNotEqual(child.returncode, 0)
            finally:
                release.set()
                await owner
            with self.assertRaisesRegex(ProviderError, "temporarily"):
                async with research.call(None):
                    raise ProviderError("transient")
            with self.assertRaisesRegex(ProviderError, "deferred"):
                async with editor.call(None):
                    self.fail("Daily maximum exceeded")
            with patch("scout.codex_gate.time.time", return_value=utc_start(time.time()) + 86400):
                async with research.call(None):
                    pass
            self.assertEqual([row[0] for row in first.db.execute("SELECT outcome FROM codex_calls ORDER BY id")], ["done", "transient", "done"])

    async def test_interrupted_reservation_and_suspension_survive_process_reopen(self):
        with open_store(self.path) as store:
            Operations(store.db).configure(codex_calls=3, auto_recover=True)
            with store.db:
                store.db.execute("INSERT INTO codex_calls(started_at) VALUES (?)", (time.time(),))
            gate = CodexGate(store.db, self.directory, AsyncMock(return_value=True))
            with self.assertRaises(ProviderError):
                async with gate.call(None):
                    raise ProviderError("limit")
            self.assertEqual(store.db.execute("SELECT outcome FROM codex_calls WHERE id=1").fetchone()[0], "interrupted")
            with store.db:
                store.db.execute("UPDATE codex_suspension SET since=?", (time.time() - 600,))
        with open_store(self.path) as store:
            Operations(store.db).configure(codex_calls=0)
            gate = CodexGate(store.db, self.directory, AsyncMock(return_value=True))
            self.assertTrue(gate.blocked())
            await recover_allowance(store, self.directory, AsyncMock(return_value=False))
            self.assertTrue(gate.blocked())
            gate.probe.assert_not_awaited()
            message = await recover_allowance(store, self.directory, AsyncMock(return_value=True))
            self.assertIn("Released 1", message)
            async with gate.call(None):
                pass
            self.assertEqual(store.db.execute("SELECT count(*) FROM codex_calls").fetchone()[0], 3)

    async def test_unknown_allowance_and_changed_permission_never_reserve_inference(self):
        with open_store(self.path) as store:
            gate = CodexGate(store.db, self.directory, AsyncMock(return_value=False))
            with self.assertRaises(ProviderError):
                async with gate.call(None):
                    self.fail("Unknown allowance allowed inference")
            self.assertTrue(gate.blocked())
            with store.db:
                store.db.execute("DELETE FROM codex_suspension")
            allowed = True

            async def revoke_during_preflight(_):
                nonlocal allowed
                allowed = False
                return True

            gate.probe = revoke_during_preflight
            with gate.eligibility(lambda: allowed), self.assertRaises(ProviderError):
                async with gate.call(None):
                    self.fail("Source revoked during preflight was sent")
            self.assertEqual(store.db.execute("SELECT count(*) FROM codex_calls").fetchone()[0], 0)

    async def test_research_deferral_keeps_work_and_original_time_budget(self):
        class DeferredAnalyst:
            name = "codex"

            async def research(self, *_):
                raise ProviderError("deferred")

        with open_store(self.path) as store:
            store.investigation.set_enabled(True)
            job, _ = store.investigation.request_fixture(read_candidate({"name": "Small tool", "summary": "A local test."}))
            limits = ResearchLimits(seconds=20)
            await run_investigations(store.investigation, MockResearchProvider(), analyst=DeferredAnalyst(), limits=limits, once=True)
            self.assertEqual(store.investigation.job(job)["state"], "queued")
            self.assertEqual(store.investigation.job(job)["error"], "provider_deferred")
            expiry = store.db.execute("SELECT expires_at FROM research_sessions WHERE job_id=?", (job,)).fetchone()[0]
            paused = store.db.execute("SELECT paused_at FROM research_pauses WHERE job_id=?", (job,)).fetchone()[0]
        with open_store(self.path) as store:
            with patch("scout.research_progress.time.time", return_value=paused + 3600):
                self.assertAlmostEqual(store.investigation.progress.begin(job, limits)[1], expiry + 3600)
            self.assertEqual(store.investigation.progress.status(job)["ai_calls"], 0)
