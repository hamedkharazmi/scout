import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scout.codex_provider import CodexProvider
from scout.editorial_worker import run_worker
from scout.providers import BatchResult, EvaluationInput, MockProvider, Usage
from scout.store import open_store


class EditorialOperationsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "scout.sqlite3"

    async def test_wait_then_commit_partial_call_and_retry_only_missing_item(self):
        class Partial(MockProvider):
            async def evaluate_batch(self, items):
                first, second = items
                value = await self.evaluate(first.payload)
                return BatchResult({first.identifier: value.evaluation}, {second.identifier: "invalid_output"}, Usage(100, 20, 0))

        with open_store(self.db) as store:
            editorial = store.editorial
            editorial.set_enabled(True)
            with patch("scout.editorial_store.time.time", return_value=100):
                one, _ = editorial.admit_fixture("one", "Synthetic practical tutorial.")
                self.assertEqual(editorial.claim_batch("mock", 2, 20), ())
            with patch("scout.editorial_store.time.time", return_value=121):
                self.assertEqual(len(editorial.claim_batch("mock", 2, 20)), 1)
                editorial.recover()
                two, _ = editorial.admit_fixture("two", "Synthetic open-source tutorial.")
                await run_worker(editorial, Partial(), 1, batch_size=2, once=True)
                self.assertEqual([result["id"] for result in editorial.results(10)], [one])
                self.assertEqual(editorial.calls(1)[0]["item_count"], 2)
                self.assertEqual(editorial.usage_today()["input_tokens"], 100)
            with patch("scout.editorial_store.time.time", return_value=140):
                await run_worker(editorial, MockProvider(), 1, batch_size=5, once=True)
                self.assertEqual({result["id"] for result in editorial.results(10)}, {one, two})
                self.assertEqual(editorial.calls(1)[0]["item_count"], 1)

    def test_daily_budgets_allow_only_one_metered_call_across_midnight(self):
        with open_store(self.db) as store:
            editorial = store.editorial
            editorial.set_enabled(True)
            editorial.set_budgets(1, 100)
            for n in range(3):
                editorial.admit_fixture(str(n), f"Synthetic tutorial {n}")
            with patch("scout.editorial_store.time.time", return_value=86_399):
                batch = editorial.claim_batch("mock", 2, 0)
                self.assertEqual(len(batch), 2)
                self.assertEqual(editorial.budget_block(), "daily call budget")
            with patch("scout.editorial_store.time.time", return_value=86_400):
                self.assertEqual(editorial.budget_block(), "waiting for metered call")
                self.assertEqual(editorial.claim_batch("mock", 2, 0), ())
                editorial.recover()
                self.assertEqual(editorial.budget_block(), None)
                self.assertEqual(len(editorial.claim_batch("mock", 2, 0)), 2)

    def test_reported_token_budget_and_opt_in_exclusions(self):
        with open_store(self.db) as store:
            ctl = store.editorial
            ctl.set_enabled(True)
            ctl.set_budgets(None, 100)
            ctl.set_exclusions(["SPONSORED FIXTURE"])
            ignored, _ = ctl.admit_fixture("omit", "Sponsored Fixture offer.")
            accepted, _ = ctl.admit_fixture("eval", "AI tutorial with a useful example.")
            self.assertEqual(ctl.admit_fixture("duplicate", "AI tutorial with a useful example."), (accepted, False))
            self.assertNotEqual(ignored, accepted)
            ctl.admit_fixture("pending", "A promising discovery.")
            pending = ctl.claim_batch("mock", 1, 0)
            self.assertEqual(pending[0].id, accepted)
            ctl.finish_batch(pending, {}, {accepted: "unexpected"}, Usage(100, 5), 52)
            self.assertEqual(ctl.budget_block(), "daily token budget")
            self.assertEqual(ctl.claim_batch("mock", 1, 0), ())
            self.assertEqual(ctl.usage_today()["filtered"], 1)
            self.assertEqual(ctl.usage_today()["calls"], 1)

    def test_old_resume_confirmation_does_not_clear_new_hold(self):
        with open_store(self.db) as store:
            ctl = store.editorial
            ctl.set_enabled(True)
            job_id, _ = ctl.admit_fixture("fixture", "Synthetic limit hold.")
            for _ in range(2):
                claimed = ctl.claim_batch("codex", 1, 0)
                ctl.finish_batch(claimed, {}, {job_id: "limit"}, Usage(), 1, "limit")
                generation = ctl.limit_generation("codex")
                self.assertFalse(ctl.resume_limit("codex", generation - 1))
                self.assertTrue(ctl.resume_limit("codex", generation))
            self.assertEqual(ctl.status()["queued"], 1)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("bwrap"), "bubblewrap")
    async def test_process_can_see_only_the_designated_credential_and_workspace(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            account, workspace, data = (base / name for name in ("account", "work", "data"))
            for directory in (account, workspace, data):
                directory.mkdir(mode=0o700)
            for file in (account / "auth.json", account / "other-token", data / "canary"):
                file.touch(mode=0o600)
            binary = base / "codex"
            shutil.copy2(sys.executable, binary)
            shutil.copy2(sys.executable, base / "codex-code-mode-host")
            with patch.dict(os.environ, {"SCOUT_CODEX_BIN": str(binary), "SCOUT_CODEX_HOME": str(account)}):
                provider = CodexProvider(data_dir=data)
                source = (
                    "import os; from pathlib import Path\n"
                    "assert Path('/account/auth.json').is_file()\n"
                    "assert not Path('/account/other-token').exists()\n"
                    f"assert not Path({str(data / 'canary')!r}).exists()\n"
                    "assert not os.access('/account/auth.json', os.W_OK)\n"
                    "assert Path('/program/codex-code-mode-host').is_file()\n"
                    "assert not os.access('/program/codex-code-mode-host', os.W_OK)\n"
                    "Path('/work/inside').touch()\n"
                )
                code, _, stderr = await provider._run(["-c", source], workspace, 3)
                if b"bwrap:" in stderr:
                    self.skipTest("kernel user namespaces are unavailable")
                self.assertEqual(code, 0, stderr)
                self.assertTrue((workspace / "inside").exists())
