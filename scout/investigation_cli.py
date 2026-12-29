"""Local controls for public research on fixtures and authorized inputs."""

import asyncio
import json
from pathlib import Path

from .codex_provider import SEARCH_MODES, CodexProvider
from .codex_gate import CodexGate
from .investigation_worker import PublicResearchProvider, run_investigations
from .local import ScoutError, exclusive_use
from .providers import ProviderError
from .research import read_candidate
from .research_progress import ResearchLimits
from .store import open_store
from .tavily import DAY_LIMIT, MONTH_LIMIT, TavilySearch


def add_parser(commands, positive_int):
    research = commands.add_parser("research", help="manage the independent investigation queue")
    actions = research.add_subparsers(dest="research_action", required=True)
    for name in ("status", "enable", "disable"):
        actions.add_parser(name)
    check = actions.add_parser("native-search-check", help="verify isolated Codex search with a fixed public query")
    check.add_argument("--native-search-mode", choices=SEARCH_MODES, default="cached")
    for name in ("tavily-check", "tavily-usage"):
        options = actions.add_parser(name)
        options.add_argument("--tavily-day", type=int, default=DAY_LIMIT)
        options.add_argument("--tavily-month", type=int, default=MONTH_LIMIT)
    config = actions.add_parser("configure", help="set editorial thresholds, budgets, depth, or cache TTL")
    config.add_argument("--auto", choices=("on", "off"))
    for name in ("relevance", "usefulness", "depth", "max-depth", "call-budget", "request-budget", "ttl-seconds"):
        config.add_argument(f"--{name}", type=int)
    queue = actions.add_parser("list")
    queue.add_argument("state", choices=("pending", "done", "failed"))
    for action, help_text in (
        ("request", "request a completed eligible editorial ID"), ("deeper", "investigate a report more deeply"),
        ("retry", "retry a failed investigation"), ("report", "view a report and its evidence"),
    ):
        actions.add_parser(action, help=help_text).add_argument("id", type=positive_int)
    fixture = actions.add_parser("add-fixture", help="request investigation of a local synthetic JSON file")
    fixture.add_argument("file", type=Path)
    fixture.add_argument("--synthetic", action="store_true", required=True)
    evidence = actions.add_parser("add-url", help="approve an exact public document for a follow-up investigation")
    evidence.add_argument("id", type=positive_int)
    evidence.add_argument("url")
    evidence.add_argument("--kind", choices=("public", "official", "independent"), default="public")
    evidence.add_argument("--permitted", action="store_true", required=True,
                          help="confirm the destination permits retrieval and evidence analysis")
    worker = actions.add_parser("worker", help="run bounded public research")
    worker.add_argument("--allow-host", action="append", default=[], help="add a permitted public HTTPS host")
    worker.add_argument("--catalog", type=Path, help="operator-reviewed public sources and claim match rules")
    worker.add_argument("--timeout", type=positive_int, default=55)
    worker.add_argument("--analysis", choices=("off", "codex"), default="off")
    worker.add_argument("--search", choices=("native", "off", "github", "tavily"),
                        help="native by default with Codex analysis; off with deterministic analysis")
    worker.add_argument("--native-search-mode", choices=SEARCH_MODES, default="cached")
    worker.add_argument("--tavily-day", type=int, default=DAY_LIMIT)
    worker.add_argument("--tavily-month", type=int, default=MONTH_LIMIT)
    for name, default in vars(ResearchLimits()).items():
        worker.add_argument(f"--max-{name.replace('_', '-')}", type=int, default=default)
    worker.add_argument("--once", action="store_true")


def run_command(args, data_dir, db_path, run_with_signals):
    action = args.research_action
    if action == "native-search-check":
        with exclusive_use(data_dir / "scout.research.lock") as lock:
            with open_store(db_path) as store:
                if store.investigation.on_hold("research-analysis-codex"):
                    raise ScoutError("Scout is holding Codex research after a provider limit. Try after the hold expires.")
                provider = CodexProvider(worker_lock=lock, data_dir=data_dir, gate=CodexGate(store.db, data_dir))

                async def check():
                    try:
                        result = await provider.native_search("Python 3.11 asyncio TaskGroup official documentation", args.native_search_mode)
                    except ProviderError as error:
                        raise ScoutError(str(error)) from None
                    print(f"Verified {result.events} completed {args.native_search_mode} search event with {len(result.urls)} usable URLs.")

                asyncio.run(run_with_signals(check()))
        return
    if action == "worker":
        if args.timeout > 180:
            raise ScoutError("Use an investigation deadline of at most 180 seconds.")
        reviewed = ()
        if args.catalog is not None:
            data = read_json(args.catalog, 128_000)
            if not isinstance(data, list) or len(data) > 50:
                raise ScoutError("Provide a reviewed catalog array with at most 50 entries.")
            reviewed = tuple(map(read_candidate, data))
        try:
            provider = PublicResearchProvider(args.allow_host, reviewed)
        except ValueError:
            raise ScoutError("Use valid public DNS hostnames for the research allowlist.") from None
        limits = ResearchLimits(**{name: getattr(args, f"max_{name}") for name in vars(ResearchLimits())})
        search_mode = args.search or ("native" if args.analysis == "codex" else "off")
        if search_mode != "off" and args.analysis == "off":
            raise ScoutError("Select an analysis provider to use planned repository search.")
        with exclusive_use(data_dir / "scout.research.lock") as lock, open_store(db_path) as store:
            analyst = (CodexProvider(args.timeout, worker_lock=lock, data_dir=data_dir, gate=CodexGate(store.db, data_dir))
                       if args.analysis == "codex" else None)
            search = TavilySearch(store.db, args.tavily_day, args.tavily_month) if search_mode == "tavily" else (
                provider if search_mode == "github" else None)
            async def run():
                if analyst is not None:
                    try:
                        await analyst.verify_installation()
                    except ProviderError as error:
                        raise ScoutError(str(error)) from None
                await run_investigations(store.investigation, provider, timeout=args.timeout, once=args.once,
                                         analyst=analyst, search=search, limits=limits,
                                         native_mode=args.native_search_mode if search_mode == "native" else None)

            asyncio.run(run_with_signals(run()))
        return
    with open_store(db_path) as store:
        research = store.investigation
        if action in ("tavily-check", "tavily-usage"):
            provider = TavilySearch(store.db, args.tavily_day, args.tavily_month)
            if action == "tavily-check":
                with exclusive_use(data_dir / "scout.research.lock"):
                    urls = asyncio.run(provider.search("Python TaskGroup official documentation", fresh=True))
                    print(f"Authenticated Tavily basic search returned {len(urls)} usable URL(s).")
            print(json.dumps(provider.usage(), indent=2))
        elif action in ("enable", "disable"):
            research.set_enabled(action == "enable")
            print(f"Research {action}d.")
        elif action == "configure":
            names = ("auto", "relevance", "usefulness", "depth", "max_depth", "call_budget", "request_budget", "ttl_seconds")
            values = {name: getattr(args, name) for name in names if getattr(args, name) is not None}
            if "auto" in values:
                values["auto"] = values["auto"] == "on"
            research.settings_update(**values)
            print(json.dumps(research.status(), indent=2))
        elif action in ("request", "deeper", "add-fixture", "add-url"):
            if action == "request":
                job_id, created = research.request_editorial(args.id, None)
            elif action == "deeper":
                job_id, created = research.request_deeper(args.id)
            elif action == "add-url":
                job_id, created = research.request_evidence(args.id, args.url, args.kind)
            else:
                job_id, created = research.request_fixture(read_candidate(read_json(args.file, 32_000)))
            print(f"Investigation #{job_id} {'queued' if created else 'already exists'}.")
        elif action == "retry":
            if not research.retry(args.id):
                raise ScoutError("There is no eligible failed investigation to retry.")
            print(f"Investigation #{args.id} queued.")
        elif action == "report":
            report = research.report(args.id)
            if report is None:
                raise ScoutError("Choose a completed investigation.")
            print(json.dumps(report, indent=2))
        else:
            print(json.dumps(research.status() if action == "status" else research.list_jobs(args.state, 20), indent=2))


def read_json(path: Path, limit: int):
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ScoutError("The investigation JSON file exceeds its byte limit.")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise ScoutError("Provide a valid UTF-8 investigation JSON file.") from None
