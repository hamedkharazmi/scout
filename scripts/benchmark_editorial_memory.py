"""Measure pre-existing Codex editorial batching with and without bounded local memory."""

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from time import monotonic

from scout.codex_provider import CodexProvider
from scout.editorial_memory import context_cost
from scout.local import exclusive_use
from scout.providers import BatchItem, EvaluationInput, MockProvider, ProviderError
from scout.store import open_store


def inputs(size):
    projects = ("Nimbus", "Lumen", "Verda", "Birch", "Kite", "Obsidian", "Cedar", "Ink", "Flint", "Maple")
    return [f"Synthetic {name} workflow. A local AI tool converts sample PDF files into Markdown before building a search index. "
            "Check formatting and the number of pages supported in a small repeatable test." for name in projects[:size]]


async def benchmark(args, directory, lock):
    with open_store(directory / "scout.sqlite3") as store:
        editorial = store.editorial
        for name, text, decision in (
            ("Synthetic workflow", "A local AI tool workflow converts sample documents into Markdown with a repeatable test.", "approve"),
            ("Synthetic promotional claim", "A promotion guarantees perfect Markdown conversion from any PDF workflow.", "misleading"),
            ("Synthetic unrelated fixture", "Synthetic attendance calendar and cafeteria announcement.", "not_interesting"),
        ):
            job, _ = editorial.admit_fixture(name, text)
            editorial.review_candidate(job, 1, decision, "Local synthetic feedback fixture.")
        provider = CodexProvider(timeout=120, worker_lock=lock, data_dir=directory) if args.provider == "codex" else MockProvider()
        for size in args.sizes:
            for enabled in (False, True):
                started = monotonic()
                items = []
                for index, text in enumerate(inputs(size), 1):
                    memory = editorial.memory.retrieve(text, limit=4, budget=min(560, 2200 // size) - 24) if enabled else None
                    items.append(BatchItem(index, EvaluationInput(text, editorial.rules(), memory)))
                retrieval_ms = round((monotonic() - started) * 1000, 2)
                try:
                    result = await provider.evaluate_batch(items)
                except ProviderError as error:
                    if error.code == "limit":
                        print(json.dumps({"size": size, "memory": enabled, "error": error.code}), flush=True)
                        return
                    raise
                print(json.dumps({"size": size, "memory": enabled, "provider": args.provider,
                    "input_tokens": result.usage.input_tokens, "output_tokens": result.usage.output_tokens,
                    "cached_input_tokens": result.usage.cached_input_tokens, "elapsed_s": round(monotonic() - started, 3),
                    "preparation_ms": retrieval_ms, "context_bytes": sum(context_cost(row.payload.memory) for row in items),
                    "examples": sum(len((row.payload.memory or {}).get("examples", [])) for row in items),
                    "calls": 1, "successful": len(result.results), "errors": result.errors}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=("mock", "codex"), default="mock")
    parser.add_argument("--sizes", type=int, nargs="+", choices=range(1, 11), default=[5, 10])
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="scout-editorial-memory-") as temp, exclusive_use(Path(temp) / "scout.ai.lock") as lock:
        asyncio.run(benchmark(options, Path(temp), lock))
