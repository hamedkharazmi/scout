"""Run the Phase 4.2 dataset through Scout's actual queues and bot views."""

import argparse
import asyncio
import csv
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.types import Chat, Message, Update, User

from scout.bot import candidate_page, investigation_page, make_dispatcher
from scout.codex_provider import CodexProvider
from scout.editorial_worker import run_worker
from scout.investigation_worker import PublicResearchProvider, run_investigations
from scout.local import ScoutError, exclusive_use
from scout.research import Candidate, read_candidate
from scout.research_progress import ResearchLimits
from scout.store import open_store
from scout.tavily import TavilySearch

DATASET = Path(__file__).resolve().parents[1] / "fixtures/phase42-pilot.json"
SIMULATED_USER = 900000042


async def pilot(store, data_dir, locks, args):
    rows = json.loads(DATASET.read_text())
    study = {}
    start = time.monotonic()
    editorial, research = store.editorial, store.investigation
    if editorial.status()["queued"] or editorial.status()["running"] or research.status()["queued"] or research.status()["running"]:
        raise ScoutError("Use a database with idle editorial and investigation queues.")
    previous_exclusions, previous_editorial, previous_research = editorial.exclusions(), editorial.status(), research.settings()
    prior_calls = store.db.execute("SELECT coalesce(max(id), 0) FROM editorial_calls").fetchone()[0]
    try:
        editorial.set_exclusions([*previous_exclusions, "pilot-control promotional-only"])
        editorial.set_enabled(True)
        research.settings_update(enabled=1, auto=1, call_budget=50, request_budget=80)
        dispatcher = make_dispatcher(store.control, 1000, frozenset({SIMULATED_USER}))
        transport = AsyncMock(return_value=True)
        async with Bot("1000:synthetic") as bot:
            with patch.object(Bot, "__call__", transport):
                for index, row in enumerate(rows, 1):
                    draft = editorial.stage_candidate(row["candidate"])
                    message = Message(message_id=index, date=datetime.now(UTC), chat=Chat(id=SIMULATED_USER, type="private"),
                                      text=f"/submit_candidate {draft}", from_user=User(id=SIMULATED_USER, is_bot=False, first_name="Pilot fixture"))
                    await dispatcher.feed_update(bot, Update(update_id=index, message=message))
                    job = store.db.execute("SELECT job_id FROM candidate_drafts WHERE id = ?", (draft,)).fetchone()[0]
                    assert job
                    study[row["id"]] = {"candidate": row["candidate"]["name"], "editorial_id": job}
                await dispatcher.feed_update(bot, Update(update_id=len(rows) + 1, message=message))
                assert store.db.execute("SELECT count(*) FROM candidate_drafts WHERE job_id IN (%s)" %
                                        ",".join("?" for _ in study),
                                        [item["editorial_id"] for item in study.values()]).fetchone()[0] == len(rows)
        print(f"Admitted {len(study)} pilot candidates through simulated private Bot API updates.", flush=True)
        await run_worker(editorial, CodexProvider(worker_lock=locks[0], data_dir=data_dir), 1, once=True, batch_size=5)
        print(f"Editorial drain finished in {time.monotonic() - start:.1f}s.", flush=True)
        allowed = []
        for row in rows:
            candidate = read_candidate(row["candidate"])
            allowed.extend(source for source in candidate.sources if source.kind == "official")
        catalog = Candidate("Pilot reviewed upstream documents", "Individually selected public project documents.",
                            (), (), tuple({source.url: source for source in allowed}.values()))
        public = PublicResearchProvider(["raw.githubusercontent.com"], [catalog])
        search = {"off": None, "github": public, "tavily": TavilySearch(store.db)}[args.search]
        analyst = CodexProvider(worker_lock=locks[1], data_dir=data_dir)
        await run_investigations(research, public, once=True, analyst=analyst, search=search, limits=ResearchLimits())
        for value in study.values():
            editorial_id = value["editorial_id"]
            details = editorial.candidate_review(editorial_id)
            value.update({key: details[key] for key in ("state", "evaluation", "error")})
            value["editorial_view"] = candidate_page(store.control, editorial_id)[0]
            investigation = store.db.execute("""SELECT j.id, j.state, j.error, r.report,
                (SELECT sum(duration_ms) FROM investigation_attempts WHERE job_id = j.id) AS duration_ms
                FROM investigation_jobs j LEFT JOIN investigation_reports r ON r.job_id = j.id
                WHERE j.editorial_id = ? ORDER BY j.id DESC LIMIT 1""", (editorial_id,)).fetchone()
            if investigation:
                value["investigation"] = dict(investigation)
                value["investigation"]["report"] = json.loads(investigation["report"] or "null")
                if investigation["state"] == "done":
                    value["review_view"] = investigation_page(store.control, f"report:{investigation['id']}")[0]
                    assert len(value["review_view"]) <= 4096
        calls = [dict(row) for row in store.db.execute("SELECT * FROM editorial_calls WHERE id > ?", (prior_calls,))]
        with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as out:
            json.dump({"duration_seconds": round(time.monotonic() - start, 3), "search": args.search,
                       "editorial_calls": calls, "cases": study}, out, ensure_ascii=False, indent=2)
        print(f"Pilot recorded {len(study)} cases in {time.monotonic() - start:.1f}s.", flush=True)
    finally:
        editorial.set_exclusions(previous_exclusions)
        editorial.set_enabled(bool(previous_editorial["enabled"]))
        research.settings_update(**{k: previous_research[k] for k in ("enabled", "auto", "call_budget", "request_budget")})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--search", choices=("off", "github", "tavily"), default="off")
    parser.add_argument("--score", type=Path, help="score saved results with operator reference labels")
    parser.add_argument("--labels", type=Path, default=DATASET.with_name("phase42-human-review.csv"))
    args = parser.parse_args()
    if args.score:
        with args.labels.open(encoding="utf-8", newline="") as source:
            score = score_review(json.loads(args.score.read_text(encoding="utf-8"))["cases"], list(csv.DictReader(source)))
        print(json.dumps(score, indent=2))
        return
    if args.data_dir is None or args.output is None:
        parser.error("A pilot run requires --data-dir and --output.")
    if args.output.exists():
        parser.error("Use a new output file.")
    data_dir = args.data_dir.expanduser().resolve()
    with exclusive_use(data_dir / "scout.ai.lock") as first, exclusive_use(data_dir / "scout.research.lock") as second:
        with open_store(data_dir / "scout.sqlite3") as store:
            asyncio.run(pilot(store, data_dir, (first, second), args))


def score_review(cases, review):
    if len({row["candidate_id"] for row in review}) != len(review):
        raise ScoutError("Each pilot candidate must have at most one reference row.")
    matrix, research_matrix = dict(tp=0, fp=0, fn=0, tn=0), dict(tp=0, fp=0, fn=0, tn=0)
    claim_matches, claim_total, missing_claims = 0, 0, 0
    usefulness, relevance = [], []
    for row in review:
        case = cases[row["candidate_id"]]
        answer = row["editorial_accept"].strip().lower()
        if answer in {"accept", "reject"} and case["state"] in {"done", "filtered"}:
            predicted = case["state"] == "done" and case["evaluation"]["next_action"] != "discard"
            add_comparison(matrix, predicted, answer == "accept")
        requested = row["needs_investigation"].strip().lower()
        if requested in {"yes", "no"}:
            add_comparison(research_matrix, bool(case.get("investigation")), requested == "yes")
        expected = [entry.strip() for entry in row["claim_verdicts"].lower().split("|") if entry.strip()]
        report = (case.get("investigation", {}).get("report") or {})
        actual = [item["status"] for item in report.get("claims", [])] if report.get("verification_method") == "ai_and_document_review" else []
        for position, expected_status in enumerate(expected):
            if expected_status == "skip":
                continue
            if position >= len(actual):
                missing_claims += 1
                continue
            claim_total += 1
            claim_matches += actual[position] == expected_status
        for field, bucket in (("evidence_relevance", relevance), ("practical_usefulness", usefulness)):
            value = row[field].strip()
            if value.isdecimal() and 1 <= int(value) <= 5:
                bucket.append(int(value))
    return {"editorial_confusion": matrix if sum(matrix.values()) else None,
            "investigation_confusion": research_matrix if sum(research_matrix.values()) else None,
            "claim_matches": claim_matches if claim_total else None, "claim_labels_scored": claim_total,
            "claim_labels_without_analysis": missing_claims,
            "evidence_relevance_mean": mean(relevance) if relevance else None,
            "practical_usefulness_mean": mean(usefulness) if usefulness else None}


def add_comparison(matrix, predicted, expected):
    matrix[("t" if predicted == expected else "f") + ("p" if predicted else "n")] += 1


if __name__ == "__main__":
    main()
