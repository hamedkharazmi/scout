"""Seed and verify an isolated Scout worker recovery drill."""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from scout.research import Candidate, Claim
from scout.store import open_store


def seed(path):
    if path.exists() or path.is_symlink() or any(path.parent.iterdir()):
        raise ValueError("Use an empty private directory for the restart drill.")
    with open_store(path) as store:
        editorial, research = store.editorial, store.investigation
        editorial.set_enabled(True)
        research.set_enabled(True)
        draft = editorial.stage_candidate({"name": "Synthetic restart check", "summary": "Try a practical AI tool workflow."})
        job, created = editorial.submit_candidate(draft, 123)
        if not created or editorial.submit_candidate(draft, 123) != (job, False) or editorial.claim("mock").id != job:
            raise RuntimeError("Editorial reservation or duplicate submission check failed.")
        candidate = Candidate("Synthetic document check", "Investigate a synthetic fixture.",
                              (Claim("The synthetic tool supports offline mode.", "features"),))
        job, created = research.request_fixture(candidate, "restart-drill")
        if not created or research.request_fixture(candidate, "restart-drill") != (job, False) or research.take("public").id != job:
            raise RuntimeError("Research reservation or duplicate request check failed.")
    print("Seeded one unfinished editorial job and one unfinished investigation.")


def verify(path):
    if not path.is_file():
        raise ValueError("The restart drill database is missing.")
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        counts = {}
        for table in ("editorial_jobs", "editorial_results", "investigation_jobs", "investigation_reports"):
            counts[table] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        counts["interrupted_editorial_reservations"] = db.execute(
            "SELECT count(*) FROM editorial_calls WHERE error='interrupted'"
        ).fetchone()[0]
        counts["interrupted_research_reservations"] = db.execute(
            "SELECT count(*) FROM investigation_attempts WHERE error='interrupted'"
        ).fetchone()[0]
    print(json.dumps(counts, indent=2))
    if any(value != 1 for value in counts.values()):
        raise RuntimeError("Restart drill did not recover exactly one result per job.")
    print("Worker recovery and deduplication passed.")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("seed", "verify"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        (seed if args.action == "seed" else verify)(args.directory / "scout.sqlite3")
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.exit(1, f"{exc}\n")
