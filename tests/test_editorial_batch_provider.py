import json
import unittest
from pathlib import Path

from scout.codex_provider import CodexProvider
from scout.providers import BatchItem, DEFAULT_RULES, EvaluationInput, MockProvider, ProviderError


def item(identifier: int, text: str) -> BatchItem:
    return BatchItem(identifier, EvaluationInput(text, DEFAULT_RULES))


class BatchProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_mock_batch_matches_single_results_stably(self):
        provider = MockProvider()
        entries = [item(4, "Open source AI tool on GitHub"), item(9, "Sponsored announcement buy now")]
        first = await provider.evaluate_batch(entries)
        second = await provider.evaluate_batch(entries)
        self.assertEqual(first, second)
        self.assertEqual(first.results[4], (await provider.evaluate(entries[0].payload)).evaluation)
        self.assertEqual(first.results[9], (await provider.evaluate(entries[1].payload)).evaluation)
        self.assertEqual(first.errors, {})

    async def _codex_with_response(self, response):
        provider = object.__new__(CodexProvider)
        provider.checked = True
        import asyncio
        provider.check_lock = asyncio.Lock()
        provider.timeout = 1
        provider.worker_lock = None

        async def fake_run(args, directory, timeout, prompt=None):
            if "--output-schema" in args:
                schema_path = directory / Path(args[args.index("--output-schema") + 1])
                schema = json.loads(schema_path.read_text())
                self.assertEqual(schema["properties"]["evaluations"]["type"], "array")
                self.assertEqual(prompt.count(b"editorial_priorities"), 1)
                self.assertEqual(prompt.count(b"editorial_depriorities"), 1)
                self.assertEqual(prompt.count(b'"id": 1'), 1)
                result_path = directory / Path(args[args.index("--output-last-message") + 1])
                result_path.write_text(json.dumps({"evaluations": response}))
            return 0, b'{"type":"turn.completed"}\n', b""

        provider._run = fake_run
        return provider

    @staticmethod
    def valid_result(summary="Useful open source tool"):
        return {
            "relevance_score": 80, "usefulness_score": 70, "novelty_score": 50,
            "category": "tool", "summary": summary, "reasons": ["Practical tool."],
            "claims": [], "next_action": "review",
        }

    async def test_duplicate_id_invalidates_that_id_but_keeps_others(self):
        provider = await self._codex_with_response([
            {"id": 1, "evaluation": self.valid_result()},
            {"id": 1, "evaluation": self.valid_result("another")},
            {"id": 2, "evaluation": self.valid_result()},
            {"id": 999, "evaluation": self.valid_result()},
        ])
        result = await provider.evaluate_batch([item(1, "one"), item(2, "two")])
        self.assertEqual(set(result.results), {2})
        self.assertEqual(result.errors, {1: "invalid_output"})

    async def test_missing_malformed_and_partial_entries_are_per_item_errors(self):
        provider = await self._codex_with_response([
            {"id": 1, "evaluation": self.valid_result()},
            {"id": 2, "evaluation": {"summary": "broken"}},
            {"id": "3", "evaluation": self.valid_result()},
        ])
        result = await provider.evaluate_batch([item(1, "one"), item(2, "two"), item(3, "three"), item(4, "four")])
        self.assertEqual(set(result.results), {1})
        self.assertEqual(result.errors, {2: "invalid_output", 3: "invalid_output", 4: "invalid_output"})

    async def test_malformed_overall_response_fails_every_requested_id(self):
        provider = await self._codex_with_response({"id": 1, "evaluation": self.valid_result()})
        result = await provider.evaluate_batch([item(1, "one"), item(2, "two")])
        self.assertEqual(result.results, {})
        self.assertEqual(result.errors, {1: "invalid_output", 2: "invalid_output"})


if __name__ == "__main__":
    unittest.main()
