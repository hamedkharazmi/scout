"""Private Bot API controls for Scout's shared local state."""

import asyncio
import logging
import os
import re
import time
import unicodedata
from datetime import UTC, datetime

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message, Update
from aiogram.utils.token import TokenValidationError

from .control import HEARTBEAT_STALE_AFTER
from .editorial_memory import FEEDBACK_LABELS
from .editorial_store import EditorialStore
from .investigation_store import InvestigationStore, automatic_candidate
from .research import public_url
from .local import ScoutError

PAGE_SIZE = 8
MAX_BACKFILL = 5000
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
SETTING_ACTIONS = {
    "pause": ("paused", True), "resume": ("paused", False),
    "notify_on": ("notifications", True), "notify_off": ("notifications", False),
    "raw_on": ("raw", True), "raw_off": ("raw", False),
}
SOURCE_ACTIONS = {"enable", "disable", "remove", "notify_on", "notify_off"}
RULE_PRESETS = {
    "tools": "Useful AI tools.",
    "techniques": "Practical AI techniques.",
    "affordable": "Free or affordable AI capabilities.",
    "open-source": "Valuable open-source projects.",
    "workflows": "Actionable workflows.",
    "tutorials": "Actionable tutorials.",
    "discoveries": "Novel discoveries with practical value.",
    "news": "Generic AI news.",
    "promotion": "Promotional content without practical value.",
    "repetitive": "Repetitive announcements.",
    "ads": "Irrelevant advertisements.",
    "unsupported": "Unsupported claims.",
}
RULE_HELP = (
    "Use /rules_set priorities PRESETS or /rules_set depriorities PRESETS.\n"
    "Separate preset names with commas: " + ", ".join(RULE_PRESETS)
)


def clean_text(value, limit=200):
    text = str(value) if value is not None else ""
    text = " ".join("".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def positive(value: str, maximum: int = 2**63 - 1) -> int:
    if len(value) > 19 or not value.isascii() or not value.isdecimal() or not 0 < int(value) <= maximum:
        raise ValueError
    return int(value)


def parse_backfill(text: str):
    parts = text.split()
    if not 3 <= len(parts) <= 5:
        raise ValueError("Use /backfill CHANNEL_ID LIMIT [SINCE|-] [UNTIL|-].")
    try:
        channel_id = positive(parts[1])
    except ValueError:
        raise ValueError("Use the positive numeric channel ID shown under Sources.") from None
    try:
        limit = positive(parts[2], MAX_BACKFILL)
    except ValueError:
        raise ValueError(f"Choose a limit between 1 and {MAX_BACKFILL}.") from None

    bounds = []
    for value in parts[3:] + ["-"] * (5 - len(parts)):
        if value == "-":
            bounds.append(None)
            continue
        try:
            bound = datetime.fromisoformat(value)
            bounds.append(bound.replace(tzinfo=UTC) if bound.tzinfo is None else bound.astimezone(UTC))
        except (ValueError, OverflowError):
            raise ValueError("Use ISO dates or timestamps for the range.") from None
    since, until = bounds
    if since is not None and until is not None and since >= until:
        raise ValueError("SINCE must be earlier than UNTIL.")
    return channel_id, limit, since.isoformat() if since else None, until.isoformat() if until else None


def bot_config():
    token = os.environ.get("SCOUT_BOT_TOKEN", "").strip()
    values = os.environ.get("SCOUT_BOT_USER_IDS", "").split(",")
    try:
        allowed = frozenset(positive(value.strip()) for value in values if value.strip())
    except ValueError:
        raise ScoutError("SCOUT_BOT_USER_IDS must contain positive numeric user IDs separated by commas.") from None
    if not token or not allowed:
        raise ScoutError("Set SCOUT_BOT_TOKEN and SCOUT_BOT_USER_IDS locally before starting the bot.")
    return token, allowed


def authorized_private(user_id, chat_type, chat_id, allowed) -> bool:
    return user_id in allowed and chat_type == "private" and user_id == chat_id


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=title, callback_data=data) for title, data in row] for row in rows
    ])


def feedback_buttons(prefix, job_id):
    buttons = [(label, f"{prefix}:decision:{job_id}:{action}") for action, label in FEEDBACK_LABELS.items()]
    return [buttons[index:index + 2] for index in range(0, len(buttons), 2)]


def home(control):
    state = control.settings()
    return "Scout", keyboard([
        [("Sources", "sources:0"), ("Add source", "joined:0")],
        [("Recent posts", "posts"), ("Health", "health")],
        [("Backfill", "backfill"), ("Jobs", "jobs")],
        [("AI editorial", "ai"), ("Submit candidate", "candidate_help")],
        [("Investigations", "investigations")],
        [("Resume collection", "setting:resume")] if state.paused else [("Pause collection", "setting:pause")],
        [("Enable notifications", "setting:notify_on")] if not state.notifications else
        [("Disable notifications", "setting:notify_off")],
        [("Include text in alerts", "setting:raw_on")] if not state.raw else
        [("Hide text in alerts", "setting:raw_off")],
    ])


def utc_display(seconds) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d %H:%M:%S UTC") if seconds is not None else "Never"


def source_list(control, action, page):
    offset = page * PAGE_SIZE
    joined = action == "joined"
    rows = (control.catalog_page if joined else control.source_page)(offset, PAGE_SIZE + 1)
    buttons = []
    for row in rows[:PAGE_SIZE]:
        title = clean_text(row.title, 45) or "Channel"
        label = f"{title} · {row.id}" if joined else f"{title} · {'On' if row.enabled else 'Off'}"
        buttons.append([(label, f"{'add' if joined else 'source'}:{row.id}")])
    navigation = []
    if page:
        navigation.append(("Previous", f"{action}:{page - 1}"))
    if len(rows) > PAGE_SIZE:
        navigation.append(("Next", f"{action}:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    if joined:
        body = "Joined channels available to add"
        if not rows:
            body += "\nNo eligible channels on this page. The collector refreshes this list periodically."
    else:
        body = "Configured sources" if rows else "No configured sources on this page."
        buttons.append([("Add source", "joined:0")])
    return body, keyboard([*buttons, [("Menu", "home")]])


def source_detail(control, channel_id):
    source = control.source(channel_id)
    if source is None:
        raise ScoutError("This source is no longer configured.")
    label = clean_text(source.title) or "Channel"
    action = "disable" if source.enabled else "enable"
    notices = "notify_off" if source.notifications else "notify_on"
    body = f"{label}\nChannel ID {channel_id}\nCollection {'on' if source.enabled else 'off'}\nNotifications "
    body += "on" if source.notifications else "off"
    return body, keyboard([
        [(action.title(), f"act:{channel_id}:{action}")],
        [("Disable notifications" if source.notifications else "Enable notifications", f"act:{channel_id}:{notices}")],
        [("Backfill", f"help:{channel_id}"), ("Remove", f"confirm:{channel_id}")],
        [("Sources", "sources:0"), ("Menu", "home")],
    ])


def permalink(value) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"https://t\.me/c/[1-9][0-9]*/[1-9][0-9]*", value) else ""


def render_page(action: str, control):
    if action == "posts":
        body = "Recent posts\n\n" + ("\n\n".join(
            "\n".join(filter(None, (
                f"{clean_text(p.title, 55)} · {clean_text(p.posted_at, 35)}",
                clean_text(p.text, 200) or "[No text]", permalink(p.permalink),
            ))) for p in control.recent_posts(5)
        ) or "No collected posts.")
    elif action == "health":
        status = control.overview()
        state = status["state"]
        if state in ("connected", "connecting", "reconnecting", "rate_limited") and (
            status["heartbeat"] is None or time.time() - status["heartbeat"] > HEARTBEAT_STALE_AFTER
        ):
            state = "Offline · heartbeat overdue"
        body = (
            f"Collector {state.replace('_', ' ')}\n"
            f"Collection {'paused' if control.settings().paused else 'enabled'}\n"
            f"Heartbeat {utc_display(status['heartbeat'])}\n"
            f"Channel list refreshed {utc_display(status['catalog_at'])}\n"
            f"Enabled sources {status['sources']} · Stored posts {status['posts']}\n"
            f"Pending jobs {status['pending']} · Unconfirmed deliveries {status.get('uncertain', 0)}\n"
            f"Latest post {clean_text(status['last_post']) or 'Never'}\n\nRecent errors\n"
            + ("\n".join(clean_text(error, 150) for error in status["errors"]) or "None")
        )
    elif action == "jobs":
        body = "Recent backfills\n" + ("\n".join(
            f"#{job.id} · {job.channel_id} · {job.status}" + (f" · {clean_text(job.error, 100)}" if job.error else "")
            for job in control.recent_jobs(10)
        ) or "No backfills.")
    else:
        body = backfill_help()
    return body, keyboard([[("Menu", "home")]])


def backfill_help(channel_id="CHANNEL_ID"):
    return (
        f"/backfill {channel_id} LIMIT [SINCE|-] [UNTIL|-]\n"
        f"Choose 1–{MAX_BACKFILL} posts. ISO dates use UTC. SINCE is inclusive and UNTIL is exclusive."
    )


def investigation_page(control, action="home"):
    store = InvestigationStore(control.db)
    if action == "home":
        status = store.status()
        lines = ["Investigations", f"Enabled: {'yes' if status['enabled'] else 'no'}",
                 f"Queued {status['queued']} · Running {status['running']} · Failed {status['failed']} · Done {status['done']}",
                 f"Requests {status['requests']} · Calls {status['calls']} · Duration {status['duration_ms']} ms",
                 f"Daily caps {status['call_budget'] or 'unlimited'} calls · {status.get('request_budget', 0) or 'unlimited'} requests",
                 f"Depth {status['depth']} · Max {status.get('max_depth', '—')} · Hold until {utc_display(status['hold']) if status['hold'] else 'none'}",
                 "Use /investigate EDITORIAL_ID for a registered synthetic candidate."]
        return "\n".join(lines), keyboard([
            [("Pending", "investigation:list:pending"), ("Reports", "investigation:list:done"), ("Failed", "investigation:list:failed")],
            [("Enable" if not status["enabled"] else "Disable", f"investigation:toggle:{int(not status['enabled'])}")],
            [("Menu", "home")],
        ])
    if action.startswith("list:"):
        state = action.split(":", 1)[1]
        rows = store.list_jobs(state, 8)
        lines = [f"{state.title()} investigations"]
        buttons = []
        for job in rows:
            lines.append(f"#{job['id']} · {clean_text(job['name'], 60)} · {job['state']}" + (f" · {clean_text(job['error'], 80)}" if job.get('error') else ""))
            if job["state"] == "done":
                buttons.append([(f"Report #{job['id']}", f"investigation:report:{job['id']}")])
            elif job["state"] == "failed":
                buttons.append([(f"Retry #{job['id']}", f"investigation:retry:{job['id']}")])
            else:
                buttons.append([(f"Progress #{job['id']}", f"investigation:progress:{job['id']}")])
        buttons.append([("Investigations", "investigations")])
        return "\n".join(lines), keyboard(buttons)
    if action.startswith("report:"):
        job_id = positive(action.split(":", 1)[1])
        report = store.report(job_id)
        if report is None:
            raise ScoutError("Investigation report is unavailable.")
        lines = [f"Investigation #{job_id}", f"Summary: {clean_text(report.get('summary'), 350)}",
                 f"Practical value: {clean_text(report.get('practical_value'), 250)}",
                 f"Limitations: {' / '.join(clean_text(x, 90) for x in report.get('limitations', [])[:4]) or 'None'}",
                 f"Questions: {' / '.join(clean_text(x, 90) for x in report.get('questions', [])[:4]) or 'None'}",
                 f"Candidate's source: {clean_text(report.get('original_source'), 300) or 'Unconfirmed'}",
                 f"Verified: {clean_text(report.get('verified_at'), 40)} · Document review",
                 f"Next: {clean_text(report.get('next_action'), 150)}"]
        if any(claim.get("check") == "reproducibility" and claim.get("status") in {"partially_supported", "unverified"}
               for claim in report.get("claims", [])):
            lines.append("Hands-on validation needed for unresolved reproducibility claims.")
        job = store.job(job_id)
        selection = report.get("editorial", {}).get("reasons", [])
        if selection:
            lines.insert(2, "Why selected · " + clean_text(selection[0], 210))
        recent = report.get("decisions", [])
        if recent:
            lines.append(f"Latest operator decision: {clean_text(recent[0]['action'], 50)}")
        buttons = [*feedback_buttons("investigation", job_id), [("Investigations", "investigations")]]
        lines.append(f"Add a note with /investigation_feedback {job_id} DECISION [TEXT].")
        for index, claim in enumerate(report.get("claims", [])[:12], 1):
            lines.append(f"Claim {index} · {clean_text(claim.get('status'), 30)} · {clean_text(claim.get('text'), 100)}")
        for start in range(1, len(report.get("claims", [])) + 1, 3):
            buttons.insert(-1, [(f"Claim {index}", f"investigation:claim:{job_id}:{index}")
                               for index in range(start, min(start + 3, len(report["claims"]) + 1))])
        if job and job.get("state") == "done":
            buttons.insert(0, [("Investigate deeper", f"investigation:deeper:{job_id}"), ("Research details", f"investigation:progress:{job_id}")])
            if job.get("editorial_id"):
                buttons.insert(-1, [("Editorial assessment", f"candidate:{job['editorial_id']}")])
        return "\n".join(lines), keyboard(buttons)
    if action.startswith("progress:"):
        job_id = positive(action.split(":", 1)[1])
        job = store.job(job_id)
        if not job:
            raise ScoutError("Investigation is unavailable.")
        lines = [f"Investigation #{job_id} · {job['state']}"]
        progress = store.progress.status(job_id)
        if progress:
            budget = progress["limits"]
            tokens = progress["input_tokens"] + progress["output_tokens"]
            native_calls = progress.get("native_calls", 0)
            lines.extend([f"Stage · {clean_text(progress['phase'].replace('_', ' '), 50)}",
                          f"Rounds {progress['ai_calls'] - native_calls}/{budget['rounds']} · AI calls {progress['ai_calls']}/{budget['ai_calls']}",
                          f"Search calls {progress['searches'] + native_calls}/{budget['searches']} · Pages {progress['pages']}/{budget['pages']}",
                          f"Completed native search events {progress.get('native_events', 0)}",
                          f"Reported tokens {tokens}/{budget['tokens']} · Evidence {progress['evidence']}",
                          f"Recorded work {progress['duration_ms'] / 1000:.1f}s · Deadline {budget['seconds']}s"])
            if progress["stop"]:
                lines.append(clean_text(progress["stop"], 450))
            for lead in progress["sources"][:6]:
                lines.append(f"{clean_text(lead['origin'], 24)} · {clean_text(lead['url'], 155)}")
        report = store.report(job_id)
        if report:
            lines.extend(f"Unresolved · {clean_text(question, 140)}" for question in report.get("questions", [])[:6])
            tavily = report.get("research_usage", {}).get("tavily")
            if tavily is not None:
                lines.append(f"Tavily requests {tavily['requests']} · Reported credits {tavily['reported_credits']} · Reserved {tavily['reserved_credits']}")
        lines.append(f"To approve a permitted URL for follow-up, use /investigation_url {job_id} public HTTPS_URL.")
        button = ("Report", f"investigation:report:{job_id}") if report else ("Refresh", f"investigation:progress:{job_id}")
        return "\n".join(lines), keyboard([[button], [("Investigations", "investigations")]])
    if action.startswith("claim:"):
        _, raw_id, raw_index = action.split(":")
        job_id, index = positive(raw_id), positive(raw_index)
        report = store.report(job_id)
        if report is None or index > len(report["claims"]):
            raise ScoutError("Investigation claim is unavailable.")
        claim = report["claims"][index - 1]
        lines = [f"Claim {index} · {clean_text(claim['status'], 32)}", clean_text(claim["text"], 210),
                 clean_text(claim["reason"], 220)]
        if claim.get("independent_corroboration"):
            lines.append("Publisher documentation and a distinct independent source agree.")
        for evidence in claim["evidence"][:6]:
            try:
                url = public_url(evidence.get("url"))
            except ScoutError:
                continue
            if len(url) <= 240:
                identity = f"Evidence {evidence['evidence_id']} · " if evidence.get("evidence_id") else ""
                lines.append(f"{identity}{clean_text(evidence['kind'], 20)} · {clean_text(evidence.get('checked_at'), 30)}\n"
                             f"{url}\n{clean_text(evidence.get('excerpt'), 90)}")
        return "\n".join(lines), keyboard([[("Report", f"investigation:report:{job_id}")]])
    raise ValueError


CANDIDATE_HELP = ("Author your own description and permitted URLs outside Telegram. Stage the candidate locally with "
                  "scout ai stage-candidate FILE --independent, then send /submit_candidate DRAFT_ID. "
                  "Use /candidate EDITORIAL_ID to review the result.")


def candidate_page(control, job_id):
    item = EditorialStore(control.db).candidate_review(job_id)
    evaluation = item["evaluation"]
    research = InvestigationStore(control.db)
    lines = [f"Candidate #{job_id} · {clean_text(item['name'], 100)}", f"{item['state'].title()} · Rules v{item['rule_version']}"]
    if evaluation:
        lines.extend([clean_text(evaluation.get("summary"), 350),
                      f"Editorial scores · Relevance {evaluation['relevance_score']} · Usefulness {evaluation['usefulness_score']}",
                      *("• " + clean_text(reason, 160) for reason in evaluation.get("reasons", [])[:3])])
        if evaluation["next_action"] == "discard":
            lines.append("Editorial triage · Pass on this candidate.")
    elif item["error"]:
        lines.append(clean_text(item["error"], 100))
    if item["decision"]:
        lines.append(f"Latest decision · {item['decision']}")
    investigation = research.editorial_job(job_id)
    buttons = []
    if investigation:
        state = investigation["state"]
        lines.append(f"Evidence review · {state}")
        view = "report" if state == "done" else "progress"
        buttons.append([("Investigation", f"investigation:{view}:{investigation['id']}")])
    elif evaluation and evaluation["next_action"] != "discard":
        settings = research.settings()
        seen = control.db.execute("SELECT 1 FROM investigation_editorial_seen WHERE editorial_id = ?", (job_id,)).fetchone()
        if (settings["enabled"] and settings["auto"] and not seen
                and automatic_candidate(item["name"], item["text"], evaluation, settings)):
            lines.append("Evidence review · Awaiting automatic admission.")
        else:
            lines.append(f"Evidence review · Use /investigate {job_id} if a source check is needed.")
    lines.append(f"Add a note with /candidate_feedback {job_id} DECISION [TEXT].")
    return "\n".join(lines), keyboard([*buttons, *feedback_buttons("candidate", job_id), [("AI editorial", "ai"), ("Menu", "home")]])


def memory_page(control, proposal_id=None):
    editorial = EditorialStore(control.db)
    if proposal_id is None:
        state = editorial.memory.status()
        lines = ["Editorial memory", f"Active profile v{state['active_profile']}",
                 f"Published examples {state['published_examples']} · Approved {state['approved_examples']} · Other reviewed {state['negative_examples']}",
                 f"New feedback {state['new_feedback']}/{state['feedback_threshold']}"]
        if state["pending_proposal"]:
            buttons = [[("Review proposal", f"memory:proposal:{state['pending_proposal']}")]]
        elif state["new_feedback"] >= state["feedback_threshold"]:
            buttons = [[("Generate proposal", "memory:propose")]]
        else:
            buttons = []
        return "\n".join(lines), keyboard([*buttons, [("AI editorial", "ai")]])
    proposal = editorial.profiles.proposal(proposal_id)
    lines = [f"Editorial proposal #{proposal_id} · {proposal['state']}", f"Based on profile v{proposal['base_version']}"]
    for change in proposal["changes"]:
        lines.extend(["", f"{change['field'].title()} · {change['addition']}", change["reason"],
                      f"{change['count']} matching decisions · {change['risk']}"])
        for example in change["examples"]:
            title = clean_text(example["name"], 80)
            note = clean_text(example["feedback"], 110)
            lines.append(f"• {example['origin'].title()} #{example['target_id']} · {title}" + (f" · {note}" if note else ""))
    footer = [[("Editorial memory", "memory")]]
    if proposal["state"] == "pending":
        footer.insert(0, [(f"Approve and activate #{proposal_id}", f"memory:approve:{proposal_id}"),
                          ("Dismiss", f"memory:dismiss:{proposal_id}")])
    return "\n".join(lines), keyboard(footer)


def editorial_page(control, action="ai"):
    store = EditorialStore(control.db)
    if action == "ai":
        status = store.status()
        body = ("AI editorial (fixture-only eligibility)\n"
                f"Enabled: {'yes' if status['enabled'] else 'no'}\n"
                f"Queued {status['queued']} · Running {status['running']} · Failed {status['failed']}\n"
                f"Completed {status['completed']}\nProvider: {clean_text(status['provider_state'], 80)} · Rules v{status['rule_version']}\n\n"
                "Telegram-derived data is not eligible until permission is established. This menu cannot create inputs or approve sources.")
        return body, keyboard([
            [("Enable" if not status['enabled'] else "Disable", f"editorial:toggle:{int(not status['enabled'])}")],
            [("Usage", "editorial:usage"), ("Rules", "editorial:rules")],
            [("Editorial memory", "memory")],
            [("Recent evaluations", "editorial:results")],
            [("Failed jobs", "editorial:failed"), ("Menu", "home")],
        ])
    if action == "usage":
        usage = store.usage_today()
        status = store.status()
        def metric(key):
            value = usage.get(key, 0)
            return min(value, 2**63 - 1) if type(value) is int and value >= 0 else 0
        def cap(key):
            value = metric(key)
            return "Unlimited" if value == 0 else f"{value:,}"
        provider_state = clean_text(status.get("provider_state", "unknown"), 60)
        body = (
            "AI usage today (UTC)\n"
            f"Provider state: {provider_state}\n"
            f"Calls: {metric('calls'):,} · Input tokens: {metric('input_tokens'):,}\n"
            f"Output tokens: {metric('output_tokens'):,} · Cached input: {metric('cached_input_tokens'):,}\n"
            f"Aggregate duration: {metric('duration_ms'):,} ms\n"
            f"Processing budget: {cap('call_budget')} calls · {cap('token_budget')} tokens\n"
            f"Filtered: {metric('filtered'):,}"
        )
        buttons = []
        if store.limit_generation("codex") is not None:
            buttons.append([("Resume Codex after verifying allowance reset", "editorial:resume_limit_confirm")])
        buttons.append([("AI editorial", "ai"), ("Menu", "home")])
        return body, keyboard(buttons)
    if action == "rules":
        rules = store.rules()
        body = (f"Editorial rules · v{rules.version}\nPriorities: {clean_text(rules.priorities, 350) or '(empty)'}\n"
                f"Depriorities: {clean_text(rules.depriorities, 350) or '(empty)'}\n\n"
                f"{RULE_HELP}")
        return body, keyboard([[('AI editorial', 'ai'), ('Menu', 'home')]])
    if action == "results":
        rows = store.results(3)
        lines = [f"#{row['id']} · input {row['input_id']} · rules v{row['rule_version']} · {clean_text(row['provider'], 40)} · {row['duration_ms']} ms\n{clean_text(row['name'], 70)}" for row in rows]
        for index, row in enumerate(rows):
            evaluation = row.get("evaluation") or {}
            lines[index] += (
                f"\nRelevance {evaluation.get('relevance_score')} · Usefulness {evaluation.get('usefulness_score')}"
                f" · Novelty {evaluation.get('novelty_score')}\n"
                f"Category {clean_text(evaluation.get('category'), 30)} · Editorial triage {clean_text(evaluation.get('next_action'), 30)}"
            )
            for key in ("summary", "reasons", "claims"):
                value = evaluation.get(key)
                if value:
                    if isinstance(value, (list, tuple)):
                        value = " / ".join(clean_text(item, 90) for item in value[:3])
                    lines[index] += f"\n{key.title()}: {clean_text(value, 140)}"
        return "Recent evaluations\n\n" + ("\n\n".join(lines) or "No evaluations."), keyboard([[('AI editorial', 'ai'), ('Menu', 'home')]])
    if action == "failed":
        rows = store.failed_jobs(8)
        buttons = []
        lines = []
        for row in rows:
            lines.append(f"#{row['id']} · input {row['input_id']} · rules v{row['rule_version']} · attempts {row['attempts']}\n{clean_text(row['error'], 180)}")
            buttons.append([(f"Retry #{row['id']}", f"editorial:retry:{row['id']}")])
        return "Failed editorial jobs\n\n" + ("\n\n".join(lines) or "No failed jobs."), keyboard([*buttons, [('AI editorial', 'ai'), ('Menu', 'home')]])
    raise ValueError


def callback_view(control, data: str, *, user_id=None, request_key=None):
    parts = data.split(":")
    action = parts[0]
    if data == "home":
        return home(control)
    if data == "ai":
        return editorial_page(control)
    if data == "candidate_help":
        return CANDIDATE_HELP, keyboard([[('Menu', 'home')]])
    if action == "candidate" and len(parts) == 2:
        return candidate_page(control, positive(parts[1]))
    if action == "candidate" and len(parts) == 4 and parts[1] == "decision" and parts[3] in FEEDBACK_LABELS:
        if user_id is None:
            raise ValueError
        job_id = positive(parts[2])
        EditorialStore(control.db).review_candidate(job_id, user_id, parts[3])
        return candidate_page(control, job_id)
    if action == "memory":
        if len(parts) == 1:
            return memory_page(control)
        if user_id is None:
            raise ValueError
        profiles = EditorialStore(control.db).profiles
        if data == "memory:propose":
            proposal_id, _ = profiles.propose()
            return memory_page(control, proposal_id)
        if len(parts) == 3:
            proposal_id = positive(parts[2])
            if parts[1] == "proposal":
                return memory_page(control, proposal_id)
            if parts[1] == "approve":
                profiles.approve(proposal_id, actor=user_id)
                return memory_page(control, proposal_id)
            if parts[1] == "dismiss":
                profiles.dismiss(proposal_id)
                return memory_page(control, proposal_id)
    if data == "investigations":
        return investigation_page(control)
    if action == "investigation" and len(parts) == 3 and parts[1] == "toggle" and parts[2] in ("0", "1"):
        InvestigationStore(control.db).set_enabled(parts[2] == "1")
        return investigation_page(control)
    if action == "investigation" and len(parts) == 3 and parts[1] == "report":
        return investigation_page(control, f"report:{positive(parts[2])}")
    if action == "investigation" and len(parts) == 3 and parts[1] == "progress":
        return investigation_page(control, f"progress:{positive(parts[2])}")
    if action == "investigation" and len(parts) == 3 and parts[1] == "list" and parts[2] in ("pending", "done", "failed"):
        return investigation_page(control, f"list:{parts[2]}")
    if action == "investigation" and len(parts) == 4 and parts[1] == "claim":
        return investigation_page(control, f"claim:{positive(parts[2])}:{positive(parts[3])}")
    if action == "investigation" and len(parts) == 3 and parts[1] == "deeper":
        if request_key is None:
            raise ValueError
        new_job, created = InvestigationStore(control.db).request_deeper(positive(parts[2]), request_key)
        return f"Investigation #{new_job} {'queued' if created else 'already requested'}.", keyboard([[('Investigations', 'investigations')]])
    if action == "investigation" and len(parts) == 3 and parts[1] == "retry":
        job_id = positive(parts[2])
        if not InvestigationStore(control.db).retry(job_id):
            raise ScoutError("This investigation is no longer failed.")
        return investigation_page(control)
    if action == "investigation" and len(parts) == 4 and parts[1] == "decision" and parts[3] in FEEDBACK_LABELS:
        if user_id is None:
            raise ValueError
        InvestigationStore(control.db).decision(positive(parts[2]), user_id, parts[3])
        return investigation_page(control, f"report:{positive(parts[2])}")
    if action == "editorial" and len(parts) == 2 and parts[1] in ("rules", "results", "failed", "usage"):
        return editorial_page(control, parts[1])
    if data == "editorial:resume_limit_confirm":
        generation = EditorialStore(control.db).limit_generation("codex")
        if generation is None:
            raise ScoutError("Codex is not held for a usage limit.")
        return ("Resume Codex after a usage limit hold? Verify the provider allowance has reset first.",
                keyboard([[("Resume Codex", f"editorial:resume_limit:{generation}"), ("Cancel", "editorial:usage")]]))
    if action == "editorial" and len(parts) == 3 and parts[1] == "resume_limit":
        generation = 0 if parts[2] == "0" else positive(parts[2])
        if not EditorialStore(control.db).resume_limit("codex", generation):
            raise ScoutError("This limit hold has changed. Open Usage again.")
        return editorial_page(control, "usage")
    if action == "editorial" and len(parts) == 3 and parts[1] == "toggle" and parts[2] in ("0", "1"):
        EditorialStore(control.db).set_enabled(parts[2] == "1")
        return editorial_page(control)
    if action == "editorial" and len(parts) == 3 and parts[1] == "retry":
        job_id = positive(parts[2])
        if not EditorialStore(control.db).retry(job_id):
            raise ScoutError("This job is no longer failed.")
        return editorial_page(control, "failed")
    if data in ("posts", "health", "jobs", "backfill"):
        return render_page(data, control)
    if action in ("joined", "sources") and len(parts) == 2:
        return source_list(control, action, positive(parts[1], 100_000) if parts[1] != "0" else 0)
    if action == "setting" and len(parts) == 2 and parts[1] in SETTING_ACTIONS:
        control.set_setting(*SETTING_ACTIONS[parts[1]])
        return home(control)
    if action in ("add", "source", "confirm", "help") and len(parts) == 2:
        channel_id = positive(parts[1])
        if action == "add" and not control.select_joined(channel_id):
            raise ScoutError("This channel is already selected or unavailable. Wait for a fresh list from the collector.")
        if action == "confirm":
            if control.source(channel_id) is None:
                raise ScoutError("This source is no longer configured.")
            return "Remove this source from collection?", keyboard([
                [("Remove source", f"act:{channel_id}:remove"), ("Cancel", f"source:{channel_id}")],
            ])
        if action == "help":
            return backfill_help(channel_id), keyboard([[("Source", f"source:{channel_id}")]])
        return source_detail(control, channel_id)
    if action == "act" and len(parts) == 3 and parts[2] in SOURCE_ACTIONS:
        channel_id = positive(parts[1])
        if not control.change_source(channel_id, parts[2]):
            raise ScoutError("This source is no longer configured.")
        return source_list(control, "sources", 0) if parts[2] == "remove" else source_detail(control, channel_id)
    raise ValueError


def make_dispatcher(control, bot_id: int, allowed: frozenset[int]):
    dp = Dispatcher()

    def allowed_message(message, user_id):
        return authorized_private(user_id, message.chat.type, message.chat.id, allowed)

    @dp.message(CommandStart())
    @dp.message(Command("menu"))
    async def menu(message: Message):
        if message.from_user and allowed_message(message, message.from_user.id):
            control.register_user(message.from_user.id)
            body, buttons = home(control)
            await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("backfill"))
    async def backfill_command(message: Message, event_update: Update):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        control.register_user(message.from_user.id)
        try:
            args = parse_backfill(message.text or "")
            job_id, created = control.queue_backfill(*args, f"{bot_id}:{event_update.update_id}")
            body = f"Backfill #{job_id} {'queued' if created else 'already requested'}."
        except (ValueError, ScoutError) as error:
            body = str(error)
        await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("investigate"))
    async def investigate_command(message: Message, event_update: Update):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        control.register_user(message.from_user.id)
        parts = (message.text or "").split()
        try:
            store = InvestigationStore(control.db)
            key = f"bot:{bot_id}:update:{event_update.update_id}"
            if len(parts) == 3 and parts[1].lower() == "deeper":
                job_id, created = store.request_deeper(positive(parts[2]), key)
            elif len(parts) == 2:
                job_id, created = store.request_editorial(positive(parts[1]), key)
            else:
                raise ValueError
            body = f"Investigation #{job_id} {'queued' if created else 'already requested'}."
        except ValueError:
            body = "Use /investigate EDITORIAL_ID or /investigate deeper JOB_ID."
        except ScoutError as error:
            body = clean_text(error, 300)
        await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("submit_candidate", "candidate", "candidate_feedback"))
    async def candidate_command(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        control.register_user(message.from_user.id)
        parts = (message.text or "").split(maxsplit=3)
        command = parts[0].split("@", 1)[0] if parts else ""
        buttons = None
        try:
            store = EditorialStore(control.db)
            if command == "/submit_candidate" and len(parts) == 2 and not message.forward_origin:
                candidate_id, _ = store.submit_candidate(positive(parts[1]), message.from_user.id)
                body, buttons = candidate_page(control, candidate_id)
            elif command == "/candidate" and len(parts) == 2:
                body, buttons = candidate_page(control, positive(parts[1]))
            elif command == "/candidate_feedback":
                if message.forward_origin or len(parts) < 3 or parts[2] not in FEEDBACK_LABELS:
                    raise ValueError
                store.review_candidate(positive(parts[1]), message.from_user.id, parts[2], parts[3] if len(parts) == 4 else None)
                body = "Candidate decision saved."
            else:
                body = CANDIDATE_HELP
        except (ScoutError, ValueError) as error:
            body = clean_text(error, 300) if isinstance(error, ScoutError) else (
                "Use /candidate_feedback JOB_ID " + "|".join(FEEDBACK_LABELS) + " [TEXT]."
                if command == "/candidate_feedback" else CANDIDATE_HELP)
        await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("investigation_feedback"))
    async def investigation_feedback_command(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        control.register_user(message.from_user.id)
        parts = (message.text or "").split(maxsplit=3)
        try:
            if message.forward_origin or len(parts) < 3 or parts[2] not in FEEDBACK_LABELS:
                raise ValueError
            InvestigationStore(control.db).decision(positive(parts[1]), message.from_user.id, parts[2], parts[3] if len(parts) == 4 else None)
            body = "Investigation decision saved."
        except ValueError:
            body = "Use /investigation_feedback JOB_ID " + "|".join(FEEDBACK_LABELS) + " [TEXT]."
        except ScoutError as error:
            body = clean_text(error, 300)
        await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("investigation_url"))
    async def investigation_url_command(message: Message, event_update: Update):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        control.register_user(message.from_user.id)
        parts = (message.text or "").split()
        try:
            if len(parts) != 4:
                raise ValueError
            key = f"bot:{bot_id}:update:{event_update.update_id}"
            job_id, created = InvestigationStore(control.db).request_evidence(
                positive(parts[1]), parts[3], parts[2], key, user_id=message.from_user.id)
            body = f"Investigation #{job_id} {'queued with the reviewed URL' if created else 'already requested'}."
        except ValueError:
            body = "Use /investigation_url JOB_ID public|official|independent HTTPS_URL for a permitted public document."
        except ScoutError as error:
            body = clean_text(error, 300)
        await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("rules_set"))
    async def rules_set_command(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        control.register_user(message.from_user.id)
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) != 3 or parts[1] not in ("priorities", "depriorities"):
            body = RULE_HELP
        else:
            try:
                presets = tuple(dict.fromkeys(value.strip() for value in parts[2].split(",")))
                criteria = " ".join(RULE_PRESETS[value] for value in presets)
                version = EditorialStore(control.db).update_rule(parts[1], criteria)
                body = f"Rule updated · v{version}."
            except KeyError:
                body = RULE_HELP
            except ScoutError as error:
                body = clean_text(error, 200)
        await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.callback_query()
    async def callback(query: CallbackQuery):
        message = query.message
        if (
            not isinstance(message, Message)
            or not allowed_message(message, query.from_user.id)
            or not message.from_user
            or message.from_user.id != bot_id
        ):
            await query.answer("This menu is restricted.", show_alert=True)
            return
        try:
            body, buttons = callback_view(control, query.data or "", user_id=query.from_user.id, request_key=f"callback:{query.id}")
            await message.edit_text(body, reply_markup=buttons, link_preview_options=NO_PREVIEW)
        except TelegramBadRequest:
            await query.answer("This menu is no longer current. Send /menu if needed.")
        except ScoutError as error:
            await query.answer(str(error), show_alert=True)
        except ValueError:
            await query.answer("This action is invalid or outdated.", show_alert=True)
        else:
            await query.answer()

    return dp


async def deliver_notification(bot, control, item):
    body = f"New post in {clean_text(item.title, 100)}"
    if item.raw:
        body += "\n" + (clean_text(item.text, 1100) or "[No text]")
    link = permalink(item.permalink)
    if link:
        body += "\n" + link
    try:
        await bot.send_message(item.user_id, body, link_preview_options=NO_PREVIEW, protect_content=True)
    except TelegramUnauthorizedError:
        control.finish_notification(item.id, "pending")
        raise ScoutError("Telegram rejected the configured bot token.") from None
    except TelegramRetryAfter as error:
        control.finish_notification(item.id, "pending", retry_after=max(1, error.retry_after))
    except (TelegramForbiddenError, TelegramBadRequest):
        control.finish_notification(item.id, "skipped")
    except (TelegramAPIError, OSError, TimeoutError):
        control.finish_notification(item.id, "uncertain")
    else:
        control.finish_notification(item.id, "sent")


async def send_notifications(bot, control, allowed):
    while True:
        item = control.next_notification(allowed)
        if item is None:
            await asyncio.sleep(2)
        else:
            await deliver_notification(bot, control, item)


async def run_bot(control):
    token, allowed = bot_config()
    logger = logging.getLogger("aiogram")
    logger.setLevel(logging.CRITICAL + 1)
    try:
        bot = Bot(token)
    except TokenValidationError:
        raise ScoutError("Telegram bot token format is invalid.") from None
    try:
        rejected = asyncio.Event()

        @bot.session.middleware()
        async def watch_authorization(make_request, current_bot, method):
            try:
                return await make_request(current_bot, method)
            except TelegramUnauthorizedError:
                rejected.set()
                raise

        try:
            async with asyncio.timeout(20):
                identity = await bot.get_me()
                webhook = await bot.get_webhook_info()
        except TelegramUnauthorizedError:
            raise ScoutError("Telegram rejected the configured bot token.") from None
        except (TelegramAPIError, OSError, TimeoutError):
            raise ScoutError("Could not reach the Telegram Bot API.") from None
        if webhook.url:
            raise ScoutError("This bot has an active webhook. Configure a dedicated polling bot.")
        dp = make_dispatcher(control, identity.id, allowed)
        control.recover_notifications()
        polling = asyncio.create_task(dp.start_polling(
            bot, handle_as_tasks=False, handle_signals=False, close_bot_session=False,
            allowed_updates=["message", "callback_query"], polling_timeout=10,
        ))
        deliveries = asyncio.create_task(send_notifications(bot, control, allowed))
        authorization = asyncio.create_task(rejected.wait())
        tasks = (polling, deliveries, authorization)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if authorization in done:
                raise ScoutError("Telegram rejected the configured bot token.")
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        await bot.session.close()
