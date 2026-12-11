"""Compare local memory retrieval with the saved Phase 5.1 audit. Makes no provider calls."""

import argparse
import json
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from statistics import median
from time import monotonic

from scout.editorial_memory import EditorialMemory, context_cost
from scout.research import read_candidate


def check(directory):
    def data(name):
        return json.loads((directory / name).read_text(encoding="utf-8"))

    candidates = data("candidates.json")
    prior = data("memory-private.json")
    grades = data("retrieval-audit.json")["grades_by_candidate_in_packet_order"]
    batch_size = data("results-private.json")["batch_size"]
    database = (directory / "memory-snapshot.sqlite3").resolve().as_uri()
    retained, baseline = Counter(), Counter()
    packets, examples, durations, packed_bytes = 0, 0, [], 0
    with closing(sqlite3.connect(database + "?mode=ro", uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        memory = EditorialMemory(connection)
        limits = memory.settings()
        budget = max(0, min(limits["item_budget"], limits["batch_budget"] // batch_size) - 24)
        refs = {row["id"]: row["ref"] for row in connection.execute("SELECT id, ref FROM memory_examples")}
        for index, row in enumerate(candidates, 1):
            candidate = read_candidate(row["candidate"])
            payload = json.dumps(asdict(candidate), ensure_ascii=False, sort_keys=True)
            before = dict(zip(prior[str(index)]["refs"], grades[row["id"]], strict=True))
            baseline.update(before.values())
            started = monotonic()
            packet = memory.retrieve(payload, name=candidate.name, limit=limits["example_limit"], budget=budget)
            durations.append(round((monotonic() - started) * 1000, 3))
            size = context_cost(packet)
            if size > budget:
                raise ValueError("Memory packet exceeded the existing byte budget.")
            packed_bytes += size
            picked = (packet or {}).get("examples", [])
            packets += bool(packet)
            examples += bool(picked)
            retained.update(before.get(refs[item["id"]], "not_previously_audited") for item in picked)
    metrics = {"candidates": len(candidates), "packets": packets, "candidates_with_examples": examples,
               "baseline": dict(baseline), "retained": dict(retained), "packed_bytes": packed_bytes,
               "median_ms": round(median(durations), 3)}
    return metrics, retained["direct"] == baseline["direct"] and not retained["unrelated"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study_directory", type=Path, nargs="?", default=Path("data/editorial-quality"))
    metrics, passed = check(parser.parse_args().study_directory)
    print(json.dumps(metrics, indent=2))
    raise SystemExit(0 if passed else 1)
