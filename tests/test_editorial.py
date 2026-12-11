import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import patch

from scout.codex_provider import CodexProvider, failure_code, parse_events
from scout.editorial_worker import run_worker
from scout.local import ScoutError, exclusive_use
from scout.providers import EvaluationInput, DEFAULT_RULES, MockProvider, ProviderError, ProviderResult, Usage, valid_evaluation
from scout.store import open_store


class EditorialTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "scout.sqlite3"

    async def test_default_closed_and_duplicates_track_rules_snapshot(self):
        with open_store(self.db) as store:
            editorial = store.editorial
            first, created = editorial.admit_fixture("sample.txt", "Synthetic open-source workflow tutorial.")
            self.assertTrue(created)
            self.assertEqual(editorial.admit_fixture("copy.txt", "Synthetic open-source workflow tutorial."), (first, False))
            self.assertIsNone(editorial.claim("mock"))
            self.assertEqual(editorial.update_rule("priorities", "fixture example"), 2)
            second, created = editorial.admit_fixture("copy.txt", "Synthetic open-source workflow tutorial.")
            self.assertNotEqual(first, second)
            self.assertTrue(created)
            editorial.set_enabled(True)
            old = editorial.claim("mock")
            self.assertEqual(old.payload.rules.version, 1)
            editorial.recover()
            await run_worker(editorial, MockProvider(), 2, once=True)
            self.assertEqual(editorial.status()["completed"], 2)
            self.assertEqual(sorted(row["rule_version"] for row in editorial.results(5)), [1, 2])
            self.assertEqual(len(editorial.attempts(5)), 3)
            self.assertEqual(editorial.attempts(5)[-1]["error"], "interrupted")

    async def test_provider_hold_retry_and_recorded_usage(self):
        class LimitedProvider(MockProvider):
            async def evaluate(self, item):
                raise ProviderError("limit", Usage(80, 3, 5))

        with open_store(self.db) as store:
            ctl = store.editorial
            first, _ = ctl.admit_fixture("one.txt", "First synthetic text.")
            ctl.admit_fixture("two.txt", "Second synthetic text.")
            ctl.set_enabled(True)
            await run_worker(ctl, LimitedProvider(), 1, batch_size=1, once=True)
            self.assertEqual(ctl.provider_hold("mock"), "limit")
            self.assertEqual(ctl.status()["queued"], 2)
            self.assertEqual(ctl.attempts(2)[0]["input_tokens"], 80)
            self.assertEqual(ctl.failed_jobs(2), [])
            self.assertTrue(ctl.resume_limit("mock"))
            self.assertFalse(ctl.resume_limit("mock"))
            await run_worker(ctl, MockProvider(), 1, once=True)
            self.assertEqual(ctl.status()["completed"], 2)

    async def test_transient_failures_back_off_and_stop_at_attempt_budget(self):
        class Unavailable(MockProvider):
            async def evaluate(self, item):
                raise ProviderError("timeout")

        with open_store(self.db) as store:
            ctl = store.editorial
            ctl.admit_fixture("fixture.txt", "Synthetic")
            ctl.set_enabled(True)
            for expected in (1, 2, 3):
                with patch("scout.editorial_store.time.time", return_value=expected * 100):
                    await run_worker(ctl, Unavailable(), 1, once=True)
                self.assertEqual(len(ctl.attempts(9)), expected)
            self.assertEqual(ctl.failed_jobs(1)[0]["error"], "timeout")

    async def test_worker_limits_local_concurrency_and_persists_only_one_result(self):
        class BoundedProvider(MockProvider):
            active = 0
            peak = 0

            async def evaluate(self, item):
                self.active += 1
                self.peak = max(self.peak, self.active)
                await asyncio.sleep(0.02)
                self.active -= 1
                result = await super().evaluate(item)
                return ProviderResult(result.evaluation, Usage(10, 2, 0))

        with open_store(self.db) as store:
            ctl = store.editorial
            for index in range(5):
                ctl.admit_fixture("fixture.txt", f"Synthetic fixture {index}.")
            ctl.set_enabled(True)
            provider = BoundedProvider()
            await run_worker(ctl, provider, 2, batch_size=1, once=True)
            self.assertEqual((provider.peak, ctl.status()["completed"]), (2, 5))
            self.assertTrue(all(row["output_tokens"] == 2 for row in ctl.results(5)))

    async def test_invalid_provider_unicode_is_rejected_before_persistence(self):
        sample = asdict((await MockProvider().evaluate(EvaluationInput("synthetic", DEFAULT_RULES))).evaluation)
        for field, value in (("summary", "\ud800"), ("reasons", ["\ud800"]), ("claims", ["\ud800"])):
            with self.subTest(field=field), self.assertRaises(ProviderError):
                valid_evaluation({**sample, field: value})

    async def test_malformed_result_fails_one_job_and_worker_continues(self):
        class SometimesInvalid(MockProvider):
            async def evaluate(self, item):
                result = await super().evaluate(item)
                if item.text == "invalid fixture":
                    return replace(result, evaluation=replace(result.evaluation, summary="\ud800"))
                return result

        with open_store(self.db) as store:
            ctl = store.editorial
            bad_id, _ = ctl.admit_fixture("bad.txt", "invalid fixture")
            good_id, _ = ctl.admit_fixture("good.txt", "valid fixture")
            ctl.set_enabled(True)
            await run_worker(ctl, SometimesInvalid(), 1, batch_size=1, once=True)
            self.assertEqual(ctl.results(1)[0]["id"], good_id)
            self.assertEqual(ctl.failed_jobs(1)[0]["id"], bad_id)
            self.assertEqual(ctl.failed_jobs(1)[0]["error"], "invalid_output")

    def test_collected_telegram_post_is_never_added_to_editorial_queue(self):
        with open_store(self.db) as store:
            store.db.execute("INSERT INTO telegram_sources (channel_id,title,checkpoint) VALUES (1,'fixture',0)")
            store.db.execute("INSERT INTO telegram_posts VALUES (1,1,'2026-12-11','synthetic','','[]',NULL)")
            store.db.commit()
            store.editorial.set_enabled(True)
            self.assertIsNone(store.editorial.claim("mock"))


class CodexTests(unittest.IsolatedAsyncioTestCase):
    def test_events_reject_tools_validate_usage_and_sanitize_errors(self):
        done = {"type": "turn.completed", "usage": {"input_tokens": 17, "output_tokens": 9, "cached_input_tokens": -1}}
        completed = parse_events(json.dumps(done).encode())
        self.assertEqual(completed, (Usage(17, 9), True, []))
        for kind in ("command_execution", "mcp_tool_call", "web_search", "file_change"):
            with self.subTest(kind=kind), self.assertRaisesRegex(ProviderError, "unexpected tool action"):
                parse_events(json.dumps({"type": "item.started", "item": {"type": kind}}).encode())
        self.assertEqual(failure_code(b"401 unauthorized", []), "authentication")
        self.assertEqual(failure_code(b"429", []), "limit")
        self.assertEqual(failure_code(b"503", []), "transient")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux exec guard")
    async def test_deadline_cleans_up_a_descendant_after_its_parent_exits(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {
            "SCOUT_CODEX_BIN": sys.executable, "SCOUT_BOT_TOKEN": "synthetic", "OPENAI_API_KEY": "synthetic",
        }), patch("scout.codex_provider.CodexIsolation") as isolation:
            isolation.return_value.command.side_effect = lambda _path, args: [sys.executable, *args]
            provider = CodexProvider()
            self.assertNotIn("SCOUT_BOT_TOKEN", provider.environment)
            self.assertNotIn("OPENAI_API_KEY", provider.environment)
            path = Path(directory)
            # The shell-free fixture's forked descendant would keep stdout open.
            program = ("import os,time; from pathlib import Path\n"
                       "if os.fork() == 0:\n time.sleep(1); Path('leak').touch()\n")
            code, _, _ = await provider._run(["-c", program], path, 3)
            self.assertEqual(code, 0)
            with self.assertRaisesRegex(ProviderError, "deadline"):
                await provider._run(["-c", "import time; time.sleep(10)"], path, 0.15)
            await asyncio.sleep(1)
            self.assertFalse((path / "leak").exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux exec guard")
    async def test_guard_cleans_up_interrupted_worker_before_releasing_its_lock(self):
        program = """
import asyncio, sys
from pathlib import Path
from unittest.mock import patch
from scout.codex_provider import CodexProvider
from scout.local import exclusive_use
async def execute():
    directory = Path(sys.argv[1])
    with exclusive_use(directory / 'worker.lock') as lock, patch('scout.codex_provider.CodexIsolation') as isolation:
        isolation.return_value.command.side_effect = lambda _path, args: [sys.executable, *args]
        provider = CodexProvider(worker_lock=lock)
        await provider._run(['-c', "import time; from pathlib import Path; "
                                  "Path('ready').touch(); time.sleep(2); Path('late').touch()"],
                            directory, 30)
asyncio.run(execute())
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            process = subprocess.Popen(
                [sys.executable, "-c", program, directory],
                env={**os.environ, "SCOUT_CODEX_BIN": sys.executable},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 6
                while not (path / "ready").exists() and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                self.assertTrue((path / "ready").exists())
                process.kill()
                process.wait(timeout=3)
                deadline = time.monotonic() + 5
                while True:
                    try:
                        with exclusive_use(path / "worker.lock"):
                            break
                    except ScoutError:
                        self.assertLess(time.monotonic(), deadline)
                        await asyncio.sleep(0.05)
                await asyncio.sleep(2)
                self.assertFalse((path / "late").exists())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
