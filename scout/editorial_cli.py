"""Local AI controls and admission of independently authored fixtures."""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path

from .codex_provider import CodexProvider
from .editorial_worker import run_worker
from .local import ScoutError, exclusive_use
from .providers import MAX_INPUT, MockProvider
from .store import open_store
from .investigation_cli import read_json


def add_parser(commands, positive_int):
    ai = commands.add_parser("ai", help="manage the fixture-only editorial worker")
    actions = ai.add_subparsers(dest="ai_action", required=True)
    for name in ("status", "enable", "disable", "results", "failed", "rules", "attempts", "usage", "calls"):
        actions.add_parser(name)
    budgets = actions.add_parser("budget", help="set daily UTC provider call and reported token budgets")
    budgets.add_argument("--calls", type=int)
    budgets.add_argument("--tokens", type=int)
    exclusions = actions.add_parser("exclusions", help="view or replace literal exclusions for pending fixtures")
    literals = exclusions.add_mutually_exclusive_group()
    literals.add_argument("--literal", action="append", help="replace the list with these case-insensitive literals")
    literals.add_argument("--clear", action="store_true")
    resume = actions.add_parser("resume-limit", help="resume after verifying account allowance reset")
    resume.add_argument("--provider", choices=("mock", "codex"), default="codex")
    enqueue = actions.add_parser("add-fixture", help="queue a local synthetic fixture authored outside Telegram")
    enqueue.add_argument("file", type=Path)
    enqueue.add_argument("--synthetic", required=True, action="store_true", help="confirm independent synthetic provenance")
    draft = actions.add_parser("stage-candidate", help="stage a local candidate for private bot submission")
    draft.add_argument("file", type=Path)
    draft.add_argument("--independent", required=True, action="store_true", help="attest to independent authorship and permitted links")
    retry = actions.add_parser("retry", help="retry a failed job")
    retry.add_argument("job_id", type=positive_int)
    rules = actions.add_parser("set-rule", help="create a new editorial rule version")
    rules.add_argument("field", choices=("priorities", "depriorities"))
    rules.add_argument("text")
    rules.add_argument("--independent", required=True, action="store_true",
                       help="confirm these local criteria contain no Telegram-derived content")
    worker = actions.add_parser("worker", help="run the editorial processor")
    worker.add_argument("--provider", choices=("mock", "codex"), default="mock")
    worker.add_argument("--concurrency", type=int, choices=range(1, 5), default=1)
    worker.add_argument("--batch-size", type=int, choices=range(1, 21), default=5, metavar="1..20",
                        help="maximum items per request (default 5, use 1 to disable batching)")
    worker.add_argument("--max-wait", type=int, default=20, help="seconds to fill a batch (default 20)")
    worker.add_argument("--timeout", type=positive_int, default=90, help="Codex deadline in seconds (default 90)")
    worker.add_argument("--once", action="store_true", help="drain ready jobs and exit")


def run_command(args, data_dir, db_path, run_with_signals):
    action = args.ai_action
    if action == "worker":
        if args.timeout > 600:
            raise ScoutError("Choose a provider timeout of at most 600 seconds.")
        if not 0 <= args.max_wait <= 3600:
            raise ScoutError("Choose a maximum batch wait of 0–3600 seconds.")
        with exclusive_use(data_dir / "scout.ai.lock") as lock, open_store(db_path) as store:
            provider = CodexProvider(args.timeout, worker_lock=lock, data_dir=data_dir) if args.provider == "codex" else MockProvider()
            asyncio.run(run_with_signals(run_worker(
                store.editorial, provider, args.concurrency, once=args.once,
                batch_size=args.batch_size, max_wait=args.max_wait,
            )))
        return

    with open_store(db_path) as store:
        editorial = store.editorial
        if action in ("enable", "disable"):
            editorial.set_enabled(action == "enable")
            print(f"AI processing {action}d for independent synthetic fixtures.")
        elif action == "stage-candidate":
            draft_id = editorial.stage_candidate(read_json(args.file, 32_000))
            print(f"Draft #{draft_id}. Use /submit_candidate {draft_id} in the private bot.")
        elif action == "add-fixture":
            with args.file.open("rb") as source:
                data = source.read(MAX_INPUT * 4 + 1)
            if len(data) > MAX_INPUT * 4:
                raise ScoutError("The synthetic fixture is too large.")
            try:
                fixture = data.decode("utf-8")
            except UnicodeError:
                raise ScoutError("Use a UTF-8 text fixture.") from None
            job_id, created = editorial.admit_fixture(args.file.name, fixture)
            print(f"Editorial job #{job_id} {'queued' if created else 'already exists for this rules version'}.")
        elif action == "retry":
            if not editorial.retry(args.job_id):
                raise ScoutError("Only failed editorial jobs can be retried.")
            print(f"Editorial job #{args.job_id} queued for retry.")
        elif action == "set-rule":
            print(f"Current editorial rules version: {editorial.update_rule(args.field, args.text)}.")
        elif action == "budget":
            if any(value is not None and not 0 <= value < 2**63 for value in (args.calls, args.tokens)):
                raise ScoutError("Use nonnegative integer budgets. Zero removes the corresponding cap.")
            editorial.set_budgets(args.calls, args.tokens)
            print(json.dumps(editorial.usage_today(), indent=2))
        elif action == "exclusions":
            if args.literal is not None or args.clear:
                editorial.set_exclusions(args.literal or [])
            print(json.dumps(editorial.exclusions(), indent=2))
        elif action == "resume-limit":
            if not editorial.resume_limit(args.provider):
                raise ScoutError("This provider has no account limit hold.")
            print("Provider released from its account limit hold.")
        else:
            views = {
                "status": editorial.status,
                "rules": lambda: asdict(editorial.rules()),
                "results": lambda: editorial.results(10),
                "failed": lambda: editorial.failed_jobs(10),
                "attempts": lambda: editorial.attempts(10),
                "usage": editorial.usage_today,
                "calls": lambda: editorial.calls(10),
            }
            print(json.dumps(views[action](), indent=2))
