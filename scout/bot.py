"""Private Bot API controls for Scout's shared local state."""

import asyncio
import io
import json
import logging
import os
import re
import time
import unicodedata
from collections import Counter
from urllib.parse import urlsplit
from datetime import UTC, datetime, timedelta

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.types import ForceReply, BotCommand, BotCommandScopeChat, MessageEntity, BufferedInputFile
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message, Update
from aiogram.utils.token import TokenValidationError

from . import inbox, draft_requests, post_desk, bot_sources, channel_posts, bot_strategy, strategy, publication_history, post_images, x_to_telegram, scheduled_posts
from .bot_access import Team, TEAM_INPUT, owner_context, role_context, operator, permitted, target
from .bot_language import language, language_context, tr, translated_error
from .control import HEARTBEAT_STALE_AFTER, transaction
from .editorial_memory import FEEDBACK_LABELS
from .editorial_store import EditorialStore
from .feed_store import FeedStore
from .investigation_store import InvestigationStore, automatic_candidate
from .operations import Operations, recent_runs, utc_start
from .project_discovery import ProjectBacklog, MAX_DOCUMENT_CHECKS, repository_url
from .recommendations import Recommendations
from .source_permissions import ELIGIBLE_INPUT
from .x_publish import Drafts, connection as x_connection, post_url
from .research import public_url
from .research_progress import reviewable_url
from .local import ScoutError
from .x_sources import DEFAULT_X_INTERVAL, XSources
from .x_quota import XQuota
from .x_discovery import XDiscovery, pasted_lead, popular, POPULAR_LIKES, POPULAR_REPOSTS, POPULAR_REPLIES
from .youtube_discovery import YouTubeDiscovery
from .monid_discovery import (MonidDiscovery, PLATFORMS as MONID_PLATFORMS, RECENT as MONID_RECENT,
                              MAX_ROUNDS as MONID_MAX_ROUNDS, LIMIT as MONID_PAGE_SIZE)
from .x_lead_review import LeadReview, STATUS as X_LEAD_STATUS

PAGE_SIZE = 8
MAX_BACKFILL = 5000
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
SETTING_ACTIONS = {
    "pause": ("paused", True), "resume": ("paused", False),
    "notify_on": ("notifications", True), "notify_off": ("notifications", False),
    "raw_on": ("raw", True), "raw_off": ("raw", False),
}
SOURCE_ACTIONS = {"enable", "disable", "remove", "notify_on", "notify_off"}
DAILY_LIMIT_FIELDS = {"candidates": "admissions", "codex": "codex_calls", "investigations": "investigations"}
DAILY_LIMIT_HELP = "Use /limits candidates|codex|investigations VALUE. Enter 0 or off to remove a cap."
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
    "Separate preset names with commas: "
)
SOCIAL_SOURCE_HELP = (
    "Use /source_add telegram @CHANNEL or /source_add x @HANDLE [SECONDS].\n"
    "Telegram channels must already be joined by Scout’s collector account. Select channels you’re authorized to monitor.\n"
    "X collection requires authorized source and credential settings."
)


def clean_text(value, limit=200):
    text = str(value) if value is not None else ""
    text = " ".join("".join(" " if ch != "\u200c" and unicodedata.category(ch).startswith("C") else ch for ch in text).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def positive(value: str, maximum: int = 2**63 - 1) -> int:
    value = value.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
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
    def button(title, data):
        style = None
        if data in {"desk", "shortlist", "ready:News"} or data.startswith(("card:", "translate:")):
            style = "primary"
        elif data.endswith(":approve"):
            style = "success"
        elif data.endswith((":remove", ":reject")):
            style = "danger"
        return InlineKeyboardButton(text=tr(title), callback_data=data, style=style)

    return InlineKeyboardMarkup(inline_keyboard=[
        row for row in ([button(title, data) for title, data in row if permitted(role_context.get(), data)] for row in rows) if row
    ])


def feedback_buttons(prefix, job_id, *, more=False):
    def decision(action):
        return FEEDBACK_LABELS[action], f"{prefix}:decision:{job_id}:{action}"

    if more:
        return [[decision("needs_research"), decision("misleading")],
                [decision("already_known"), decision("not_interesting")]]
    return [[decision("approve"), decision("reject")],
            [decision("hands_on"), ("More feedback", f"feedback:{prefix}:{job_id}")]]


def home(control):
    sched_count = scheduled_posts.count_scheduled(control.db) if operator() else 0
    sched_btn = (
        (f"{tr('📅 Scheduled queue')} · {sched_count}", "sched_list")
        if sched_count else
        ("📅 Scheduled queue", "sched_list")
    )
    last_row = [("⚙ Settings", "settings"), sched_btn] if operator() else [("⚙ Settings", "settings"), ("Language · فارسی", "language")]
    return tr("✦  Miss AI   /   Scout\n\nOpen Picks for today's best ideas, or Ready posts for X & Telegram drafts.\n\nPaste an X or project link here to add a lead."), keyboard([
        [("📰 News", "ready:News"), ("✍️ Ready posts", "desk")],
        [("🔥 Picks", "shortlist"), ("🔁 X → Telegram", "x2tg")],
        [("＋ Add an idea", "add_idea"), ("Sources", "social_sources")],
        last_row,
    ])


def team_page(control):
    if role_context.get() != "owner":
        raise ScoutError(tr("This action requires owner access."))
    lines = [tr("Team management"), tr("Ask a new member to send /my_id to Scout and share their numeric Telegram ID. Then choose Add team member."),
             tr("Admin: manage Scout and approve publication. Editor: prepare drafts and give feedback. Owner: manage team access."),
             tr("Team members can access independently authored project ideas. Source-specific private grants stay with their approved reviewer.")]
    rows = [[("Add team member", "input:team_member"), ("My Telegram ID", "myid")]]
    for user, role, _ in Team(control.db).members():
        other = "editor" if role == "admin" else "admin"
        lines.append(f"{user} · {tr(role)}")
        rows.append([(tr("Change to {0}", tr(other)), f"team:{user}:{other}"), (tr("Remove {0}", user), f"team:{user}:remove")])
    return "\n\n".join(lines), keyboard([*rows, [("Settings", "settings"), ("Menu", "home")]])


def navigation(control, action):
    if action == "language":
        return "Choose your language\nزبان را انتخاب کنید", keyboard([
            [("English", "language:en"), ("فارسی", "language:fa")], [("Menu", "home")],
        ])
    if action == "guide":
        return tr("How to use Scout\n\n1. Open Shortlist and choose an idea. X and Telegram show where it fits. Both means either channel.\n\n2. Open the report and tap a claim to see its sources.\n\n3. Approve or reject to save feedback. Only Approve and Publish sends a public post.\n\nType ideas, leads, reports or menu. To open a specific item, type idea 12 or report 12."), keyboard([
            [("✍️ Ready posts", "desk"), ("Add an idea", "add_idea")],
            [("Draft for X", "draft_help"), ("Menu", "home")],
        ])
    if action == "draft_help":
        return tr("Draft for X\n\nCreate or open a draft and review its exact text before publishing."), keyboard([
            [("Create X draft", "input:x_new"), ("My X drafts", "x_drafts:0")],
            [("Add an idea", "add_idea"), ("Menu", "home")],
        ])
    if action == "add_idea":
        return tr("Add an idea\n\nPaste any tool website, offer link, GitHub repo, X link, or short idea note directly here."), keyboard([
            [("＋ Paste URL or idea", "input:quick_idea"), ("Paste X lead", "input:add_lead")],
            [("🔎 X leads", "x_leads"), ("Menu", "home")],
        ])
    if action == "settings":
        if not operator():
            return tr("Settings"), keyboard([
                [("📚 Reports", "reports_home"), ("Recommendation alerts", "recommendations")],
                [("Language · فارسی", "language"), ("My Telegram ID", "myid")],
                [("Menu", "home")],
            ])
        return tr("Settings\n\nManage strategy, queues, reports, limits and health."), keyboard([
            [("🎯 Behavior & strategy", "strategy"), ("📡 Live activity", "stats_activity:0")],
            [("📥 Inbox", "inbox"), ("📚 Reports", "reports_home")],
            [("📊 Statistics", "statistics"), ("⏱ Daily limits", "daily_limits")],
            [("🔎 Discovery backlog", "project_backlog:pending:0"), ("🔔 Alerts", "alerts")],
            [("Channel permissions", "channel_check"), ("👥 Team management", "team")],
            [("Language · فارسی", "language"), ("Menu", "home")],
        ])
    state = control.settings()
    if action == "alerts":
        news_on = scheduled_posts.news_alerts_enabled(control.db)
        digest_on = scheduled_posts.daily_digest_enabled(control.db)
        return tr("🔔 Alerts\n\nControl breaking AI news pings and your calm 10:00 Tehran daily channel digest."), keyboard([
            [("🔕 Mute breaking news alerts", "news_alerts:0") if news_on else ("🔔 Enable breaking news alerts", "news_alerts:1")],
            [("🔕 Mute daily 10:00 digest", "daily_digest:0") if digest_on else ("🔔 Enable daily 10:00 digest", "daily_digest:1")],
            [("⚙️ Raw channel alerts", "alerts_legacy")],
            [("Settings", "settings"), ("Menu", "home")],
        ])
    if action == "alerts_legacy":
        return tr("Alerts\n\nRecommendation alerts are personal. Telegram post alerts and text previews apply to all subscribed reviewers."), keyboard([
            [("Recommendation alerts", "recommendations")],
            [("Disable notifications", "setting:notify_off") if state.notifications else ("Enable notifications", "setting:notify_on")],
            [("Hide text in alerts", "setting:raw_off") if state.raw else ("Include text in alerts", "setting:raw_on")],
            [("🔔 Alerts", "alerts"), ("Menu", "home")],
        ])
    return tr("Telegram collection"), keyboard([
        [("Collected posts", "posts"), ("Health", "health")],
        [("Backfill", "backfill"), ("Jobs", "jobs")],
        [("Resume collection", "setting:resume") if state.paused else ("Pause collection", "setting:pause")],
        [("Sources", "social_sources"), ("Menu", "home")],
    ])


def utc_display(seconds) -> str:
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%d %H:%M:%S UTC") if seconds is not None else tr("Never")


def next_review_slot():
    next_slot = (int(time.time()) // 1800 + 1) * 1800
    tehran = datetime.fromtimestamp(next_slot, UTC) + timedelta(hours=3, minutes=30)
    return tr("Next scheduled review · {0} UTC · {1} Tehran",
              datetime.fromtimestamp(next_slot, UTC).strftime("%H:%M"), tehran.strftime("%H:%M"))


LIMIT_OPTIONS = {
    "codex": ("Shared Codex calls", (16, 32, 64, 100, 200, 300)),
    "writing": ("Writing batches", (1, 4, 8, 16, 24, post_desk.MAX_WRITING_BATCHES)),
    "images": ("Daily images", (10, 20, 30, 50, 100, 0)),
    "documents": ("Documentation checks", (24, 48, 96, 144, MAX_DOCUMENT_CHECKS)),
    "monid": ("Monid searches per platform", (1, 2, 4, 6, 8)),
    "candidates": ("Candidate admissions", (25, 50, 100, 200, 500)),
    "investigations": ("Investigation attempts", (5, 10, 20, 50, 100)),
    "evidence": ("Public research requests", (30, 50, 100, 200, 300)),
    "editorial_queue": ("Editorial queue size", (10, 20, 30, 50, 100)),
    "research_queue": ("Research queue size", (2, 5, 10, 20, 30)),
}

LIMIT_DESCRIPTIONS = {
    "codex": "Total Codex calls for editorial review, research and writing. The provider's included allowance also applies.",
    "writing": "Writing and translation batches, up to three items per batch.",
    "images": "Daily cover image generations for Ready posts (UTC). Uses your shared Codex allowance; Off removes the separate image cap.",
    "documents": "Automatic documentation checks that can turn project leads into eligible editorial candidates.",
    "monid": "One search per platform in each round. The total daily limit is three times this setting.",
    "candidates": "New editorial jobs admitted per UTC day.",
    "investigations": "Research attempts per UTC day, including retries.",
    "evidence": "Public searches and evidence-page requests per UTC day, subject to existing retrieval permissions. Cached pages do not consume this budget.",
    "editorial_queue": "Maximum eligible editorial jobs waiting or running at once.",
    "research_queue": "Maximum eligible research jobs waiting or running at once.",
}


def current_limits(db):
    post_desk.initialize(db)
    post_images.initialize(db)
    limits = Operations(db).settings()
    start = post_desk.utc_start(time.time())
    used, limits["writing"] = post_desk.writing_limits(db, start)
    limits["images"] = post_images.daily_limit(db)
    limits["documents"] = ProjectBacklog(db).limit()
    limits["monid"] = MonidDiscovery(db).limit()
    limits["evidence"] = InvestigationStore(db).settings()["request_budget"]
    return {key: limits[DAILY_LIMIT_FIELDS.get(key, key)] for key in LIMIT_OPTIONS}


def limit_value(value):
    return str(value) if value else tr("Off")


def daily_limits_page(control):
    db = control.db
    limits = current_limits(db)
    start = post_desk.utc_start(time.time())
    usage = dict(db.execute("""SELECT 'codex',count(*) FROM codex_calls WHERE started_at>=?
        UNION ALL SELECT 'candidates',count(*) FROM editorial_jobs WHERE enqueued_at>=?
        UNION ALL SELECT 'investigations',count(*) FROM investigation_attempts WHERE started_at>=?""",
        (start, start, start)))
    ops = Operations(db)
    for queue in ("editorial","research"):
        usage[queue+"_queue"] = ops.queue_count(queue)
    usage["writing"] = post_desk.writing_limits(db, start)[0]
    usage["images"] = post_images.used(db)
    usage["documents"] = ProjectBacklog(db).usage()
    usage["evidence"] = db.execute("SELECT count(*) FROM investigation_fetches WHERE started_at>=?", (start,)).fetchone()[0]
    monid_usage={row["platform"]:row["searches"] for row in MonidDiscovery(db).daily(start)}
    usage["monid"]=" · ".join(f"{tr(label)} {monid_usage.get(platform,0)}" for platform,label in
                             (("youtube","YouTube"),("reddit","Reddit"),("tiktok","TikTok")))
    lines = [tr("Daily limits · Reset at 00:00 UTC"), ""]
    limit_buttons = []
    for key, (label, _) in LIMIT_OPTIONS.items():
        if key == "monid" and not any(monid_usage.values()):
            continue
        if key == "editorial_queue":
            lines.extend(["", tr("Queues · Eligible waiting and running")])
        lines.append(f"{tr(label)} · {limit_value(limits[key])}   {tr('Used')} {usage[key]}")
        limit_buttons.append((tr(label), f"limit:{key}"))
    rows = [limit_buttons[i:i + 2] for i in range(0, len(limit_buttons), 2)]
    lines.extend(["",tr("Blocked historical jobs · Editorial {0} · Research {1}",
                       ops.blocked_queue_count("editorial"),ops.blocked_queue_count("research")),
                  tr("Off means unlimited. Writing uses the same Codex budget. Included allowance is checked before calls.")])
    if db.execute("SELECT 1 FROM codex_suspension").fetchone():
        lines.append(tr("Codex paused pending allowance check."))
    rows.extend([[("Other limits", "fixed_limits"), ("Daily stats", "daily:today")],
                 [("Settings", "settings"), ("Menu", "home")]])
    return "\n".join(lines), keyboard(rows)


def edit_limit(control, data):
    _, key, *args = data.split(":")
    if key not in LIMIT_OPTIONS or not operator():
        raise ValueError
    db = control.db
    label, options = LIMIT_OPTIONS[key]
    current = current_limits(db)[key]
    if not args:
        choices = [(limit_value(n), f"limit:{key}:{current}:{n}") for n in options if n != current]
        rows = [choices[:3], choices[3:], [("Custom value",f"input:limit_custom:{key}:{current}")],
                [("Cancel", "daily_limits")]]
        body = tr("{0} · Current {1}\nChoose a new limit.", tr(label), limit_value(current))
        body += "\n\n" + tr(LIMIT_DESCRIPTIONS[key])
        if key in DAILY_LIMIT_FIELDS:
            body += "\n\n" + tr(DAILY_LIMIT_HELP)
        return body, keyboard(rows)
    if len(args) not in (2, 3):
        raise ValueError
    new = int(args[1])
    minimum, maximum = {
        "writing": (1, post_desk.MAX_WRITING_BATCHES),
        "images": (0, post_images.MAX_IMAGE_DAILY_LIMIT),
        "documents": (1, MAX_DOCUMENT_CHECKS),
        "monid": (1, MONID_MAX_ROUNDS),
    }.get(key, (0, 10000))
    if not minimum <= new <= maximum:
        raise ValueError
    if str(current) != args[0]:
        return daily_limits_page(control)
    if len(args) == 2:
        return (f"{tr(label)}\n{limit_value(current)} → {limit_value(new)}",
                keyboard([[("Apply limit", data + ":apply"), ("Cancel", "daily_limits")]]))
    if args[2] != "apply":
        raise ValueError
    with transaction(db):
        if current_limits(db)[key] == current:
            if key == "writing":
                db.execute("INSERT OR REPLACE INTO bot_writing_limits VALUES (1,?)", (new,))
            elif key == "images":
                post_images.set_daily_limit(db, new)
            elif key == "documents":
                ProjectBacklog(db).configure(new)
            elif key == "monid":
                MonidDiscovery(db).configure(new)
            elif key == "evidence":
                db.execute("UPDATE investigation_settings SET request_budget=? WHERE id=1", (new,))
            else:
                Operations(db).configure(**{DAILY_LIMIT_FIELDS.get(key, key): new})
    return daily_limits_page(control)


def feed_label(url):
    return url if role_context.get() == "owner" else (urlsplit(url).hostname or tr("Feed"))


def telegram_label(title, username):
    if role_context.get() == "owner":
        return title
    return f"@{username}" if username else tr("Private channel")


def feeds_view(control, action, number):
    feeds = FeedStore(control.db)
    strategy.initialize(control.db)
    if action in {"feeds", "archived"}:
        archived = action == "archived"
        rows = control.db.execute("""SELECT id,url,enabled FROM feed_sources
            WHERE (id IN (SELECT source FROM archived_feeds))=? ORDER BY id LIMIT ? OFFSET ?""",
            (archived, PAGE_SIZE + 1, number * PAGE_SIZE)).fetchall()
        links = [[(f"#{row['id']} · {clean_text(feed_label(row['url']), 45)} · {tr('On') if row['enabled'] else tr('Off')}",
                   f"feed:{row['id']}")] for row in rows[:PAGE_SIZE]]
        nav = [("Previous", f"{action}:{number - 1}")] if number else []
        if len(rows) > PAGE_SIZE:
            nav.append(("Next", f"{action}:{number + 1}"))
        return (tr("RSS and Atom feeds"),
                keyboard([*links, *([nav] if nav else []),
                          [("Feeds", "feeds:0")] if archived else [("Add feed", "input:add_feed"), ("Archived feeds", "archived:0")],
                          [("Menu", "home")]]))
    if action == "archive":
        feeds.source(number)
        return tr("Stop collection and archive this feed? History stays available."), keyboard([
            [("Archive feed", f"archive_yes:{number}"), ("Cancel", f"feed:{number}")]])
    if action == "archive_yes":
        with transaction(control.db):
            feeds.source(number)
            control.db.execute("UPDATE feed_sources SET enabled=0,revision=revision+1 WHERE id=?", (number,))
            control.db.execute("INSERT OR IGNORE INTO archived_feeds VALUES (?)", (number,))
        return feeds_view(control, "feeds", 0)
    if action == "restore_feed":
        with control.db:
            control.db.execute("DELETE FROM archived_feeds WHERE source=?", (number,))
    if control.db.execute("SELECT 1 FROM archived_feeds WHERE source=?", (number,)).fetchone():
        return feed_label(feeds.source(number)["url"]), keyboard([[("Restore feed", f"restore_feed:{number}"), ("Feeds","feeds:0")]])
    if action in {"feed_enable", "feed_disable"}:
        feeds.enable(number, action == "feed_enable")
    row = feeds.source(number)
    granted = bool(row["basis"]) and (row["expires_at"] is None or row["expires_at"] > time.time())
    collected = control.db.execute("SELECT count(*) FROM feed_occurrences WHERE source_id=?", (number,)).fetchone()[0]
    lines = [tr("Feed #{0}", number), feed_label(row["url"]), tr("Collection · {0}", tr('on' if granted and row['enabled'] else 'off')),
             tr("Permission · {0}",
                 tr('AI and collection' if granted and row['ai'] else 'collection only' if granted else 'missing or expired')),
             tr("Interval · {0} seconds", row['interval']), tr("Items · {0} · Last poll · {1}", collected, utc_display(row['last_success']))]
    if row["backfill_limit"]:
        lines.append(tr("Backfill queued · up to {0} items", row['backfill_limit']))
    if row["error"] and role_context.get() == "owner":
        lines.append(tr("Last error · ") + clean_text(row["error"], 70))
    buttons = [[("Disable", f"feed_disable:{number}")]] if row["enabled"] else [[("Enable", f"feed_enable:{number}")]] if granted else []
    return "\n".join(lines), keyboard([
        [("Source stats", f"source_stats:web:{number}"), ("Related posts", f"related:web:{number}:0")],
        *buttons, [("Backfill", f"history:web:{number}"), ("Polling interval", f"interval:web:{number}")],
        [("Archive feed", f"archive:{number}")],
        [("Feeds", "feeds:0"), ("Menu", "home")]])


def source_list(control, action, page):
    offset = page * PAGE_SIZE
    joined = action == "joined"
    rows = (control.catalog_page if joined else control.source_page)(offset, PAGE_SIZE + 1)
    buttons = []
    for row in rows[:PAGE_SIZE]:
        title = clean_text(telegram_label(row.title, row.username), 45) or tr("Channel")
        label = f"{title} · {row.id}" if joined else f"{title} · {tr('On') if row.enabled else tr('Off')}"
        buttons.append([(label, f"{'add' if joined else 'source'}:{row.id}")])
    navigation = []
    if page:
        navigation.append(("Previous", f"{action}:{page - 1}"))
    if len(rows) > PAGE_SIZE:
        navigation.append(("Next", f"{action}:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    if joined:
        body = tr("Joined channels available to add")
        if not rows:
            body += tr("\nNo eligible channels on this page. The collector refreshes this list periodically.")
    else:
        body = tr("Telegram channels") if rows else tr("No configured Telegram channels on this page.")
        buttons.append([("Add joined channel", "joined:0")])
    return body, keyboard([*buttons, [("Sources", "social_sources"), ("Menu", "home")]])


def source_detail(control, channel_id):
    source = control.source(channel_id)
    if source is None:
        raise ScoutError(tr("This source is no longer configured."))
    label = clean_text(telegram_label(source.title, source.username)) or tr("Channel")
    action = "disable" if source.enabled else "enable"
    notices = "notify_off" if source.notifications else "notify_on"
    progress = control.source_progress(channel_id)
    lines = [label, tr("Channel ID {0}", channel_id), tr("Collection {0}", tr('on' if source.enabled else 'off')),
             tr("Notifications {0}", tr('on' if source.notifications else 'off'))]
    if source.username:
        lines.insert(1, f"@{clean_text(source.username, 32)}")
    lines.append(tr("Stored posts {0} · History checkpoint {1}",
        progress['posts'],
        progress['checkpoint']))
    body = "\n".join(lines)
    return body, keyboard([
        [("Source stats", f"source_stats:tg:{channel_id}"), ("Related posts", f"related:tg:{channel_id}:0")],
        [(action.title(), f"act:{channel_id}:{action}")],
        [(tr("Disable notifications") if source.notifications else tr("Enable notifications"), f"act:{channel_id}:{notices}")],
        [("Backfill", f"history:tg:{channel_id}"), ("Remove", f"confirm:{channel_id}")],
        [("Telegram channels", "sources:0"), ("Menu", "home")],
    ])


def social_sources_page():
    description = ("Choose a source to see its status, add an account or manage collection."
                   if operator() else "Choose a source to see collection status and statistics.")
    return tr("Sources\n\n") + tr(description), keyboard([
        [("Telegram channels", "sources:0"), ("X accounts", "x_sources:0")],
        [("RSS and Atom feeds", "feeds:0"), ("🔥 Viral discovery", "trending")],
        [("Telegram collection", "collection"), ("Add a source", "source_help")],
        [("Menu", "home")],
    ])


def x_source_list(sources, page):
    rows = sources.page(page * PAGE_SIZE, PAGE_SIZE + 1)
    buttons = [[(f"@{row['handle']} · {tr('Requested') if row['monitoring_requested'] else tr('Off')}",
                 f"x_source:{row['id']}")] for row in rows[:PAGE_SIZE]]
    nav = [("Previous", f"x_sources:{page - 1}")] if page else []
    if len(rows) > PAGE_SIZE:
        nav.append(("Next", f"x_sources:{page + 1}"))
    return (
        tr("X accounts"),
        keyboard([*buttons, *([nav] if nav else []), [("Add X account", "input:add_x")],
                  [("Sources", "social_sources"), ("Menu", "home")]]),
    )


def x_source_detail(sources, source_id):
    from .x_collection import XCollection

    source = sources.inspect(source_id)
    requested = source["monitoring_requested"]
    action = "disable" if requested else "enable"
    status = XCollection(sources.db).status(source_id)
    approval = sources.db.execute("SELECT approved FROM x_provider_accounts WHERE label=?",
                                  (source["account"],)).fetchone()
    collection = tr("Collection unavailable · Provider approval pending")
    if status and status["authorized"] and approval and approval["approved"]:
        collection = (
            tr("Collector status {0}\nBackfill {1} · {2} pages queued\nTimeline gaps {3}",
                tr(status['status'].replace('_', ' ')),
                tr(status['history_status'].replace('_', ' ')),
                status['history_remaining'],
                status['gaps'])
        )
    grant = sources.db.execute(bot_sources.SOURCE_GRANTS["x"], (source_id,)).fetchone()
    text = (tr("@{0} · X source #{1}\nMonitoring preference {2}\n{3}\nPolling interval {4} seconds\nCredential allocation {5}",
        source['handle'],
        source_id,
        tr('on' if requested else 'off'),
        collection,
        source['interval_seconds'],
        (source['account'] or tr('Unassigned')) if role_context.get() == 'owner' else tr('Restricted')))
    text += "\n" + tr("Full-text AI intake · {0}", tr("Active grant" if grant and grant[0] else "No active grant"))
    return text, keyboard([
        [("Source stats", f"source_stats:x:{source_id}"), ("Related posts", f"related:x:{source_id}:0")],
        [(tr("Disable monitoring preference") if requested else tr("Request monitoring"), f"x_act:{source_id}:{action}")],
        [("Polling interval", f"interval:x:{source_id}"), ("Free credential", f"x_budget:{source_id}")],
        [("Remove", f"x_confirm:{source_id}")],
        [("X accounts", "x_sources:0"), ("Sources", "social_sources")],
    ])


def source_stats_page(control, kind, source, reviewer, page=0):
    stats = bot_sources.status(control.db, kind, source, reviewer)
    if stats is None:
        raise ScoutError(tr("This source is no longer configured."))
    platform = {"web": "Web", "x": "X", "tg": "Telegram"}[kind]
    timestamp = "Latest collected entry" if kind == "web" else "Newest retained post"
    label = stats["label"]
    if kind == "web":
        label = feed_label(label)
    elif kind == "tg" and role_context.get() != "owner":
        channel = control.source(source)
        label = telegram_label(label, channel.username if channel else None)
    lines = [
        tr("Source stats") + f" · {tr(platform)} #{source}\n" + clean_text(label, 90),
        tr("Full-text AI intake · {0}", tr("Active grant" if stats["grant"] else "No active grant")),
        tr("Retained items · {0}\n{1} · {2}", stats["retained"], tr(timestamp), utc_display(stats["last"])),
        tr("Direct editorial inputs · {0}\nWithout a direct or duplicate input · {1}", stats["linked"], stats["unlinked"]),
        tr("Covered by a grant and awaiting intake · {0}", stats["waiting"]),
    ]
    if kind == "web":
        lines.append(tr("Same item admitted through another feed · {0}", stats["shared"]))
    if kind == "x" and stats["shared"]:
        lines.append(tr("Same post admitted through another account · {0}", stats["shared"]))
    if stats["sampled"]:
        lines.append(tr("Project links matched to a candidate · {0} of the latest {1} posts",
                        stats["project_matches"], stats["sampled"]))
    lines.extend([
        tr("Editorial waiting or running · {0}\nScreened · {1} · Discarded · {2}",
           stats["editorial_pending"], stats["screened"], stats["discarded"]),
        tr("Research waiting or running · {0}\nCompleted reports · {1} · With validated support · {2}",
           stats["research_pending"], stats["reports"], stats["supported"]),
        tr("Recommendations sent to you · {0}\nInputs with a failed job · {1}\nInputs ineligible now · {2}",
           stats["sent"], stats["failed"], stats["blocked"]),
        tr("Stage counts use the latest jobs for directly linked retained items. Items without an input may be filtered, collection-only, or waiting for intake."),
    ])
    back = {"web": "feed", "x": "x_source", "tg": "source"}[kind]
    return "\n\n".join(lines), keyboard([
        [("Related posts", f"related:{kind}:{source}:0"), ("Refresh", f"source_stats:{kind}:{source}:{page}")],
        [("🔎 Discovery backlog", f"project_source:{kind}:{source}:0")] if role_context.get()=="owner" or bot_sources.shared_project_source(control.db,kind,source) else [],
        [("Source settings", f"{back}:{source}"), ("Source comparison", f"stats_sources:{kind}:{page}")],
        [("📊 Statistics", "statistics"), ("Sources", "social_sources")],
    ])


def activity_page(control, offset, user_id):
    db = control.db
    ops = Operations(db)
    now = time.time()
    day = datetime.now(UTC).date() - timedelta(days=offset)
    start = utc_start(now) - offset * 86400
    bounds = (start, start + 86400)
    daily = ops.daily(day)
    actions = daily["editorial_actions"]
    attempts = db.execute("SELECT count(*) FROM investigation_attempts WHERE started_at>=? AND started_at<?",
                          bounds).fetchone()[0]
    reports = db.execute("""SELECT r.report FROM investigation_reports r JOIN investigation_jobs j ON j.id=r.job_id
        WHERE j.checked_at>=? AND j.checked_at<?""", bounds).fetchall()
    supported = sum(bool(report.get("claims")) and all(c["status"] == "supported" for c in report["claims"])
                    and not report.get("incomplete") and not report.get("questions")
                    for report in (json.loads(row[0]) for row in reports))
    settings = ops.settings()
    lines = [tr("📡 Live activity") + " · " + day.isoformat() + " UTC"]
    if offset == 0:
        runs = recent_runs(db, 1)
        if runs:
            run = runs[0]
            lines.append(tr("Last scheduled run · {0}\nResult · {1}", utc_display(run["started"]), tr(run["stage"])))
            if run["finished"] and run["stage"] != "interrupted":
                lines.append(tr("Finished · {0}", utc_display(run["finished"])))
            if now - (run["finished"] or run["started"]) > 45 * 60:
                lines.append(tr("Scheduled run overdue · check worker health."))
        else:
            lines.append(tr("Run tracking begins with the next scheduled check."))
        lines.append(next_review_slot())
        lines.append(tr("X posts currently retained · {0}", db.execute("SELECT count(*) FROM x_timeline_posts").fetchone()[0]))
        state = control.overview()
        lines.append(tr("Telegram collector heartbeat · {0}\nLast successful web poll · {1}\nLast completed X poll · {2}",
            utc_display(state["heartbeat"]),
            utc_display(db.execute("SELECT max(last_success) FROM feed_sources WHERE enabled=1").fetchone()[0]),
            utc_display(db.execute("SELECT max(poll_finished) FROM x_collection_state WHERE authorized=1").fetchone()[0])))
    lines.extend([
        tr("📥 Collected · Telegram {0} · Web {1}", daily["collected_posts"], daily["feed_items_collected"]),
        tr("🧠 Editorial · {0} evaluated\nRejected {1} · Shortlisted {2} · Other {3}",
           sum(actions.values()), actions.get("discard", 0), actions.get("investigate", 0) + actions.get("review", 0),
           sum(n for key,n in actions.items() if key not in ("discard","investigate","review"))),
        tr("🔍 Evidence · {0} reports\nAll claims supported {1} · Incomplete or unsupported {2}",
           len(reports), supported, len(reports)-supported),
        tr("✅ Private deliveries · {0}", daily["recommendation_delivery"].get("sent", 0)),
        tr("Codex calls · {0} · Editorial {1} · Research {2}", daily["shared_codex_calls"],
           daily["editorial_usage"]["calls"], daily["research_usage"]["calls"]),
    ])
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='monid_discovery_runs'").fetchone():
        monid=MonidDiscovery(db)
        today_monid=monid.daily(start)
        if today_monid:
            lines.append(tr("Monid searches · {0}/{1} · Confirmed free {2}",sum(r["searches"] for r in today_monid),
                monid.limit()*3,sum(r["free_searches"] for r in today_monid)))
        for row in today_monid:
            label={"youtube":"YouTube","reddit":"Reddit","tiktok":"TikTok"}[row["platform"]]
            lines.append(tr("Monid · {0} · Searches {1} · Results {2} · Saved observations {3}",
                tr(label),row["searches"],row["returned"],row["saved"]))
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='project_document_checks'").fetchone():
        docs = dict(db.execute("""SELECT status,count(*) FROM project_document_checks
            WHERE attempted_at>=? AND attempted_at<? GROUP BY status""",bounds))
        if docs:
            lines.append(tr("Latest retained documentation check results · {0}",sum(docs.values())) + "\n" +
                         " · ".join(f"{tr(status)} {count}" for status,count in sorted(docs.items())))
    if offset == 0:
        calls, cap, blocker = review_budget(control, now)
        backlog = ProjectBacklog(db)
        counts = Counter(project_group(r) for r in backlog.rows())
        ready, flags = available_posts(control, user_id)
        waiting_writing = sum(post_desk.needs_draft(r) for r, _ in ready if flags.get(r["id"]) != "archived")
        waiting = db.execute(f"""SELECT i.name,i.text,r.evaluation FROM editorial_results r JOIN editorial_jobs e ON e.id=r.job_id
            JOIN editorial_inputs i ON i.id=e.input_id WHERE {ELIGIBLE_INPUT}
            AND json_extract(r.evaluation,'$.next_action') IN ('investigate','review')
            AND NOT EXISTS (SELECT 1 FROM investigation_jobs j WHERE j.editorial_id=e.id)""").fetchall()
        research_settings = InvestigationStore(db).settings()
        qualified = sum(automatic_candidate(row["name"],row["text"],json.loads(row["evaluation"]),research_settings)
                        is not None for row in waiting)
        writing, writing_cap = post_desk.writing_limits(db, start)
        lines.extend([
            tr("⏳ Waiting now · Editorial {0} · Research jobs {1}\nShortlisted without a research job {2} · Meets research threshold {3}\nVerified drafts awaiting writing {4}",
               ops.queue_count("editorial"), ops.queue_count("research"), len(waiting), qualified, waiting_writing),
            tr("Project leads pending {0} · Checked without admission {1}",counts["pending"], counts["checked"]),
            tr("Daily limits · Codex {0}/{1} · Research {2}/{3}\nDocumentation {4}/{5} · Writing {6}/{7}",
               calls, cap or "∞", attempts, settings["investigations"] or "∞",
               backlog.usage(now), backlog.limit(), writing, writing_cap),
            tr("Public research requests · {0}/{1}", daily["public_requests"], research_settings["request_budget"] or "∞"),
        ])
        if blocker:
            lines.append("⛔ " + tr(blocker))
        if settings["investigations"] and attempts >= settings["investigations"]:
            lines.append("⛔ " + tr("Daily investigation limit reached."))
        if research_settings["request_budget"] and daily["public_requests"] >= research_settings["request_budget"]:
            lines.append("⛔ " + tr("Daily public research request limit reached."))
        if writing >= writing_cap:
            lines.append(tr("Daily writing limit reached · resets at 00:00 UTC."))
        if backlog.usage(now) >= backlog.limit():
            lines.append(tr("Documentation limit reached · resets at 00:00 UTC."))
        lines.append(tr("Shortlisted items still need evidence, and project leads need authorized documentation."))
    return "\n\n".join(lines), keyboard([
        [("Rejected", f"stats_results:{offset}:discard:0"), ("Shortlisted", f"stats_results:{offset}:shortlist:0")],
        [("Evidence results", f"stats_results:{offset}:research:0"), ("Recent runs", "stats_runs")],
        [("Today", "stats_activity:0"), ("Yesterday", "stats_activity:1"), ("Last 7 days", "stats_week")],
        [("Queues", "stats_queues"), ("🔎 Discovery backlog", "project_backlog:pending:0")],
        [("✍️ Ready posts", "desk"), ("Source comparison", "stats_sources")],
        [("🔥 Viral discovery","trending")],
        [("⏱ Daily limits", "daily_limits"), ("Refresh", f"stats_activity:{offset}")],
        [("Menu", "home")]])


def activity_results(control, offset, kind, page):
    db = control.db
    post_desk.initialize(db)
    start = utc_start(time.time()) - offset * 86400
    bounds = (start, start + 86400)
    shared = "" if role_context.get() == "owner" else f"AND {TEAM_INPUT}"
    if kind == "research":
        rows = db.execute(f"""SELECT j.id,j.name,r.report AS result FROM investigation_jobs j
            JOIN investigation_reports r ON r.job_id=j.id
            LEFT JOIN editorial_jobs e ON e.id=j.editorial_id LEFT JOIN editorial_inputs i ON i.id=e.input_id
            WHERE j.checked_at>=? AND j.checked_at<? {shared} ORDER BY j.checked_at DESC
            LIMIT ? OFFSET ?""", (*bounds, PAGE_SIZE+1, page*PAGE_SIZE)).fetchall()
    else:
        actions = ("discard", "discard") if kind == "discard" else ("investigate", "review")
        rows = db.execute(f"""SELECT e.id,i.name,i.text,r.evaluation AS result FROM editorial_results r
            JOIN editorial_jobs e ON e.id=r.job_id JOIN editorial_inputs i ON i.id=e.input_id
            WHERE r.completed_at>=? AND r.completed_at<? AND json_extract(r.evaluation,'$.next_action') IN (?,?)
            {shared} ORDER BY r.completed_at DESC LIMIT ? OFFSET ?""",
            (*bounds, *actions, PAGE_SIZE+1, page*PAGE_SIZE)).fetchall()
    heading = {"research":"Evidence results","discard":"Rejected","shortlist":"Shortlisted"}[kind]
    lines = [tr(heading) + " · " + datetime.fromtimestamp(start, UTC).date().isoformat()]
    buttons = []
    for row in rows[:PAGE_SIZE]:
        value = json.loads(row["result"])
        copy = post_desk.get_copy(db,row["id"]) if kind == "research" else post_desk.idea_copy(db,row["id"])
        title = copy["title"] if language.get()=="fa" and copy else idea_name(row["name"],75)
        if kind == "research":
            claims = value["claims"]
            unresolved = next((c for c in claims if c["status"] != "supported"),None)
            reason = (unresolved["reason"] if unresolved else next(iter(value.get("questions") or []), value.get("summary","")))
            if language.get()=="fa" and copy:
                translated = copy["claims"]
                reason = translated[claims.index(unresolved)]["reason"] if unresolved and len(translated)==len(claims) else copy["summary"]
            detail = tr("Supported claims {0}/{1}",sum(c["status"]=="supported" for c in claims),len(claims))
            if value.get("incomplete") or value.get("questions"):
                detail += " · " + tr("Further evidence needed")
            action = f"investigation:report:{row['id']}"
        else:
            detail = tr(value["next_action"])
            if kind == "shortlist":
                job = db.execute("""SELECT j.state,r.report FROM investigation_jobs j LEFT JOIN investigation_reports r
                    ON r.job_id=j.id WHERE j.editorial_id=? ORDER BY j.id DESC LIMIT 1""",(row["id"],)).fetchone()
                if job and job["report"]:
                    report = json.loads(job["report"])
                    detail = tr("Supported claims {0}/{1}",sum(c["status"]=="supported" for c in report["claims"]),len(report["claims"]))
                    if report.get("incomplete") or report.get("questions"):
                        detail += " · " + tr("Further evidence needed")
                elif job:
                    detail = tr("Evidence review · {0}",tr(job["state"]))
                elif automatic_candidate(row["name"],row["text"],value,InvestigationStore(db).settings()):
                    detail = tr("Meets research threshold · no research job")
                else:
                    detail = tr("Below automatic research threshold")
            reason = next(iter(value.get("reasons",[])),value.get("summary",""))
            if language.get()=="fa" and copy:
                reason = copy["summary"]
            action = f"candidate:{row['id']}"
        lines.append(f"#{row['id']} · {clean_text(title,75)}\n{detail} · {clean_text(reason,180)}")
        buttons.append([(f"#{row['id']} · {clean_text(title,40)}",action)])
    if not buttons:
        lines.append(tr("Nothing here yet."))
    return "\n\n".join(lines),keyboard([*buttons,pager(f"stats_results:{offset}:{kind}",page,len(rows)),
        [("📡 Live activity",f"stats_activity:{offset}"),("Menu","home")]])


def run_history_page(control):
    lines = [tr("Recent runs")]
    for row in recent_runs(control.db):
        if row["stage"] == "interrupted":
            lines.append(utc_display(row["started"]) + " · " + tr("interrupted"))
            continue
        bounds = (row["started"],row["finished"] or time.time())
        counts = control.db.execute("""SELECT
            (SELECT count(*) FROM feed_occurrences WHERE collected_at>=? AND collected_at<?),
            (SELECT count(*) FROM editorial_results WHERE completed_at>=? AND completed_at<?),
            (SELECT count(*) FROM investigation_jobs WHERE state='done' AND checked_at>=? AND checked_at<?),
            (SELECT count(*) FROM codex_calls WHERE started_at>=? AND started_at<?)""",bounds*4).fetchone()
        lines.append(utc_display(row["started"]) + " · " + tr(row["stage"]) +
                     ("\n"+tr("Finished · {0}",utc_display(row["finished"])) if row["finished"] else "") +
                     "\n"+tr("During run · Web {0} · Evaluated {1} · Reports {2} · Codex {3}",*counts))
    if len(lines) == 1:
        lines.append(tr("Run tracking begins with the next scheduled check."))
    return "\n\n".join(lines),keyboard([[("Refresh","stats_runs"),("📡 Live activity","stats_activity:0")],
                                           [("Menu","home")]])


def statistics_page(control):
    db = control.db
    post_desk.initialize(db)
    ops = Operations(db)
    today = ops.daily(datetime.now(UTC).date())
    retained = bot_sources.metrics(db)
    lines = [tr("📊 Statistics"),
             tr("Today (UTC) · Collected Telegram {0}, web {1}\nAdmitted {2} · Reports completed {3} · Recommendations sent {4}",
                today["collected_posts"], today["feed_items_collected"], today["admitted"],
                today["investigations_completed"], today["recommendation_delivery"].get("sent", 0)),
             tr("Retained items · Telegram {0} · X {1} · Web {2}", retained[1],retained[3],retained[5]),
             tr("Codex · {0}/{1} today\nEligible queues · Editorial {2} · Research {3}",
                today["shared_codex_calls"],ops.settings()["codex_calls"] or "∞",retained[6],retained[7]),
             tr("Blocked historical jobs · Editorial {0} · Research {1}",
                ops.blocked_queue_count("editorial"),ops.blocked_queue_count("research"))]
    if role_context.get() == "admin":
        lines.append(tr("Shared system totals. Individual items follow your review permissions."))
    return "\n\n".join(lines), keyboard([
        [("🏆 Source conversion", "stats_conversion"), ("Last 7 days", "stats_week")],
        [("Source comparison", "stats_sources"), ("Project discovery", "stats_projects:0")],
        [("Queues", "stats_queues"), ("X Free quota", "stats_xquota")],
        [("Detailed usage", "daily:today"), ("🩺 Health", "health")],
        [("Settings", "settings"), ("Menu", "home")]])


def source_conversion_page(control, days=7):
    db = control.db
    post_desk.initialize(db)
    publication_history.initialize(db)
    now = time.time()
    cutoff = now - days * 86400

    def source_label(input_id):
        row = db.execute(
            """SELECT coalesce('@' || ts.username, ts.title) FROM telegram_ai_posts tap
               JOIN telegram_sources ts USING(channel_id) WHERE tap.input_id=?""",
            (input_id,),
        ).fetchone()
        if row and row[0]:
            return "TG · " + clean_text(row[0], 26)
        row = db.execute(
            """SELECT fs.url FROM feed_inputs fi JOIN feed_occurrences fo ON fo.id=fi.occurrence_id
               JOIN feed_sources fs ON fs.id=fo.source_id WHERE fi.input_id=?""",
            (input_id,),
        ).fetchone()
        if row and row[0]:
            return "Web · " + clean_text(feed_label(row[0]), 26)
        row = db.execute(
            """SELECT '@' || xs.handle FROM x_ai_inputs xi JOIN x_ai_grants xg ON xg.id=xi.grant_id
               JOIN x_sources xs ON xs.id=xg.source_id WHERE xi.input_id=?""",
            (input_id,),
        ).fetchone()
        if row and row[0]:
            return "X · " + clean_text(row[0], 26)
        if db.execute("SELECT 1 FROM social_project_leads WHERE input_id=?", (input_id,)).fetchone():
            return tr("GitHub / Project discovery")
        if db.execute(
            "SELECT 1 FROM candidate_drafts cd JOIN editorial_jobs ej ON ej.id=cd.job_id WHERE ej.input_id=?",
            (input_id,),
        ).fetchone():
            return tr("Direct links & ideas")
        return tr("Other")

    stats = {}
    def bump(src, key):
        entry = stats.setdefault(src, {"pub": 0, "neg": 0})
        entry[key] += 1

    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='telegram_publication_receipts'").fetchone():
        for (iid,) in db.execute(
            "SELECT input_id FROM telegram_publication_receipts WHERE confirmed_at>=?", (cutoff,)
        ):
            bump(source_label(iid), "pub")
    for subj, action in db.execute(
        "SELECT subject, action FROM memory_feedback WHERE recorded_at>=? AND subject LIKE 'input:%'",
        (cutoff,),
    ):
        try:
            iid = int(subj.split(":", 1)[1])
        except ValueError:
            continue
        if action in ("reject", "not_interesting", "misleading", "already_known"):
            bump(source_label(iid), "neg")
    if not stats and days == 7:
        return source_conversion_page(control, days=30)

    ranked = sorted(
        stats.items(),
        key=lambda kv: (kv[1]["pub"], -kv[1]["neg"], kv[0]),
        reverse=True,
    )
    lines = [tr("🏆 Source conversion · Last {0} days", days)]
    if not ranked:
        lines.append(tr("No published or archived posts recorded in this window yet."))
    else:
        for src, counts in ranked[:10]:
            tot = counts["pub"] + counts["neg"]
            pct = int(round(100 * counts["pub"] / tot)) if tot else 0
            badge = "🏆" if counts["pub"] > 0 and pct >= 50 else ("⚠️" if counts["pub"] == 0 and counts["neg"] >= 3 else "•")
            lines.append(f"{badge} {src} — ✅ {counts['pub']} · 🗑 {counts['neg']} ({pct}%)")
    other_days = 30 if days == 7 else 7
    return "\n\n".join(lines), keyboard([
        [(tr("Last {0} days", other_days), f"stats_conversion:{other_days}"), ("Source comparison", "stats_sources")],
        [("📊 Statistics", "statistics"), ("Menu", "home")],
    ])


def weekly_statistics(control):
    ops = Operations(control.db)
    today = datetime.now(UTC).date()
    lines = [tr("Last 7 days"),tr("UTC date · Web / Telegram collected · Candidates · Reports · Sent · Codex")]
    for offset in range(7):
        day = today - timedelta(days=offset)
        s = ops.daily(day)
        lines.append(f"{day:%m-%d}  ·  {s['feed_items_collected']} / {s['collected_posts']}  ·  "
                     f"{s['admitted']}  ·  {s['investigations_completed']}  ·  "
                     f"{s['recommendation_delivery'].get('sent',0)}  ·  {s['shared_codex_calls']}")
    return "\n\n".join(lines), keyboard([[("Activity today","daily:today"),("📊 Statistics","statistics")],
                                           [("Menu","home")]])


def compare_sources(control, kind, page, reviewer):
    db = control.db
    tables = {
        "web": ("SELECT id,url AS label,enabled FROM feed_sources ORDER BY enabled DESC,id", "Web"),
        "tg": ("SELECT channel_id AS id,coalesce(username,title) AS label,enabled FROM telegram_sources WHERE removed=0 ORDER BY enabled DESC,channel_id", "Telegram"),
        "x": ("SELECT id,handle AS label,monitoring_requested AS enabled FROM x_sources WHERE removed=0 ORDER BY monitoring_requested DESC,id", "X")}
    query, platform = tables[kind]
    rows = db.execute(query+" LIMIT ? OFFSET ?", (PAGE_SIZE+1,page*PAGE_SIZE)).fetchall()
    lines = [tr("Source comparison") + " · " + tr(platform)]
    buttons = []
    for row in rows[:PAGE_SIZE]:
        stats = bot_sources.status(db,kind,row["id"],reviewer)
        if stats is None:
            continue
        label = row["label"]
        if kind == "web":
            label = feed_label(label)
        elif kind == "tg" and role_context.get() != "owner":
            channel = control.source(row["id"])
            label = telegram_label(label, channel.username if channel else None)
        label = clean_text(label, 40)
        lines.append(f"#{row['id']} · {label} · {tr('On') if row['enabled'] else tr('Off')}\n" +
            tr("Retained {0} · Screened {1} · Reports {2} · Sent {3}",
               stats["retained"],stats["screened"],stats["reports"],stats["sent"]))
        buttons.append([(label or str(row["id"]),f"source_stats:{kind}:{row['id']}:{page}")])
    if not rows:
        lines.append(tr("Nothing here yet."))
    buttons.append(pager(f"stats_sources:{kind}",page,len(rows)))
    return "\n\n".join(lines),keyboard([*buttons,
        [("Web","stats_sources:web:0"),("Telegram","stats_sources:tg:0"),("X","stats_sources:x:0")],
        [("📊 Statistics","statistics"),("Sources","social_sources")]])


def project_state(row):
    if row["input_id"]:
        return "Admitted"
    if row["skipped"]:
        return "Skipped by reviewer"
    if row["check_status"] == "eligible":
        return "Awaiting editorial capacity"
    if row["check_status"] and not row["ready"]:
        return row["check_status"]
    if row["requested_at"] is not None:
        return "Queued for documentation check"
    return "Awaiting documentation check" if row["priority"] else "Unprioritized lead"


def project_group(row):
    if row["input_id"]:
        return "admitted"
    if row["skipped"]:
        return "skipped"
    if row["can_request"] or row["check_status"] == "eligible":
        return "pending"
    return "checked"


def project_platforms(row):
    platforms = []
    if row["seen_x"]:
        platforms.append(tr("X"))
    if row["seen_telegram"]:
        platforms.append(tr("Telegram"))
    if row["seen_web"] or not platforms:
        platforms.append(tr("Web"))
    return " · ".join(platforms)


def project_backlog_page(control, page=0, group="pending", source=None, notice=""):
    backlog = ProjectBacklog(control.db)
    records = [row for row in backlog.rows() if repository_url(row["repository"]) == row["repository"]]
    if source:
        if role_context.get() != "owner" and not bot_sources.shared_project_source(control.db,*source):
            return tr("This source's project associations are restricted."), keyboard([
                [("Source stats",f"source_stats:{source[0]}:{source[1]}"),("🔎 Discovery backlog","project_backlog:pending:0")]])
        repositories = bot_sources.project_repositories(control.db,*source)
        records = [row for row in records if row["repository"] in repositories]
    counts = Counter(project_group(row) for row in records)
    queued = sum(r["can_request"] and r["check_status"] != "eligible" and not r["skipped"] and r["requested_at"] is not None for r in records)
    lines = [tr("🔎 Discovery backlog"), tr("Retained project links · {0} · Pending {1} · Queued {2}",
             len(records), counts["pending"], queued),
             tr("Documentation checks today · {0}/{1}",backlog.usage(),backlog.limit()),
             tr("Checked without admission {0} · Admitted {1} · Skipped {2}",
                counts["checked"],counts["admitted"],counts["skipped"]),
             next_review_slot(),
             tr("Checks run automatically every 30 minutes, oldest retained leads remain eligible for seven days.")]
    if backlog.usage() >= backlog.limit():
        lines.append(tr("Documentation limit reached · resets at 00:00 UTC."))
    if notice:
        lines.insert(1,notice)
    selected = records if source else [row for row in records if project_group(row) == group]
    selected.sort(key=lambda r:(project_group(r)!="pending",r["requested_at"] is None,-r["individual"],-r["priority"],r["first_seen"],r["repository"]))
    selected = selected[page*PAGE_SIZE:]
    rows = []
    for row in selected[:PAGE_SIZE]:
        name = row["repository"].removeprefix("https://github.com/")
        lines.append(f"{clean_text(name,76)} · {project_platforms(row)}\n{tr(project_state(row))}")
        rows.append([(clean_text(name,53),f"project_detail:{row['key']}")])
    if not selected:
        lines.append(tr("Nothing here yet."))
    if source:
        prefix = f"project_source:{source[0]}:{source[1]}"
        rows.extend([pager(prefix,page,len(selected)),
                     [("Queue source backlog",f"project_batch:{source[0]}:{source[1]}")],
                     [("Source stats",f"source_stats:{source[0]}:{source[1]}"),("🔎 Discovery backlog","project_backlog:pending:0")]])
    else:
        rows.extend([pager(f"project_backlog:{group}",page,len(selected)),
                     [(tr(label)+f" · {counts[key]}",f"project_backlog:{key}:0") for key,label in
                        (("pending","Pending"),("checked","Checked"),("admitted","Admitted"),("skipped","Skipped")) if key!=group],
                     [("Run remaining leads","project_batch"),("Documentation limit","limit:documents")]])
    rows.append([("📊 Statistics","statistics"),("Menu","home")])
    return "\n\n".join(lines), keyboard(rows)


def project_detail(control, key, notice=""):
    backlog = ProjectBacklog(control.db)
    rows = [r for r in backlog.rows() if r["key"] == key and repository_url(r["repository"]) == r["repository"]]
    if len(rows) != 1:
        raise ScoutError(tr("This project lead is no longer available."))
    row = rows[0]
    lines = [row["repository"].removeprefix("https://github.com/"),project_platforms(row),tr(project_state(row)),
             tr("First seen {0} · Last seen {1}",utc_display(row["first_seen"]),utc_display(row["last_seen"]))]
    if row["check_status"]:
        lines.append(tr("Documentation result · {0}",tr(row["check_status"])))
    if row["can_request"] and row["check_status"] != "eligible":
        if row["retry_at"] and not row["ready"]:
            retry = max(row["retry_at"], post_desk.utc_start(row["attempted_at"]) + 86400)
            lines.append(tr("Earliest documentation retry · {0}", utc_display(retry)))
        lines.append(next_review_slot())
    if notice:
        lines.append(notice)
    buttons = []
    if row["can_request"]:
        buttons.append([("Prioritize check",f"project_queue:{key}"),("Skip lead",f"project_skip:{key}")])
    candidate = row["editorial_id"]
    if candidate and (role_context.get()=="owner" or Team(control.db).eligible("candidate",candidate)):
        buttons.append([("Open candidate",f"candidate:{candidate}")])
    buttons.append([("🔎 Discovery backlog",f"project_backlog:{project_group(row)}:0"),("Menu","home")])
    markup=keyboard(buttons)
    markup.inline_keyboard.insert(0,[InlineKeyboardButton(text=tr("Open project"),url=row["repository"])])
    return "\n\n".join(lines),markup


def project_statistics(control, page):
    return project_backlog_page(control,page)


def x_quota_statistics(control):
    lines = [tr("X Free quota"),tr("Scout's recorded reservations and configured allowance")]
    for account in XQuota(control.db).status():
        if account["plan"] != "free":
            continue
        lines.append(tr("Free credits · {0} configured · {1} reserved\nAvailable for polling · {2}\nReset · {3}",
                        account["credits"],sum(account["charged"].values()),account["available"]["poll"],
                        utc_display(account["ends_at"])))
    return "\n\n".join(lines),keyboard([[("X accounts","x_sources:0"),("📊 Statistics","statistics")]])


def editorial_queue_page(control, page):
    db = control.db
    scope = "" if role_context.get() == "owner" else f"AND {TEAM_INPUT}"
    rows = db.execute(f"""SELECT e.id,e.state,e.error,i.name,{ELIGIBLE_INPUT} AS eligible
        FROM editorial_jobs e JOIN editorial_inputs i ON i.id=e.input_id
        WHERE e.state IN ('queued','running') {scope} ORDER BY eligible DESC,e.id
        LIMIT ? OFFSET ?""",(PAGE_SIZE+1,page*PAGE_SIZE)).fetchall()
    lines = [tr("Editorial queue")]
    buttons = []
    for row in rows[:PAGE_SIZE]:
        if row["eligible"]:
            label = idea_name(row["name"],48)
            lines.append(f"#{row['id']} · {label} · {tr(row['state'])}")
            if row["error"]:
                lines.append(clean_text(row["error"],60))
            buttons.append([(f"#{row['id']} · {label}",f"candidate:{row['id']}")])
        else:
            lines.append(f"#{row['id']} · "+tr("Blocked by source authorization"))
    if not rows:
        lines.append(tr("Nothing here yet."))
    return "\n\n".join(lines),keyboard([*buttons,pager("stats_editorial",page,len(rows)),
        [("Queues","stats_queues"),("📊 Statistics","statistics")]])


def permalink(value) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"https://t\.me/c/[1-9][0-9]*/[1-9][0-9]*", value) else ""


def render_page(action: str, control):
    if action == "posts" and role_context.get() != "owner":
        rows = control.db.execute("""SELECT s.username,p.message_id,p.posted_at
            FROM telegram_posts p JOIN telegram_sources s USING(channel_id)
            WHERE s.removed=0 AND s.username IS NOT NULL ORDER BY p.posted_at DESC LIMIT 5""").fetchall()
        body = tr("Recent posts\n\n") + ("\n\n".join(
            f"@{row[0]} · {row[2]}\nhttps://t.me/{row[0]}/{row[1]}"
            for row in rows if re.fullmatch(r"[A-Za-z0-9_]+",row[0])) or tr("No collected posts."))
    elif action == "posts":
        body = tr("Recent posts\n\n") + ("\n\n".join(
            "\n".join(filter(None, (
                f"{clean_text(p.title, 55)} · {clean_text(p.posted_at, 35)}",
                clean_text(p.text, 200) or tr("[No text]"), permalink(p.permalink),
            ))) for p in control.recent_posts(5)
        ) or tr("No collected posts."))
    elif action == "health":
        status = control.overview()
        if role_context.get() != "owner":
            status["errors"] = [tr("Recent errors · {0}", len(status["errors"]))]
        state = status["state"]
        if state in ("connected", "connecting", "reconnecting", "rate_limited") and (
            status["heartbeat"] is None or time.time() - status["heartbeat"] > HEARTBEAT_STALE_AFTER
        ):
            state = tr("Offline · heartbeat overdue")
        body = (
            tr("Collector {0}\nCollection {1}\nHeartbeat {2}\nChannel list refreshed {3}\nEnabled sources {4} · Stored posts {5}\nPending jobs {6} · Unconfirmed deliveries {7}\nLatest post {8}\n\nRecent errors\n",
                tr(state.replace('_', ' ')),
                tr('paused' if control.settings().paused else 'enabled'),
                utc_display(status['heartbeat']),
                utc_display(status['catalog_at']),
                status['sources'],
                status['posts'],
                status['pending'],
                status.get('uncertain', 0),
                clean_text(status['last_post']) or tr('Never'))
            + ("\n".join(clean_text(error, 150) for error in status["errors"]) or tr("None"))
        )
    elif action == "jobs":
        body = tr("Recent backfills\n") + ("\n".join(
            f"#{job.id} · {job.channel_id} · {tr(job.status)}" + (f" · {clean_text(job.error, 100)}" if job.error else "")
            for job in control.recent_jobs(10)
        ) or tr("No backfills."))
    else:
        return tr("Choose a Telegram channel to request recent posts or a date range."),keyboard([
            [("Telegram channels","sources:0"),("Jobs","jobs")],[("Telegram collection","collection"),("Menu","home")]])
    return body, keyboard([[("Telegram collection", "collection"), ("Menu", "home")]])


def backfill_help(channel_id="CHANNEL_ID"):
    return (
        tr("/backfill {0} LIMIT [SINCE|-] [UNTIL|-]\nChoose 1–{1} posts. ISO dates use UTC. SINCE is inclusive and UNTIL is exclusive.",
            channel_id,
            MAX_BACKFILL)
    )


def backfill_page(control, platform, source):
    if platform == "tg":
        if control.source(source) is None:
            raise ScoutError("This source is no longer configured.")
        back = f"source:{source}"
    else:
        FeedStore(control.db).source(source)
        back = f"feed:{source}"
    return tr("Backfill · Choose how many recent items to collect. Existing source permissions apply."), keyboard([
        [(str(n),f"history:{platform}:{source}:{n}") for n in (5,10,25)],
        [("Custom range",f"input:history:{platform}:{source}")],
        [("Cancel",back),("Sources","social_sources")]])


def submit_backfill(control, platform, source, value, request_key):
    _,limit,since,until = parse_backfill(f"/backfill {source} {value}")
    if platform == "tg":
        job,created = control.queue_backfill(source,limit,since,until,request_key)
        return tr("Backfill #{0} {1}.",job,tr("queued" if created else "already requested")),keyboard([
            [("Jobs","jobs"),("Source settings",f"source:{source}")],[("Sources","social_sources")]])
    feeds = FeedStore(control.db)
    row = feeds.source(source)
    if not row["enabled"] or not row["basis"] or row["expires_at"] is not None and row["expires_at"] <= time.time():
        raise ScoutError("Select and enable the source before requesting a backfill.")
    feeds.backfill(source,limit,datetime.fromisoformat(since).timestamp() if since else None,
                   datetime.fromisoformat(until).timestamp() if until else None)
    return feeds_view(control,"feed",source)


def x_budget_page(control, source, decision=None):
    sources = XSources(control.db)
    sources.inspect(source)
    accounts = [row["label"] for row in control.db.execute(
        "SELECT label FROM x_provider_accounts WHERE plan='free' AND approved=1 ORDER BY label"
    )]
    if decision:
        if decision == "off":
            XQuota(control.db).allocate(source, None)
        elif decision == "free":
            if not accounts:
                raise ScoutError("Choose a configured X credential label.")
            XQuota(control.db).allocate(source, accounts[0])
        elif decision.startswith("acct:"):
            label = decision.removeprefix("acct:")
            if label not in accounts:
                raise ScoutError("Choose a configured X credential label.")
            XQuota(control.db).allocate(source, label)
        return x_source_detail(sources, source)
    if len(accounts) == 1:
        rows = [[("Assign approved Free account", f"x_budget:{source}:free")]]
    else:
        rows = [[(f"Assign {label}", f"x_budget:{source}:acct:{label}")] for label in accounts]
    return tr("Free credential\n\nChoose the existing Free allocation or stop using an allocated account."), keyboard([
        *rows, [("Unassign", f"x_budget:{source}:off")], [("Cancel", f"x_source:{source}")]])


def status_label(value):
    return tr(value).replace("_", " ")


def report_text(value, limit):
    """Translate the fixed parts of stored assessments, preserving the underlying claims."""
    text = value or ""
    if language.get() == "fa":
        for phrase in ("Documented capability relevant to evaluation: ", "Evidence still needed. ",
                       "What evidence can resolve this claim? ", "What current source can resolve this claim? "):
            if text.startswith(phrase):
                text = tr(phrase) + text[len(phrase):]
                break
        text = text.replace(" Editorial usefulness: ", tr(" Editorial usefulness: "))
        text = text.replace(" AI assessment: ", tr(" AI assessment: "))
        text = " ".join(tr(sentence) for sentence in re.split(r"(?<=\.) +", text))
    return clean_text(text, limit)


def idea_name(value, limit):
    name = clean_text(value, limit)
    return re.sub(r"^\[(X|Telegram|Both)\]", lambda match: f"[{tr(match[1])}]", name)


def investigation_page(control, action="home", *, original=False):
    if role_context.get() != "owner" and action.startswith(("report:", "progress:", "claim:")):
        if not Team(control.db).eligible("report", positive(action.split(":")[1])):
            raise ScoutError(tr("This item is restricted."))
    store = InvestigationStore(control.db)
    if action == "home":
        status = store.status()
        hold = (tr("Awaiting verified Codex allowance") if status.get("recovery_pending") else
                tr("Until {0}", utc_display(status['hold'])) if status["hold"] else tr("none"))
        lines = [tr("Investigations"), tr("Enabled: {0}", tr('yes' if status['enabled'] else 'no')),
                 tr("Queued {0} · Running {1} · Failed {2} · Done {3}",
                     status['queued'],
                     status['running'],
                     status['failed'],
                     status['done']),
                 tr("Requests {0} · Attempts {1} · Duration {2} ms",
                     status['requests'],
                     status['calls'],
                     status['duration_ms']),
                 tr("Daily caps {0} attempts · {1} requests",
                     status['call_budget'] or tr('off'),
                     status.get('request_budget', 0) or tr('off')),
                 tr("Depth {0} · Max {1} · Hold {2}",
                     status['depth'],
                     status.get('max_depth', '—'),
                     hold),
                 tr("Choose a report or follow a pending check.")]
        return "\n".join(lines), keyboard([
            [("Pending", "investigation:list:pending"), ("Reports", "investigation:list:done"), ("Failed", "investigation:list:failed")],
            [(tr("Enable") if not status["enabled"] else tr("Disable"), f"investigation:toggle:{int(not status['enabled'])}")],
            [("Menu", "home")],
        ])
    if action.startswith("list:"):
        _, state, *offset = action.split(":")
        page = int(offset[0]) if offset else 0
        rows = store.list_jobs(state, (page + 1) * PAGE_SIZE + 1 if role_context.get() == "owner" else 10000)
        if role_context.get() != "owner":
            team = Team(control.db)
            rows = [row for row in rows if team.eligible("report", row["id"])]
        rows = rows[page*PAGE_SIZE:]
        lines = [tr("{0} investigations", tr(state.title()))]
        buttons = []
        for job in rows[:PAGE_SIZE]:
            title = job["name"]
            if state == "done" and language.get() == "fa" and (copy := post_desk.get_copy(control.db, job["id"])):
                title = copy["title"]
            lines.append(f"#{job['id']} · {idea_name(title, 60)} · {tr(job['state'])}" + (f" · {clean_text(job['error'], 80)}" if job.get('error') else ""))
            if job["state"] == "done":
                buttons.append([(tr("Report #{0}", job['id']), f"investigation:report:{job['id']}")])
            elif job["state"] == "failed":
                buttons.append([(tr("Retry #{0}", job['id']), f"investigation:retry:{job['id']}")])
            else:
                buttons.append([(tr("Progress #{0}", job['id']), f"investigation:progress:{job['id']}")])
        if not rows:
            lines.append(tr("Nothing here yet."))
        buttons.append(pager(f"investigation:list:{state}", page, len(rows)))
        if state == "done":
            buttons.append([("Search reports", "input:search")])
        buttons.append([("Reports", "reports_home"), ("Menu", "home")])
        return "\n".join(lines), keyboard(buttons)
    if action.startswith("report:"):
        job_id = positive(action.split(":", 1)[1])
        report = store.report(job_id)
        if report is None:
            raise ScoutError(tr("Investigation report is unavailable."))
        if not original and language.get() == "fa" and post_desk.get_copy(control.db, job_id):
            return brief_page(control, job_id)
        lines = [tr("Investigation #{0}", job_id), tr("Summary: {0}", clean_text(report.get('summary'), 350)),
                 tr("Practical value: {0}", report_text(report.get("practical_value"), 250)),
                 tr("Limitations: {0}",
                     ' / '.join(report_text(x, 90) for x in report.get('limitations', [])[:4]) or tr('None')),
                 tr("Questions: {0}",
                     ' / '.join(report_text(x, 90) for x in report.get('questions', [])[:4]) or tr('None')),
                 tr("Candidate's source: {0}",
                     clean_text(report.get('original_source'), 300) or tr('Unconfirmed')),
                 tr("Verified: {0} · Document review", clean_text(report.get('verified_at'), 40)),
                 tr("Next: {0}", status_label(clean_text(report.get('next_action'), 150)))]
        if any(claim.get("check") == "reproducibility" and claim.get("status") in {"partially_supported", "unverified"}
               for claim in report.get("claims", [])):
            lines.append(tr("Hands-on validation needed for unresolved reproducibility claims."))
        job = store.job(job_id)
        selection = report.get("editorial", {}).get("reasons", [])
        if selection:
            lines.insert(2, tr("Why selected · ") + clean_text(selection[0], 210))
        recent = report.get("decisions", [])
        if recent:
            lines.append(tr("Latest operator decision: {0}", status_label(clean_text(recent[0]['action'], 50))))
        buttons = []

        for index, claim in enumerate(report.get("claims", [])[:12], 1):
            lines.append(tr("Claim {0} · {1} · {2}",
                index,
                status_label(clean_text(claim.get('status'), 30)),
                clean_text(claim.get('text'), 100)))
        for start in range(1, len(report.get("claims", [])) + 1, 3):
            buttons.append([(tr("Claim {0}", index), f"investigation:claim:{job_id}:{index}")
                               for index in range(start, min(start + 3, len(report["claims"]) + 1))])
        if job and job.get("state") == "done":
            buttons.append([("Investigate deeper", f"investigation:deeper:{job_id}"), ("Research details", f"investigation:progress:{job_id}")])
            buttons.append([("Add evidence URL",f"evidence_add:{job_id}")])
            if job.get("editorial_id"):
                buttons.append([("Editorial assessment", f"candidate:{job['editorial_id']}")])
        buttons.extend(feedback_buttons("investigation", job_id))
        buttons.insert(0, [("🇮🇷 فارسی", f"translate:{job_id}"), ("✍️ Ready posts", "desk")])
        buttons.append([("Reports", "investigation:list:done"), ("Menu", "home")])
        return "\n".join(lines), keyboard(buttons)
    if action.startswith("progress:"):
        job_id = positive(action.split(":", 1)[1])
        job = store.job(job_id)
        if not job:
            raise ScoutError(tr("Investigation is unavailable."))
        lines = [tr("Investigation #{0} · {1}", job_id, tr(job['state']))]
        progress = store.progress.status(job_id)
        if progress:
            budget = progress["limits"]
            tokens = progress["input_tokens"] + progress["output_tokens"]
            native_calls = progress.get("native_calls", 0)
            lines.extend([tr("Stage · {0}", tr(clean_text(progress['phase'].replace('_', ' '), 50))),
                          tr("Rounds {0}/{1} · AI calls {2}/{3}",
                              progress['ai_calls'] - native_calls,
                              budget['rounds'],
                              progress['ai_calls'],
                              budget['ai_calls']),
                          tr("Search calls {0}/{1} · Pages {2}/{3}",
                              progress['searches'] + native_calls,
                              budget['searches'],
                              progress['pages'],
                              budget['pages']),
                          tr("Completed native search events {0}", progress.get('native_events', 0)),
                          tr("Reported tokens {0}/{1} · Evidence {2}",
                              tokens,
                              budget['tokens'],
                              progress['evidence']),
                          tr("Recorded work {0:.1f}s · Deadline {1}s",
                              progress['duration_ms'] / 1000,
                              budget['seconds'])])
            if progress["stop"]:
                lines.append(report_text(progress["stop"], 450))
            for lead in progress["sources"][:6]:
                lines.append(f"{clean_text(lead['origin'], 24)} · {clean_text(lead['url'], 155)}")
        report = store.report(job_id)
        if report:
            lines.extend(tr("Unresolved · {0}", report_text(question, 140)) for question in report.get("questions", [])[:6])
            tavily = report.get("research_usage", {}).get("tavily")
            if tavily is not None:
                lines.append(tr("Tavily requests {0} · Reported credits {1} · Reserved {2}",
                    tavily['requests'],
                    tavily['reported_credits'],
                    tavily['reserved_credits']))
        button = ("Report", f"investigation:report:{job_id}") if report else ("Refresh", f"investigation:progress:{job_id}")
        extra = [[("Add evidence URL",f"evidence_add:{job_id}")]] if report else []
        return "\n".join(lines), keyboard([[button], *extra,[("Reports", "reports_home"), ("Menu", "home")]])
    if action.startswith("claim:"):
        _, raw_id, raw_index = action.split(":")
        job_id, index = positive(raw_id), positive(raw_index)
        report = store.report(job_id)
        if report is None or index > len(report["claims"]):
            raise ScoutError(tr("Investigation claim is unavailable."))
        claim = report["claims"][index - 1]
        lines = [tr("Claim {0} · {1}", index, status_label(clean_text(claim['status'], 32))), clean_text(claim["text"], 210),
                 report_text(claim["reason"], 220)]
        if language.get() == "fa" and (copy := post_desk.get_copy(control.db, job_id)):
            translated = copy["claims"][index - 1]
            lines[1:1] = [translated["text"], translated["reason"], "\nمتن اصلی"]
        if claim.get("independent_corroboration"):
            lines.append(tr("Publisher documentation and a distinct independent source agree."))
        for evidence in claim["evidence"][:6]:
            try:
                url = public_url(evidence.get("url"))
            except ScoutError:
                continue
            if len(url) <= 240:
                identity = tr("Evidence {0} · ", evidence['evidence_id']) if evidence.get("evidence_id") else ""
                lines.append(f"{identity}{tr(clean_text(evidence['kind'], 20))} · {clean_text(evidence.get('checked_at'), 30)}\n"
                             f"{url}\n{clean_text(evidence.get('excerpt'), 90)}")
        return "\n".join(lines), keyboard([[("Report", f"investigation:report:{job_id}"), ("🇮🇷 فارسی", f"translate:{job_id}")],
                                             [("Menu", "home")]])
    raise ValueError


CANDIDATE_HELP = ("Author your own description and permitted URLs outside Telegram. Stage the candidate locally with "
                  "scout ai stage-candidate FILE --independent, then send /submit_candidate DRAFT_ID. "
                  "Use /candidate EDITORIAL_ID to review the result.")


def candidate_source_url(text: str) -> str | None:
    try:
        data = json.loads(text) if text and text.lstrip().startswith("{") else None
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict):
        candidates = []
        if isinstance(data.get("discovery_url"), str):
            candidates.append(data["discovery_url"])
        for src in data.get("sources", []) if isinstance(data.get("sources"), list) else []:
            if isinstance(src, dict) and isinstance(src.get("url"), str):
                candidates.append(src["url"])
        for url in candidates:
            try:
                return post_desk.reader_link(reviewable_url(url))
            except ScoutError:
                continue
    for match in re.finditer(r"https://[^\s<>\"')]+", text or ""):
        try:
            return post_desk.reader_link(reviewable_url(match.group().rstrip(".,);!?")))
        except ScoutError:
            continue
    return None


def candidate_page(control, job_id):
    if role_context.get() != "owner" and not Team(control.db).eligible("candidate", job_id):
        raise ScoutError(tr("This item is restricted."))
    item = EditorialStore(control.db).candidate_review(job_id)
    evaluation = item["evaluation"]
    research = InvestigationStore(control.db)
    lines = [tr("Candidate #{0} · {1}", job_id, idea_name(item['name'], 100)), tr("{0} · Rules v{1}", tr(item['state'].title()), item['rule_version'])]
    if evaluation:
        lines.extend([clean_text(evaluation.get("summary"), 350),
                      tr("Editorial scores · Relevance {0} · Usefulness {1}",
                          evaluation['relevance_score'],
                          evaluation['usefulness_score']),
                      *("• " + clean_text(reason, 160) for reason in evaluation.get("reasons", [])[:3])])
        if evaluation["next_action"] == "discard":
            lines.append(tr("Editorial triage · Pass on this candidate."))
    elif item["error"]:
        lines.append(clean_text(item["error"], 100))
    if item["state"] in ("queued", "running"):
        lines.append(tr("⏳ Queued for automatic review"))
        lines.append(next_review_slot())
        if operator():
            lines.append(tr("Scout will notify you automatically when ready — or tap ⚡ Draft for Telegram now (~15s) to build a post immediately."))
    if item["decision"]:
        lines.append(tr("Latest decision · {0}", status_label(item['decision'])))
    investigation = research.editorial_job(job_id)
    buttons = []
    if investigation:
        state = investigation["state"]
        lines.append(tr("Evidence review · {0}", tr(state)))
        if state in ("queued", "running"):
            lines.append(next_review_slot())
        view = "report" if state == "done" else "progress"
        buttons.append([("Investigation", f"investigation:{view}:{investigation['id']}")])
    elif evaluation and evaluation["next_action"] != "discard":
        settings = research.settings()
        seen = control.db.execute("SELECT 1 FROM investigation_editorial_seen WHERE editorial_id = ?", (job_id,)).fetchone()
        if (settings["enabled"] and settings["auto"] and not seen
                and automatic_candidate(item["name"], item["text"], evaluation, settings)):
            lines.append(tr("Evidence review · Awaiting automatic admission."))
        else:
            lines.append(tr("Evidence review · Choose Check evidence to request an investigation."))

    if evaluation and not investigation:
        label = "Investigate anyway" if evaluation["next_action"] == "discard" else "Check evidence"
        buttons.append([(label, f"check:{job_id}")])
    if language.get() == "fa" and (translated := post_desk.idea_copy(control.db, job_id)):
        lines[:2] = [tr("Candidate #{0} · {1}", job_id, translated["title"]), translated["summary"]]
        if evaluation:
            lines[2:4 + len(evaluation.get("reasons", [])[:3])] = [translated["benefit"], translated["caveats"],
                tr("Editorial scores · Relevance {0} · Usefulness {1}", evaluation["relevance_score"], evaluation["usefulness_score"])]
    if investigation and investigation["state"] == "done":
        if language.get() == "fa" and (copy := post_desk.get_copy(control.db, investigation["id"])):
            lines = [tr("Candidate #{0} · {1}", job_id, copy["title"]), "", copy["summary"], "",
                     copy["benefit"], "", copy["caveats"], "",
                     tr("Editorial scores · Relevance {0} · Usefulness {1}",
                        evaluation["relevance_score"], evaluation["usefulness_score"])]
            if item["decision"]:
                lines.append(tr("Latest decision · {0}", status_label(item["decision"])))
        report_id = investigation["id"]
        card = post_desk.get_copy(control.db, report_id)
        destination = f"backpost:{report_id}" if card and card["fa"] else "desk"
        buttons.insert(0, [("🇮🇷 فارسی", f"translate:{report_id}"), ("✍️ Ready posts", destination)])
    if operator():
        has_ready_copy = bool(investigation and investigation["state"] == "done" and post_desk.get_copy(control.db, investigation["id"]))
        if not has_ready_copy:
            buttons.insert(0, [("⚡ Draft for Telegram now (~15s)", f"quick_draft_tg:{job_id}")])
        if item["state"] in ("queued", "running") or (investigation and investigation["state"] in ("queued", "running")):
            buttons.insert(1 if not has_ready_copy else 0, [("🔄 Refresh status", f"candidate:{job_id}")])
        if evaluation:
            buttons.append([(FEEDBACK_LABELS["approve"], f"candidate:decision:{job_id}:approve"),
                            ("👎 Skip & Hide", f"candidate:skip:{job_id}")])
            buttons.append([("More feedback", f"feedback:candidate:{job_id}")])
        else:
            buttons.append([("👎 Skip & Hide", f"candidate:skip:{job_id}")])
    elif evaluation:
        buttons.extend(feedback_buttons("candidate", job_id))
    markup = keyboard([*buttons, [("🔥 Picks", "shortlist"), ("Menu", "home")]])
    if src := candidate_source_url(item.get("text", "")):
        markup.inline_keyboard.insert(0, [InlineKeyboardButton(text=tr("↗ Open source"), url=src)])
    return "\n".join(lines), markup


def trending_page(control, platform=None):
    db = control.db
    if platform is None:
        return tr("🔥 Viral discovery\n\nFind popular AI tools and workflows beyond your followed accounts. Popularity helps discover ideas; verification still uses primary sources."), keyboard([
            [("X", "trending:x"), ("YouTube", "trending:youtube")],
            [("Reddit", "trending:reddit"), ("TikTok", "trending:tiktok")],
            [("📡 Live activity", "stats_activity:0"), ("Menu", "home")]])
    if platform == "x":
        discovery = XDiscovery(db)
        dispatch = db.execute("""SELECT started_at,outcome,results,queued FROM x_discovery_dispatches
            WHERE kind='search' ORDER BY started_at DESC LIMIT 1""").fetchone()
        lines = [tr("🔥 X · Popular AI leads")]
        if dispatch:
            lines.append(tr("Last search · {0} · {1}\nReturned {2} · Saved {3}",
                utc_display(dispatch["started_at"]),tr(dispatch["outcome"]),dispatch["results"] if dispatch["results"] is not None else "—",
                dispatch["queued"] if dispatch["queued"] is not None else "—"))
        lines.append(tr("High engagement · at least {0} likes, {1} reposts or {2} replies. Ranked within the daily search results.",
                        POPULAR_LIKES,POPULAR_REPOSTS,POPULAR_REPLIES))
        buttons = []
        for i,row in enumerate(discovery.search_leads(),1):
            metrics = (row["likes"],row["reposts"],row["replies"])
            label = "🔥" if popular(metrics) else "🔎"
            lines.append(f"{label} {i}. https://x.com/i/web/status/{row['post_id']}")
            if row["observed_at"] is not None:
                lines.append(tr("Likes {0} · Reposts {1} · Replies {2}",*(n if n is not None else "—" for n in metrics)))
            else:
                lines.append(tr("Engagement will appear after the next search."))
            if row["project_url"]:
                lines.append(clean_text(row["project_url"],140))
            buttons.append([(tr("Investigate {0}",i),f"x_lead:{row['post_id']}")])
        if not buttons:
            lines.append(tr("No current X search leads."))
        return "\n".join(lines),keyboard([*buttons,[("X leads","x_leads"),("Refresh","trending:x")],
                                             [("🔥 Viral discovery","trending"),("Menu","home")]])
    if platform in MONID_PLATFORMS and (platform=="tiktok" or MonidDiscovery(db).last_run(platform)):
        return monid_page(control,platform)
    if platform == "youtube":
        discovery = YouTubeDiscovery(db)
        last = discovery.last_run()
        status = discovery.status()
        lines = [tr("🔥 YouTube · Most viewed recent AI videos"),
                 tr("Results use YouTube's own view-count search order for videos from the last 48 hours.")]
        if status:
            lines.append(tr("Connection status · {0}",tr(status["state"])))
        if last:
            lines.append(tr("Last attempted search · {0} · {1}\nReturned {2}",utc_display(last["started"]),tr(last["state"]),last["results"]))
        if not status or status["state"] in ("not_configured","credential_missing"):
            lines.append(tr("Connect a Free YouTube Data API project to start automatic discovery."))
        rows = discovery.recent()
        buttons = keyboard([[("Refresh","trending:youtube"),("🔥 Viral discovery","trending")],[("Menu","home")]])
        links = []
        for i,row in enumerate(rows,1):
            lines.extend([f"{i}. {clean_text(row['title'],130)} · {clean_text(row['channel'],60)}",
                         tr("Views {0} · Likes {1} · Comments {2}",*(row[k] if row[k] is not None else "—" for k in ("views","likes","comments")))])
            links.append([InlineKeyboardButton(text=tr("Open video {0}",i), url=f"https://www.youtube.com/watch?v={row['video_id']}")])
        if not rows:
            links.append([InlineKeyboardButton(text=tr("Open YouTube search"),url="https://www.youtube.com/results?search_query=practical+AI+tools+workflow")])
        buttons.inline_keyboard = links + buttons.inline_keyboard
        return "\n".join(lines),buttons
    if platform == "reddit":
        body = tr("🔥 Reddit · Popular AI discussions\n\nAutomatic discovery awaits approved Reddit API access covering Miss AI. You can open today's native top lists now.")
        buttons = keyboard([[("🔥 Viral discovery","trending"),("Menu","home")]])
        buttons.inline_keyboard = [[InlineKeyboardButton(text=f"r/{name}",url=f"https://www.reddit.com/r/{name}/top/?t=day")]
            for name in ("LocalLLaMA","StableDiffusion","comfyui","ArtificialInteligence")] + buttons.inline_keyboard
        return body,buttons
    raise ValueError


def monid_page(control,platform,page=0):
    discovery=MonidDiscovery(control.db)
    last=discovery.last_run(platform)
    label={"youtube":"YouTube","reddit":"Reddit","tiktok":"TikTok"}[platform]
    lines=[tr("🔥 {0} · Monid discovery",tr(label))]
    if last:
        lines.append(tr("Last search · {0} · {1}\nReturned {2} · Saved {3}",
            utc_display(last["started"]),tr(last["state"]),last["returned"],last["saved"]))
        lines.append(tr("Free search verified · $0") if last["cost_zero"] else tr("Search cost awaiting confirmation"))
    else:
        lines.append(tr("Awaiting the first Monid search."))
    total=discovery.retained(platform)
    used=next((row["searches"] for row in discovery.daily(utc_start(time.time())) if row["platform"]==platform),0)
    lines.append(tr("Daily searches {0}/{1} · Distinct retained results {2}",used,discovery.limit(),total))
    lines.append(tr("Recent results first · past seven days. Older videos are marked."))
    rows=discovery.recent(platform,page=page)
    buttons=[]
    for index,row in enumerate(rows,page*MONID_PAGE_SIZE+1):
        age=tr("Recent") if row["published"] is not None and row["published"]>=time.time()-MONID_RECENT else tr("Older or date unknown")
        lines.append(f"{index}. {clean_text(row['title'],120)}\n{age} · {utc_display(row['published'])}")
        metrics=tuple(row[k] if row[k] is not None else "—" for k in ("views","likes","comments","shares"))
        lines.append(tr("Views {0} · Likes {1} · Comments {2} · Shares {3}",*metrics))
        links=[InlineKeyboardButton(text=tr("Open {0}",index),url=row["url"])]
        links.extend(keyboard([[(tr("Investigate {0}",index),f"monid_lead:{row['id']}")]]).inline_keyboard[0])
        buttons.append(links)
    if not rows:
        lines.append(tr("Nothing here yet."))
    navigation=[]
    if page:
        navigation.append(("‹ Previous",f"trending:{platform}:{page-1}"))
    if (page+1)*MONID_PAGE_SIZE<total:
        navigation.append(("Next ›",f"trending:{platform}:{page+1}"))
    menu=keyboard([navigation,[("Refresh",f"trending:{platform}:{page}"),("🔥 Viral discovery","trending")],
                  [("⏱ Daily limits","daily_limits"),("Menu","home")]])
    menu.inline_keyboard=buttons+menu.inline_keyboard
    return "\n".join(lines),menu


def monid_lead_page(control,number):
    db=control.db
    row=MonidDiscovery(db).get(number)
    lines=[clean_text(row["title"],250),row["url"],
        tr("Published · {0}",utc_display(row["published"])),
        tr("Views {0} · Likes {1} · Comments {2} · Shares {3}",
            *(row[k] if row[k] is not None else "—" for k in ("views","likes","comments","shares")))]
    buttons=[]
    if row["project_url"]:
        lines.append(row["project_url"])
        job=db.execute("""SELECT e.id FROM social_project_leads l JOIN editorial_jobs e ON e.input_id=l.input_id
            WHERE l.repository=? ORDER BY e.id DESC LIMIT 1""",(row["project_url"],)).fetchone() if db.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='social_project_leads'").fetchone() else None
        if job and (role_context.get()=="owner" or Team(db).eligible("candidate",job[0])):
            buttons.append([("Open candidate",f"candidate:{job[0]}")])
        else:
            lines.append(tr("Project link queued for the next documentation check."))
        buttons.append([("🔎 Discovery backlog","project_backlog:pending:0")])
    else:
        lines.append(tr("Attach the official website or GitHub URL, or send straight to Picks."))
    if operator():
        buttons.append([("＋ Send to Picks", f"monid_promote:{number}"), ("Attach tool link", f"input:monid_project:{number}")])
    else:
        buttons.append([("Attach tool link", f"input:monid_project:{number}")])
    buttons.append([("Refresh",f"monid_lead:{number}"),("🔥 Viral discovery",f"trending:{row['platform']}")])
    return "\n\n".join(lines),keyboard([*buttons,[("Menu","home")]])


def x_leads_page(control):
    rows = XDiscovery(control.db).recent()
    body, buttons = [tr("Recent X leads")], []
    if not rows:
        body.append(tr("Paste an X post URL and, optionally, its project URL."))
    for index, row in enumerate(rows, 1):
        origin = tr("Picked") if row["picked"] else tr("Search")
        body.append(f"{index}. {origin} · https://x.com/i/web/status/{row['post_id']}")
        if row["project_url"]:
            body.append(row["project_url"][:160])
        buttons.append([(tr("Investigate {0}", index), f"x_lead:{row['post_id']}")])
    return "\n".join(body), keyboard([*buttons, [("🔥 Viral discovery", "trending"), ("Menu", "home")]])


def x_lead_page(control, identifier, choice=None):
    review = LeadReview(control.db)
    row, project = review.start(identifier) if choice is None else review.choose(identifier, choice)
    back = [("X leads", "x_leads"), ("Menu", "home")]
    if project and project["investigation_id"]:
        state = project["investigation_state"]
        body, buttons = investigation_page(control, f"{'report' if state == 'done' else 'progress'}:{project['investigation_id']}")
        buttons.inline_keyboard.extend(keyboard([back]).inline_keyboard)
        return body, buttons
    status = X_LEAD_STATUS.get("matched" if row["state"] == "project_matched" else row["review_status"],
                               tr("Use Investigate to look up this project."))
    lines = [tr("X lead · https://x.com/i/web/status/{0}", identifier), tr(status)]
    buttons = []
    if project and project["editorial_id"]:
        lines.append(tr("Candidate #{0} · {1}", project['editorial_id'], tr(project['editorial_state'])))
        if project["evidence_url"]:
            lines.append(project["evidence_url"][:300])
        buttons.append([("Open candidate", f"candidate:{project['editorial_id']}")])
    elif row["project_url"]:
        lines.append(row["project_url"][:300])
    if row["review_status"] == "choose":
        for index, url in enumerate(json.loads(row["choices"]), 1):
            lines.append(f"{index}. {url[:300]}")
            buttons.append([(tr("Select {0}", index), f"x_lead:{identifier}:{index}")])
    return "\n".join(lines), keyboard([*buttons, [("Refresh", f"x_lead:{identifier}")], back])


def typography(body, buttons):
    """Use native Telegram text entities with UTF-16 offsets, never parse user markup."""
    if not buttons or not body or "\n" not in body:
        return {}
    actions = [b.callback_data or "" for row in buttons.inline_keyboard for b in row]
    telegram_post = isinstance(body, channel_posts.FormattedPost) or (
        any(a.startswith("inspect:") and ":Telegram:" in a for a in actions)
        and any(a.startswith(("previewtg:", "sendtg:", "publication:", "image_page:")) or a == "ready:Telegram" for a in actions)
    )
    if telegram_post or any(action.startswith("sendtg:") for action in actions):
        return {"entities": channel_posts.formatting(body)}
    if any(action.startswith("x_publish:") for action in actions):
        return {}
    def units(value):
        return len(value.encode("utf-16-le")) // 2

    heading = body.partition("\n")[0]
    if not heading:
        return {}
    entities = [MessageEntity(type="bold", offset=0, length=units(heading))]
    if (body.count("\n\n") >= 3 and any((a.startswith("inspect:") and ":X:" in a) or a.startswith("post_more:X:") for a in actions)
            and buttons.inline_keyboard and (buttons.inline_keyboard[0][0].copy_text or buttons.inline_keyboard[0][0].url)):
        first, title, text = body.split("\n\n", 2)
        draft, footer = text.rsplit("\n\n", 1)
        start = units(first + "\n\n" + title + "\n\n")
        quote_type = "pre" if buttons.inline_keyboard[0][0].url else "blockquote"
        entities.extend([
            MessageEntity(type=quote_type, offset=start, length=units(draft)),
            MessageEntity(type="italic", offset=start + units(draft + "\n\n"), length=units(footer)),
        ])
    return {"entities": entities}


def post_action(control, user_id, data):
    action, identifier, *extra = data.split(":")
    job = positive(identifier)
    if action == "card" and len(extra) == 1 and extra[0] in {"fa", "en"}:
        return post_page(control, user_id, job, extra[0])
    if extra:
        raise ValueError
    if action == "backpost":
        eligible, _ = available_posts(control, user_id)
        for row, _ in eligible:
            if row["id"] == job:
                targets = post_desk.route_targets(row)
                if len(targets) == 1:
                    return post_page(control, user_id, job, platform=targets[0])
                name = idea_name(row["name"], 65)
                if language.get() == "fa" and row["result"]:
                    name = json.loads(row["result"])["title"]
                return name, keyboard([
                    [(target, f"posts:{target}:{job}:{language.get()}") for target in targets],
                    [("✍️ Ready posts", "desk")]])
        raise ScoutError("Open a fresh preview.")
    if action == "original":
        return investigation_page(control, f"report:{job}", original=True)
    if action == "translate":
        post_desk.initialize(control.db)
        if not post_desk.request_copy(control.db, job):
            raise ScoutError(tr("This source has no active permission for translation."))
    return brief_page(control, job)


def brief_page(control, job):
    """Display a Persian companion to a report with the original evidence one tap away."""
    copy = post_desk.get_copy(control.db, job)
    original = ("Original report", f"original:{job}")
    if not copy:
        return tr("⏳ Persian requested\n\nScout will prepare it in the next available writing batch. You can still open the original."), keyboard([
            [("Refresh", f"brief:{job}"), original], [("Menu", "home")],
        ])
    report = InvestigationStore(control.db).report(job)
    lines = [f"📚  {copy['title']}\nگزارش {job}  ·  {status_label(report['next_action'])}",
             copy["summary"], "🎯  کاربرد\n" + copy["benefit"], "⚠️  محدودیت‌ها\n" + copy["caveats"]]
    claims = []
    for index, (claim, translated) in enumerate(zip(report["claims"], copy["claims"], strict=True), 1):
        lines.append(f"{index}  ·  {status_label(claim['status'])}\n{clean_text(translated['text'], 120)}")
        claims.append((f"مدرک {index}", f"investigation:claim:{job}:{index}"))
    rows = [claims[i:i + 3] for i in range(0, len(claims), 3)]
    rows.extend([[original, ("Research details", f"investigation:progress:{job}")],
                 [("Investigate deeper", f"investigation:deeper:{job}")]])
    rows.append([("Add evidence URL",f"evidence_add:{job}")])
    if report.get("decisions"):
        lines.insert(1, "آخرین نظر شما · " + tr(report["decisions"][0]["action"]))
    rows.extend(feedback_buttons("investigation", job))
    if copy["fa"]:
        rows.append([("✍️ Back to post", f"backpost:{job}"), ("Menu", "home")])
    else:
        rows.append([("✍️ Ready posts", "desk"), ("Menu", "home")])
    return "\n\n".join(lines), keyboard(rows)


def available_posts(control, user_id):
    post_desk.initialize(control.db)
    eligible = post_desk.ready_reports(control.db, user_id)
    flags = inbox.folders(control.db, user_id) if role_context.get() in {"owner", "admin"} else {}
    return eligible, flags


def review_budget(control, now):
    db = control.db
    ops = Operations(db)
    cap = ops.settings()["codex_calls"]
    start = post_desk.utc_start(now)
    used = db.execute("SELECT count(*) FROM codex_calls WHERE started_at>=? AND started_at<?",
                      (start, start + 86400)).fetchone()[0]
    if ops.expired():
        blocker = "Scheduled AI review is paused."
    elif cap and used >= cap:
        blocker = "Daily Codex limit reached · resets at 00:00 UTC."
    elif db.execute("SELECT 1 FROM codex_suspension").fetchone():
        blocker = "Codex paused pending allowance check."
    else:
        blocker = None
    return used, cap, blocker


def draft_queue_page(control, user_id, page=0):
    eligible, flags = available_posts(control, user_id)
    waiting = [row for row, _ in eligible if flags.get(row["id"]) != "archived" and post_desk.needs_draft(row)]
    now = time.time()
    calls, cap, blocker = review_budget(control, now)
    used, limit = post_desk.writing_limits(control.db, post_desk.utc_start(now))
    lines = [tr("Draft queue"), tr("Verified ideas waiting for drafts · {0}", len(waiting)),
             tr("Codex today · {0}/{1} UTC", calls, cap or "∞"),
             tr("Writing today · {0}/{1} batches", used, limit), next_review_slot()]
    if blocker:
        lines.append(tr(blocker))
    if used >= limit:
        lines.append(tr("Daily writing limit reached · resets at 00:00 UTC."))
    if not waiting:
        lines.append(tr("See the shortlist for ideas still awaiting evidence."))
    buttons = []
    visible = waiting[page * PAGE_SIZE:]
    for row in visible[:PAGE_SIZE]:
        copy = json.loads(row["result"]) if row["result"] else {}
        title = copy.get("title") if language.get() == "fa" else None
        buttons.append([(tr("Report #{0} · {1}", row["id"], clean_text(title or idea_name(row["name"], 45), 45)),
                         f"investigation:report:{row['id']}")])
    return "\n\n".join(lines), keyboard([*buttons, pager("draft_queue", page, len(visible)),
        [("⭐ Shortlist", "shortlist"), ("🔎 Discovery backlog", "project_backlog:pending:0")],
        [("✍️ Ready posts", "desk"), ("Daily limits", "daily_limits"), ("Menu", "home")]])


def ready_page(control, owner, platform=None):
    eligible, flags = available_posts(control, owner)
    cards = [(row, json.loads(row["result"])) for row, _ in eligible
             if row["result"] and flags.get(row["id"]) != "archived"]
    cards = [(row, value) for row, value in cards if value.get("fa") and value.get("en")]
    locale = language.get()
    telegram_submitted, x_submitted = (publication_history.submitted(control.db,owner)
                                      if operator() else (set(),set()))

    def for_platform(target):
        if target == "News":
            return [(row, value) for row, value in cards if post_desk.is_news(row, value)
                    and row["input_id"] not in telegram_submitted
                    and row["id"] not in x_submitted
                    and (("Telegram" in post_desk.route_targets(row, value) and value.get("telegram_" + locale))
                         or "X" in post_desk.route_targets(row, value))]
        if target == "Telegram":
            return [(row, value) for row, value in cards
                    if not post_desk.is_news(row, value)
                    and "Telegram" in post_desk.route_targets(row, value)
                    and value.get("telegram_" + locale)
                    and row["input_id"] not in telegram_submitted]
        return [(row, value) for row, value in cards if target in post_desk.route_targets(row, value)
                and row["id"] not in x_submitted]

    lines = [tr("📰 News") if platform == "News" else tr("✍️ Ready posts")]
    rows = []
    if platform == "News":
        lines.append(tr("Fast-tracked AI news ready to publish ASAP."))
        for row, value in for_platform("News"):
            name = value["title"] if locale == "fa" else idea_name(row["name"], 48)
            rows.append([(f"📰 {name[:48]}", f"posts:News:{row['id']}:{locale}")])
        if not rows:
            lines.append(tr("No urgent news drafts ready right now."))
        pending_news = sum(
            1 for row, _ in eligible
            if flags.get(row["id"]) != "archived" and post_desk.needs_draft(row) and post_desk.is_news(row)
        )
        if pending_news:
            lines.append(tr("{0} news item(s) currently queued for writing.", pending_news))
        rows.append([("✍️ Ready posts", "desk")])
    elif platform:
        lines[0] += " · " + tr(platform)
        for row, value in for_platform(platform):
            name = value["title"] if locale == "fa" else idea_name(row["name"], 52)
            rows.append([(name[:52], f"posts:{platform}:{row['id']}:{locale}")])
        if not rows:
            lines.append(tr("Nothing here yet."))
        rows.append([("✍️ Ready posts", "desk")])
    else:
        rows.append([(f"{tr('📰 News')} · {len(for_platform('News'))}", "ready:News")])
        rows.append([(f"{tr(target)} · {len(for_platform(target))}",
                      f"ready:{target}") for target in ("Telegram", "X")])
        if not cards:
            lines.append(tr("Verified drafts will appear here after a writing batch."))
        sched_count = scheduled_posts.count_scheduled(control.db) if operator() else 0
        if operator():
            sched_label = f"{tr('📅 Scheduled queue')} · {sched_count}" if sched_count else tr("📅 Scheduled queue")
            rows.append([(sched_label, "sched_list"), ("Published posts", "published:0")])
            rows.append([("Saved posts", "box:saved:0"), ("Create X draft", "input:x_new")])
            if Drafts(control.db) and control.db.execute(
                "SELECT 1 FROM x_publish_drafts WHERE user_id=? AND state='draft' LIMIT 1", (owner,)
            ).fetchone():
                rows.append([("My X drafts", "x_drafts:0")])
        else:
            rows.append([("Saved posts", "box:saved:0"), ("Published posts", "published:0")])
            rows.append([("Create X draft", "input:x_new"), ("My X drafts", "x_drafts:0")])
    if operator():
        calls, cap, blocker = review_budget(control, time.time())
        lines.append(tr("Codex today · {0}/{1} UTC", calls, cap or "∞"))
        if blocker:
            lines.append(tr(blocker))
        pending = sum(post_desk.needs_draft(row) for row, _ in eligible if flags.get(row["id"]) != "archived")
        if pending:
            rows.append([(f"{tr('Draft queue')} · {pending}", "draft_queue:0")])
    rows.append([("Menu", "home")])
    return "\n\n".join(lines), keyboard(rows)


def x2tg_page(control, owner):
    body = tr(
        "🔁 X → Telegram\n\nSend a published X post to expand it into a ready Persian post for @TheMissAI:\n"
        "• Send a photo or video with your X text as caption\n"
        "• Or paste your X post text (+ optional tool link)\n"
        "• Or paste the X post link (https://x.com/.../status/...)\n\n"
        "Media is preserved automatically and channel comments stay enabled."
    )
    rows = [[("🔁 Send X post", "input:x2tg")]]
    if owner:
        for row in x_to_telegram.list_drafts(control.db, owner, limit=4):
            first = (row["telegram_fa"] or "").splitlines()[0].strip()
            icon = "🖼" if row["media_kind"] == "photo" else ("🎬" if row["media_kind"] == "video" else "📝")
            rows.append([(f"{icon} {clean_text(first, 44)}", f"x2tg_view:{row['id']}")])
    rows.append([("Menu", "home")])
    return body, keyboard(rows)


def x2tg_preview_keyboard(row, db=None):
    draft_id = row["id"]
    src_mode = "src" if row["source_url"] else "nosrc"
    next_label = tr("➕ Next free slot")
    if db is not None:
        _, slot_lbl = scheduled_posts.next_free_slot(db)
        next_label = f"➕ {slot_lbl}"
    rows = []
    if row["source_url"]:
        rows.append([("🚀 Publish + link", f"x2tg_pub:{draft_id}:src"),
                     (next_label, f"sched_next:x2tg:{draft_id}:fa:auto:src")])
        rows.append([("🚀 Publish (no link)", f"x2tg_pub:{draft_id}:nosrc"),
                     ("⏰ Pick time", f"sched_pick:x2tg:{draft_id}:fa:auto:src")])
    else:
        rows.append([("🚀 Publish to @TheMissAI", f"x2tg_pub:{draft_id}:nosrc"),
                     (next_label, f"sched_next:x2tg:{draft_id}:fa:auto:nosrc")])
        rows.append([("⏰ Pick time", f"sched_pick:x2tg:{draft_id}:fa:auto:nosrc")])
    rows.append([("💬 Ask Codex to revise", f"input:x2tg_revise:{draft_id}")])
    rows.append([("🎨 Generate image", f"x2tg_img:{draft_id}"), ("🖼 Image with logo/ref", f"input:x2tg_ref_img:{draft_id}")])
    rows.append([("🔁 Regenerate", f"x2tg_regen:{draft_id}"), ("✏️ Edit text", f"input:x2tg_edit:{draft_id}")])
    link_label = "🔗 Set tool link" if row["source_url"] else "⚠️ Add tool link (none)"
    rows.append([(link_label, f"input:x2tg_link:{draft_id}"), ("📎 Attach media", f"input:x2tg_media:{draft_id}")])
    rows.append([("🗑 Discard", f"x2tg_del:{draft_id}"), ("Menu", "home")])
    return keyboard(rows)


async def download_telegram_photo(bot, file_id):
    buf = io.BytesIO()
    await bot.download(file_id, destination=buf)
    data = buf.getvalue()
    ext = post_images.image_suffix(data) if data else None
    if not data or not ext or len(data) > post_images.MAX_IMAGE:
        return None
    return data, ext


async def send_x2tg_preview(message, row, db=None):
    base = x_to_telegram.render_telegram(row["telegram_fa"])
    preview = channel_posts.with_source_link(base, row["source_url"], "fa") if row["source_url"] else base
    entities = channel_posts.formatting(preview)
    markup = x2tg_preview_keyboard(row, db=db)
    has_media = bool(row["media_kind"] in ("photo", "video") and (row["media_file_id"] or row["media_bytes"]))
    if has_media and channel_posts.units(preview) <= channel_posts.CAPTION_LIMIT:
        if row["media_kind"] == "photo":
            media = row["media_file_id"] or BufferedInputFile(row["media_bytes"], filename=f"x2tg-{row['id']}.{row['media_ext'] or 'jpg'}")
            await message.answer_photo(media, caption=preview, caption_entities=entities, reply_markup=markup, protect_content=True)
            return
        if row["media_kind"] == "video":
            media = row["media_file_id"] or BufferedInputFile(row["media_bytes"], filename=f"x2tg-{row['id']}.{row['media_ext'] or 'mp4'}")
            await message.answer_video(media, caption=preview, caption_entities=entities, reply_markup=markup, supports_streaming=True, protect_content=True)
            return
    await message.answer(preview, entities=entities, reply_markup=markup, link_preview_options=NO_PREVIEW, protect_content=True)


QUICK_REWRITES = {
    "hookier": "Make the opening hook much punchier and more scroll-stopping in natural conversational Persian (or English for English target) with a fitting emoji and crisp bullet specs, using only verified facts from this report.",
    "shorter": "Make this tighter and punchier, removing filler words while keeping the strong hook, exact verified specs, and natural tone.",
}


def post_page(control, user_id, job=None, locale=None, platform=None):
    eligible, flags = available_posts(control, user_id)
    eligible = [pair for pair in eligible if flags.get(pair[0]["id"]) != "archived" or pair[0]["id"] == job]
    cards = [(row, url, json.loads(row["result"])) for row, url in eligible if row["result"]]
    cards = [(row, url, value) for row, url, value in cards if value["fa"] and value["en"]]
    filters = []
    for target, label in (("X", "X"), ("Telegram", tr("Telegram"))):
        count = sum(target in post_desk.route_targets(row, value) for row, _, value in cards)
        if target != platform and count:
            filters.append((f"{tr(label)} · {count}", f"ready:{target}"))
    if platform:
        if platform == "News":
            cards = [(r, u, v) for r, u, v in cards if post_desk.is_news(r, v) or r["id"] == job]
        elif platform == "Telegram":
            cards = [(r, u, v) for r, u, v in cards
                     if ("Telegram" in post_desk.route_targets(r, v) and not post_desk.is_news(r, v)) or r["id"] == job]
        else:
            cards = [(r, u, v) for r, u, v in cards if platform in post_desk.route_targets(r, v) or r["id"] == job]
        if operator():
            telegram_submitted, x_submitted = publication_history.submitted(control.db, user_id)
            cards = [(r, u, v) for r, u, v in cards if r["id"] == job or
                     (platform in ("Telegram", "News") and r["input_id"] not in telegram_submitted) or
                     (platform == "X" and r["id"] not in x_submitted)]
        if platform in ("Telegram", "News"):
            field = "telegram_" + (locale or language.get())
            ready = [(r, u, v) for r, u, v in cards if v.get(field) or r["id"] == job]
            if job is not None or ready:
                cards = ready
    if job is None and not cards:
        text = ("✍️ Ready posts\n\nVerified ideas are waiting for the next writing batch." if eligible else
                "✍️ Ready posts\n\nNo fully verified posts yet. See the ideas under review.")
        return tr(text), keyboard([filters, [("📥 Inbox", "inbox")], [("⭐ Shortlist", "shortlist"), ("Menu", "home")]])
    index = next((i for i, card in enumerate(cards) if card[0]["id"] == job), 0 if job is None else None)
    if index is None:
        raise ScoutError(tr("This post is no longer available. Open Ready posts again."))
    row, url, value = cards[index]
    job = row["id"]
    locale = locale or language.get()
    report = json.loads(row["report"])
    title = value["title"] if locale == "fa" else re.sub(r"^\[(Both|X|Telegram)\]\s*", "", row["name"])
    targets = post_desk.route_targets(row, value)
    target = "Telegram" if platform == "News" else (platform or targets[0])
    telegram_ready = target == "Telegram" and bool(value.get("telegram_" + locale))
    field = "telegram_" + locale if telegram_ready else locale
    text = value[field].strip()
    draft = channel_posts.draft(row, url, field)
    credit = post_desk.attribution(row)
    header = tr("✍️  Ready posts   ·   {0} / {1}", index + 1, len(cards)) + "  ·  " + tr(target)
    body = [header, clean_text(title, 95), draft,
            tr("Draft for review   ·   ✓ {0} verified claims   ·   Report #{1}", len(report["claims"]), job)]
    other = "en" if locale == "fa" else "fa"
    def link(identifier, lang):
        return f"posts:{platform}:{identifier}:{lang}" if platform else f"card:{identifier}:{lang}"
    alternate = ("English" if locale == "fa" else "فارسی", link(job, other))
    report_action = f"inspect:{job}:{target}:{locale}"
    rows = []
    if target == "Telegram" and not telegram_ready:
        body[-1] += "\n" + tr("Short draft · Longer Telegram version queued")
    pending = control.db.execute("SELECT 1 FROM bot_rewrites WHERE job=?", (job,)).fetchone()
    flag = flags.get(job) if role_context.get() in {"owner", "admin"} else None
    if operator():
        destination_field = "telegram_" + locale if target == "Telegram" else locale
        token = draft_requests.fingerprint(value, destination_field)
        suffix = f"{job}:{destination_field}:{token}"
        item = draft_requests.find(control.db, user_id, job, destination_field)
        if item:
            labels = {"proposal": "Review revision", "answer": "Read answer",
                      "pending": "Codex request queued", "failed": "Request failed"}
            rows.append([(labels[item["state"]], f"request:view:{item['id']}")])
        if not item or item["state"] in ("answer", "failed"):
            rows.append([("💬 Ask Codex to revise", f"input:edit:{suffix}"),
                         ("🔥 Hookier", f"quick_edit:hookier:{suffix}")])
            if flag == "archived":
                rows.append([("✂️ Shorter", f"quick_edit:shorter:{suffix}"),
                             ("Restore post", f"move:active:{job}:{target}:{locale}")])
            else:
                rows.append([("✂️ Shorter", f"quick_edit:shorter:{suffix}"),
                             ("Archive", f"move:archived:{job}:{target}:{locale}")])
            rows.append([("Edit manually", f"input:manual:{suffix}"),
                         ("❓ Ask", f"input:ask:{suffix}")])
        else:
            if flag == "archived":
                rows.append([("Restore post", f"move:active:{job}:{target}:{locale}")])
            else:
                rows.append([("Archive", f"move:archived:{job}:{target}:{locale}")])
        if pending:
            rows.append([("Revision pending.", f"revise:{job}:{field}")])
        version_field = "telegram_" + locale if target == "Telegram" else locale
        if control.db.execute("SELECT 1 FROM draft_versions WHERE job=? AND field=? LIMIT 1",
                              (job, version_field)).fetchone():
            rows.append([("Draft history", f"versions:{job}:{version_field}")])
    else:
        rows.append([("📚 Investigation", report_action), alternate])
    if len(cards) > 1:
        nav = []
        if index:
            nav.append(("‹ Previous", link(cards[index - 1][0]["id"], locale)))
        if index + 1 < len(cards):
            nav.append(("Next ›", link(cards[index + 1][0]["id"], locale)))
        rows.append(nav)
    if operator():
        rows.append([("🛠 More tools", f"post_more:{target}:{job}:{locale}"), ("✍️ Ready posts", "desk")])
    else:
        rows.append([("✍️ Ready posts", "desk"), ("Menu", "home")])
    if telegram_ready:
        sent = control.db.execute("SELECT channel,message FROM channel_posts WHERE input_id=?",
                                  (row["input_id"],)).fetchone()
        top_actions = []
        if sent and operator():
            top_actions.append(("Publication status", f"publication:{job}"))
        elif channel_posts.destination() and not pending:
            top_actions.append(("Preview publication", f"previewtg:{job}:{locale}"))
            if operator():
                _, next_lbl = scheduled_posts.next_free_slot(control.db)
                with_link_len = channel_posts.units(channel_posts.with_source_link(draft, url, locale) if url else draft)
                has_img = bool(channel_posts.ready_image(control.db, user_id, job)) and with_link_len <= channel_posts.CAPTION_LIMIT
                media_mode = "img" if has_img else "txt"
                top_actions.append((f"➕ {next_lbl}", f"sched_next:ready:{job}:{locale}:{media_mode}:src"))
        if top_actions:
            rows.insert(0, top_actions)
        tg_markup = keyboard(rows)
        second_row = []
        if operator() and not sent and value.get("telegram_en") and value.get("telegram_fa"):
            second_row.append(InlineKeyboardButton(text=tr("🎨 Post image"), callback_data=f"image_page:{job}:{locale}"))
        if url:
            second_row.append(InlineKeyboardButton(text=tr("↗ Source"), url=url))
        if second_row:
            tg_markup.inline_keyboard.insert(1 if top_actions else 0, second_row)
        return draft, tg_markup
    if target == "X" and operator():
        linked = None
        if publication_history.exists(control.db, "desk_x_previews"):
            linked = control.db.execute("""SELECT d.id,d.state FROM desk_x_previews l
                JOIN x_publish_drafts d ON d.id=l.draft JOIN investigation_jobs j ON j.id=l.job
                JOIN editorial_jobs e ON e.id=j.editorial_id
                WHERE e.input_id=? AND d.state IN ('published','checking','sending')
                ORDER BY d.id LIMIT 1""", (row["input_id"],)).fetchone()
        if linked and linked["state"] in ("published", "checking", "sending"):
            rows.insert(1, [("Publication status", f"receipt:X:{linked['id']}")])
        else:
            rows.insert(1, [("Preview for X", f"previewx:{job}:{locale}:{token}")])
    buttons = keyboard(rows)
    full_copy = len(draft.encode("utf-16-le")) <= 512
    copy = InlineKeyboardButton(text=tr("📋 Copy post" if full_copy else "📋 Copy text"),
                                copy_text={"text": draft if full_copy else text}, style="success")
    source = InlineKeyboardButton(text=tr("↗ Source"), url=url)
    if credit and not full_copy:
        buttons.inline_keyboard.insert(0, [source])
        body[-1] += "\n" + tr("Copy the full text block to include the author and license.")
        return "\n\n".join(body), buttons
    buttons.inline_keyboard.insert(0, [copy, source])
    if target == "X" and len(text.encode("utf-16-le")) <= 512 and len(url.encode("utf-16-le")) <= 512:
        buttons.inline_keyboard.insert(1, [
            InlineKeyboardButton(text=tr("✂️ Copy X (no link)"), copy_text={"text": text}),
            InlineKeyboardButton(text=tr("💬 Copy Reply 1"), copy_text={"text": url}),
        ])
    elif not full_copy and len(url.encode("utf-16-le")) <= 512:
        buttons.inline_keyboard.insert(1, [InlineKeyboardButton(text=tr("Copy link"), copy_text={"text": url})])
    return "\n\n".join(body), buttons


def post_more_page(control, user_id, target, job, locale):
    eligible, flags = available_posts(control, user_id)
    pair = next(((r, u) for r, u in eligible if r["id"] == job and r["result"]), None)
    if not pair:
        raise ScoutError(tr("This post is no longer available. Open Ready posts again."))
    row, url = pair
    value = json.loads(row["result"])
    title = value["title"] if locale == "fa" else re.sub(r"^\[(Both|X|Telegram)\]\s*", "", row["name"])
    other = "en" if locale == "fa" else "fa"
    targets = post_desk.route_targets(row, value)
    flag = flags.get(job)
    save = ("Unsave", "active") if flag == "saved" else ("Save for later", "saved")
    version_field = "telegram_" + locale if target == "Telegram" else locale
    rows = [
        [("📚 Investigation", f"inspect:{job}:{target}:{locale}"),
         ("English" if locale == "fa" else "فارسی", f"posts:{target}:{job}:{other}")],
    ]
    row2 = [(save[0], f"move:{save[1]}:{job}:{target}:{locale}")]
    if len(targets) == 2:
        switch = "Telegram" if target == "X" else "X"
        row2.append((tr("View {0} version", tr(switch)), f"posts:{switch}:{job}:{locale}"))
    rows.append(row2)
    if control.db.execute("SELECT 1 FROM draft_versions WHERE job=? AND field=? LIMIT 1",
                          (job, version_field)).fetchone():
        rows.append([("Draft history", f"versions:{job}:{version_field}")])
    rows.append([("✍️ Back to post", f"posts:{target}:{job}:{locale}"), ("Menu", "home")])
    markup = keyboard(rows)
    if target == "Telegram" and value.get("telegram_" + locale):
        draft = channel_posts.draft(row, url, "telegram_" + locale)
        copy_with_link = f"{draft}\n\n🔗 {url}" if url else draft
        copy_payload = (
            copy_with_link if len(copy_with_link.encode("utf-16-le")) <= 512
            else draft if len(draft.encode("utf-16-le")) <= 512
            else value["telegram_" + locale].strip() if len(value["telegram_" + locale].strip().encode("utf-16-le")) <= 512
            else None
        )
        if copy_payload:
            markup.inline_keyboard.insert(0, [InlineKeyboardButton(text=tr("📋 Copy Telegram"), copy_text={"text": copy_payload})])
    return tr("🛠 More tools · {0}", clean_text(title, 80)), markup


def pager(prefix, page, remaining):
    nav = []
    if page:
        nav.append(("Previous", f"{prefix}:{page-1}"))
    if remaining > PAGE_SIZE:
        nav.append(("Next", f"{prefix}:{page+1}"))
    return nav


CATEGORY_BADGES = {
    "affordable_access": "⚡ Offer / Free",
    "tool": "🎬 AI Tool",
    "open_source": "📦 Open Source",
    "news": "🔥 Hot News",
    "discovery": "✨ Discovery",
    "workflow": "💡 Workflow",
    "tutorial": "💡 Guide",
    "technique": "💡 Technique",
}


def shortlist_page(control, platform="all", page=0, user_id=None):
    reviewers = owner_context.get() | {user_id} if operator() else {user_id}
    rows = control.db.execute(f"""
        SELECT e.id,i.name,r.evaluation,t.id AS report_id,t.state,t.ready_at,p.report,
            EXISTS(SELECT 1 FROM recommendation_outbox o WHERE o.job_id=t.id AND o.status IN ('pending','sending')
                   AND o.user_id IN (SELECT value FROM json_each(?))) AS pending_delivery
        FROM editorial_jobs e JOIN editorial_inputs i ON i.id=e.input_id
        JOIN editorial_results r ON r.job_id=e.id
        LEFT JOIN investigation_jobs t ON t.id=(
            SELECT max(j.id) FROM investigation_jobs j WHERE j.editorial_id=e.id
        )
        LEFT JOIN investigation_reports p ON p.job_id=t.id
        WHERE e.rule_version>=2 AND {ELIGIBLE_INPUT}
          AND json_extract(r.evaluation,'$.next_action') IN ('investigate','review')
          AND (i.name LIKE '[X]%' OR i.name LIKE '[Telegram]%' OR i.name LIKE '[Both]%')
          AND coalesce((SELECT action FROM memory_feedback WHERE subject='input:'||i.id
                        ORDER BY id DESC LIMIT 1),'') NOT IN ('reject','not_interesting','already_known','misleading')
        ORDER BY e.id DESC LIMIT 120
    """, (json.dumps(sorted(actor for actor in reviewers if actor is not None)),)).fetchall()
    if role_context.get() != "owner":
        team = Team(control.db)
        rows = [item for item in rows if team.eligible("candidate", item["id"])]
    if platform != "all":
        rows = [item for item in rows if platform in post_desk.route_targets(item)]
    drafts = {}
    if user_id:
        eligible, flags = available_posts(control, user_id)
        drafts = {r["id"]: (r, flags.get(r["id"])) for r, _ in eligible}
        rows = [item for item in rows if not (item["report_id"] in drafts and drafts[item["report_id"]][1] == "archived")]

    def rank_key(item):
        ev = json.loads(item["evaluation"])
        score = int(ev.get("relevance_score", 0)) + int(ev.get("usefulness_score", 0))
        ready_tier = 2 if item["report_id"] in drafts and flags_active(item["report_id"], drafts) else 1 if item["report_id"] else 0
        return (ready_tier, score, item["id"])

    def flags_active(report_id, table):
        return report_id in table and table[report_id][1] != "archived"

    rows = sorted(rows, key=rank_key, reverse=True)
    rows = rows[page*PAGE_SIZE:]
    lines = [tr("🔥 Miss AI Picks · Top ranked ideas for X & Telegram.")]
    if operator():
        _, _, blocker = review_budget(control, time.time())
        lines.append(tr(blocker) if blocker else next_review_slot())
    buttons = []
    for item in rows[:PAGE_SIZE]:
        label = re.match(r"^\[(Both|Telegram|X)\]\s*", item["name"])
        if label is None:
            continue
        title = item["name"][label.end():]
        if language.get() == "fa":
            copy = post_desk.idea_copy(control.db, item["id"])
            if item["report_id"]:
                copy = post_desk.get_copy(control.db, item["report_id"]) or copy
            title = copy["title"] if copy else "⏳ " + title
        ev = json.loads(item["evaluation"])
        badge = tr(CATEGORY_BADGES.get(ev.get("category", ""), "✨ Discovery"))
        avg = (int(ev.get("relevance_score", 0)) + int(ev.get("usefulness_score", 0))) // 2
        lines.append(tr("{0} · {1} ({2}) · #{3} · {4}\n{5}",
            badge,
            tr(label[1]),
            avg,
            item['id'],
            clean_text(title, 120),
            idea_stage(item, drafts)))
        buttons.append([(f"#{item['id']} · {clean_text(title, 32)}", f"candidate:{item['id']}")])
    if not buttons:
        lines.append(tr("No eligible, labeled candidates are available yet."))
    if language.get() == "fa" and any("⏳" in line for line in lines):
        lines.append("⏳ در انتظار ترجمه")
    buttons.append(pager(f"ideas:{platform}", page, len(rows)))
    buttons.append([(tr("All ideas" if key == "all" else key), f"ideas:{key}:0")
                    for key in ("all","X","Telegram") if key != platform])
    return "\n\n".join(lines), keyboard([*buttons,
        [("✍️ Ready posts", "desk"), ("Menu", "home")]])


def idea_stage(item, drafts):
    if item["report_id"] in drafts:
        row, flag = drafts[item["report_id"]]
        if flag == "archived":
            return tr("Draft archived")
        return tr("Verified · waiting for writing" if post_desk.needs_draft(row) else "Draft ready")
    if item["report"]:
        report = json.loads(item["report"])
        action = report.get("next_action")
        if action in ("discard", "reject") or any(c["status"] == "contradicted" for c in report["claims"]):
            return tr("Research did not qualify this idea.")
        if action == "seek_evidence" or not report["claims"] or report.get("incomplete") or report.get("questions") or any(
                c["status"] != "supported" for c in report["claims"]):
            return tr("Missing evidence · open the report for details")
        if item["pending_delivery"]:
            return tr("Private recommendation queued")
        return tr("Research complete · no eligible draft")
    if item["state"] == "queued":
        return (tr("Evidence retry · {0}", utc_display(item["ready_at"])) if item["ready_at"] > time.time()
                else tr("Queued for evidence review"))
    if item["state"] == "running":
        return tr("Evidence review in progress")
    if item["state"] == "failed":
        return tr("Evidence review failed · open the candidate")
    return tr("Awaiting evidence review")


def connected_x(user_id):
    if role_context.get() == "admin":
        return x_connection(user_id, delegated_owners=owner_context.get())
    return x_connection(user_id)


def x_draft_page(row, linked=False):
    if row["state"] == "published":
        return post_url(row["post_id"]), None
    if row["state"] != "draft":
        return tr("A publish was already attempted. Check @The_MissAI for the outcome."), None
    rows = []
    nav = [("✍️ Ready posts","desk"),("Published posts","published:0")]
    if not linked:
        rows.append([("Edit draft",f"input:x_edit:{row['id']}:{row['version']}"),("My X drafts","x_drafts:0")])
    rows.append(nav)
    if operator():
        try:
            connected_x(row["user_id"])
        except ScoutError as error:
            body = tr("@The_MissAI · draft #{0}",row["id"]) + "\n\n" + row["text"] + "\n\n" + translated_error(error)
            return body, keyboard(rows)
        rows.insert(0,[("Approve and Publish",f"x_publish:{row['id']}:{row['version']}")])
        return tr("@The_MissAI · draft #{0}\n\n{1}\n\nApproval sends this exact text through the metered X API.",row["id"],row["text"]),keyboard(rows)
    return tr("@The_MissAI · draft #{0}",row["id"])+"\n\n"+row["text"],keyboard(rows)


def x_drafts_page(control, owner, page):
    Drafts(control.db)
    rows = control.db.execute("""SELECT id,text FROM x_publish_drafts
        WHERE user_id=? AND state='draft' ORDER BY id DESC LIMIT ? OFFSET ?""",
        (owner,PAGE_SIZE+1,page*PAGE_SIZE)).fetchall()
    buttons = [[(f"#{row['id']} · {clean_text(row['text'],42)}",f"x_local:{row['id']}")] for row in rows[:PAGE_SIZE]]
    body = tr("My X drafts") + ("\n\n"+tr("Nothing here yet.") if not rows else "")
    return body,keyboard([*buttons,pager("x_drafts",page,len(rows)),
        [("Create X draft","input:x_new"),("Published posts","published:X:0")],
        [("✍️ Ready posts","desk"),("Menu","home")]])


def menu_prompt(control, owner, field):
    prompts = {
        "team_member": "Ask the person to open Scout and share their Telegram ID. Reply here with that number.",
        "x_new": "Reply with the exact X draft text. You will see a preview before publication.",
        "add_lead": "Reply with a public X post URL and optionally its project URL.",
        "quick_idea": "Reply with any HTTPS link (AI tool, offer, GitHub repo, news) and/or a short Persian or English note.",
        "open_candidate": "Reply with the idea number.",
        "submit_candidate": "Reply with the server-staged draft number.",
    }
    if field in prompts:
        return tr(prompts[field])
    if match := re.fullmatch(r"monid_project:(\d{1,18})",field):
        MonidDiscovery(control.db).get(positive(match[1]))
        return tr("Reply with the official tool website or GitHub repository URL.")
    if match := re.fullmatch(r"x_edit:(\d+):(\d+)",field):
        number,version = positive(match[1]),positive(match[2])
        row = Drafts(control.db).get(owner,number)
        if row["version"] != version or row["state"] != "draft" or inbox.linked_preview(control.db,owner,number):
            raise ScoutError("Open a fresh preview.")
        return tr("Reply with the complete replacement X text. You will see a new preview.")+"\n\n"+row["text"]
    if match := re.fullmatch(r"history:(tg|web):(\d+)",field):
        return tr("Reply with a count, optionally followed by start and end UTC dates. Example 10 2026-12-01 2026-12-10.")
    if re.fullmatch(r"interval_custom:(web|x):(\d+)",field):
        return tr("Reply with the polling interval in seconds. Existing source and quota limits apply.")
    if match := re.fullmatch(r"limit_custom:([a-z_]+):(\d+)",field):
        if match[1] not in LIMIT_OPTIONS or current_limits(control.db)[match[1]] != int(match[2]):
            raise ScoutError("Open a fresh preview.")
        if match[1] == "writing":
            return tr("Reply with a new writing limit from 1 to {0}.", post_desk.MAX_WRITING_BATCHES)
        prompts = {
                   "documents":"Reply with a documentation limit from 1 to 144.",
                   "monid":"Reply with a search limit from 1 to 8 per platform."}
        return tr(prompts.get(match[1],"Reply with a value from 0 to 10000. Zero removes this limit."))
    if match := re.fullmatch(r"evidence:(\d+):(official|independent|public)",field):
        return tr("Reply with the exact HTTPS document URL. By submitting it you approve retrieval and AI verification of that document for this investigation.")
    if match := re.fullmatch(r"note:(candidate|investigation):(\d+):([a-z_]+)",field):
        if match[3] in FEEDBACK_LABELS:
            return tr("Reply with your feedback note. This saves feedback and does not publish.")
    return None


def submit_quick_idea(control, owner, raw_text):
    raw = (raw_text or "").strip()
    if not raw or len(raw) > 4000:
        raise ScoutError("Send a short note or HTTPS URL up to 4,000 characters.")
    urls = []
    for match in re.finditer(r"https://[^\s<>\"')]+", raw):
        try:
            clean = reviewable_url(match.group().rstrip(".,);!?"))
        except ScoutError:
            continue
        clean = repository_url(clean) or clean
        if clean not in urls:
            urls.append(clean)
    lead = pasted_lead(raw)
    note = re.sub(r"https?://\S+", "", raw).strip()
    if lead and not note and not lead[1]:
        created = XDiscovery(control.db).pick(*lead)
        return tr("X lead queued." if created else "X lead already recorded."), keyboard([
            [("🔎 X leads", "x_leads"), ("Menu", "home")]])
    if lead:
        XDiscovery(control.db).pick(*lead)
    non_x = [u for u in urls if urlsplit(u).hostname not in {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "t.co"}]
    first_line = next((line.strip() for line in note.splitlines() if line.strip()), "")
    if not first_line and non_x:
        parsed = urlsplit(non_x[0])
        first_line = (parsed.netloc + parsed.path.rstrip("/"))[:90]
    elif not first_line and urls:
        first_line = urlsplit(urls[0]).netloc
    title = f"[Both] {clean_text(first_line or 'Quick idea', 100)}"
    summary = clean_text(raw, 1600) if note else f"Review the AI tool, model, or offer at {non_x[0] if non_x else urls[0]}."
    payload = {
        "name": title,
        "summary": summary,
        "sources": [{"url": u, "kind": "public"} for u in non_x[:3]],
    }
    if non_x:
        payload["discovery_url"] = non_x[0]
    store = EditorialStore(control.db)
    draft_id = store.stage_candidate(payload)
    job_id, _ = store.submit_candidate(draft_id, owner)
    scheduled_posts.track_operator_idea(control.db, job_id, owner)
    return candidate_page(control, job_id)


def menu_reply(control, owner, field, value, key):
    if field == "team_member":
        user = positive(value)
        if user in owner_context.get():
            raise ScoutError("This user is already an owner.")
        return tr("Choose the role for Telegram user {0}.",user),keyboard([
            [("Add as admin",f"team_new:{user}:admin"),("Add as editor",f"team_new:{user}:editor")],
            [("Cancel","team")]])
    if match := re.fullmatch(r"monid_project:(\d{1,18})",field):
        number=positive(match[1])
        MonidDiscovery(control.db).attach(number,value)
        return monid_lead_page(control,number)
    if field == "x_new":
        return x_draft_page(Drafts(control.db).save(owner,value))
    if match := re.fullmatch(r"x_edit:(\d+):(\d+)",field):
        number,version = positive(match[1]),positive(match[2])
        row = Drafts(control.db).get(owner,number)
        if row["version"] != version or row["state"] != "draft" or inbox.linked_preview(control.db,owner,number):
            raise ScoutError("Open a fresh preview.")
        return x_draft_page(Drafts(control.db).save(owner,value,number))
    if field == "add_lead":
        lead = pasted_lead(value)
        if not lead:
            raise ValueError
        created = XDiscovery(control.db).pick(*lead)
        return tr("X lead queued." if created else "X lead already recorded."),keyboard([
            [("🔎 X leads","x_leads"),("Menu","home")]])
    if field == "quick_idea":
        return submit_quick_idea(control, owner, value)
    if field == "open_candidate":
        return candidate_page(control,positive(value))
    if field == "submit_candidate":
        number,_ = EditorialStore(control.db).submit_candidate(positive(value),owner)
        return candidate_page(control,number)
    if match := re.fullmatch(r"history:(tg|web):(\d+)",field):
        return submit_backfill(control,match[1],positive(match[2]),value,key)
    if match := re.fullmatch(r"interval_custom:(web|x):(\d+)",field):
        source,seconds = positive(match[2]),positive(value)
        if match[1]=="web":
            FeedStore(control.db).configure_interval(source,seconds)
            return feeds_view(control,"feed",source)
        sources = XSources(control.db)
        sources.set_interval(source,seconds)
        return x_source_detail(sources,source)
    if match := re.fullmatch(r"limit_custom:([a-z_]+):(\d+)",field):
        value=value.strip().casefold().translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩","01234567890123456789"))
        new=0 if value in ("0","off","خاموش") else positive(value,10000)
        return callback_view(control,f"limit:{match[1]}:{match[2]}:{new}",user_id=owner)
    if match := re.fullmatch(r"evidence:(\d+):(official|independent|public)",field):
        job,created = InvestigationStore(control.db).request_evidence(
            positive(match[1]),value,match[2],key,user_id=owner)
        body = tr("Investigation #{0} {1}.",job,tr("queued with the reviewed URL" if created else "already requested"))
        return body,keyboard([[("Investigation",f"investigation:progress:{job}"),("Reports","reports_home")]])
    if match := re.fullmatch(r"note:(candidate|investigation):(\d+):([a-z_]+)",field):
        job,action = positive(match[2]),match[3]
        if action not in FEEDBACK_LABELS or not value.strip() or len(value)>500:
            raise ValueError
        if match[1]=="candidate":
            EditorialStore(control.db).review_candidate(job,owner,action,value)
            return candidate_page(control,job)
        InvestigationStore(control.db).decision(job,owner,action,value)
        return investigation_page(control,f"report:{job}")
    return None


def memory_page(control, proposal_id=None):
    editorial = EditorialStore(control.db)
    if proposal_id is None:
        state = editorial.memory.status()
        lines = [tr("Editorial memory"), tr("Active profile v{0}", state['active_profile']),
                 tr("Published examples {0} · Approved {1} · Other reviewed {2}",
                     state['published_examples'],
                     state['approved_examples'],
                     state['negative_examples']),
                 tr("New feedback {0}/{1}", state['new_feedback'], state['feedback_threshold'])]
        if state["pending_proposal"]:
            buttons = [[("Review proposal", f"memory:proposal:{state['pending_proposal']}")]]
        elif state["new_feedback"] >= state["feedback_threshold"]:
            buttons = [[("Generate proposal", "memory:propose")]]
        else:
            buttons = []
        return "\n".join(lines), keyboard([*buttons, [("AI editorial", "ai")]])
    proposal = editorial.profiles.proposal(proposal_id)
    lines = [tr("Editorial proposal #{0} · {1}", proposal_id, tr(proposal['state'])), tr("Based on profile v{0}", proposal['base_version'])]
    for change in proposal["changes"]:
        lines.extend(["", f"{change['field'].title()} · {change['addition']}", change["reason"],
                      tr("{0} matching decisions · {1}", change['count'], change['risk'])])
        for example in change["examples"]:
            if role_context.get() != "owner" and not Team(control.db).eligible(
                    "report" if example["origin"] == "investigation" else "candidate", example["target_id"]):
                continue
            title = clean_text(example["name"], 80)
            note = clean_text(example["feedback"], 110)
            lines.append(f"• {example['origin'].title()} #{example['target_id']} · {title}" + (f" · {note}" if note else ""))
    footer = [[("Editorial memory", "memory")]]
    if proposal["state"] == "pending":
        footer.insert(0, [(tr("Approve and activate #{0}", proposal_id), f"memory:approve:{proposal_id}"),
                          ("Dismiss", f"memory:dismiss:{proposal_id}")])
    return "\n".join(lines), keyboard(footer)


def editorial_page(control, action="ai"):
    store = EditorialStore(control.db)
    if action == "ai":
        status = store.status()
        body = (tr("AI editorial\nEnabled: {0}\nQueued {1} · Running {2} · Failed {3}\nCompleted {4}\nProvider: {5} · Rules v{6}\n\nTelegram posts require a separate, current channel permission. Source authorization is managed through the local CLI.",
            tr('yes' if status['enabled'] else 'no'),
            status['queued'],
            status['running'],
            status['failed'],
            status['completed'],
            tr(clean_text(status['provider_state'], 80)),
            status['rule_version']))
        return body, keyboard([
            [(tr("Enable") if not status['enabled'] else tr("Disable"), f"editorial:toggle:{int(not status['enabled'])}")],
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
            return tr("Unlimited") if value == 0 else f"{value:,}"
        provider_state = clean_text(status.get("provider_state", "unknown"), 60)
        body = (
            tr("AI usage today (UTC)\nProvider state: {0}\nCalls: {1:,} · Input tokens: {2:,}\nOutput tokens: {3:,} · Cached input: {4:,}\nAggregate duration: {5:,} ms\nProcessing budget: {6} calls · {7} tokens\nFiltered: {8:,}",
                tr(provider_state),
                metric('calls'),
                metric('input_tokens'),
                metric('output_tokens'),
                metric('cached_input_tokens'),
                metric('duration_ms'),
                cap('call_budget'),
                cap('token_budget'),
                metric('filtered'))
        )
        buttons = []
        if store.limit_generation("codex") is not None:
            buttons.append([("Resume Codex after verifying allowance reset", "editorial:resume_limit_confirm")])
        buttons.append([("AI editorial", "ai"), ("Menu", "home")])
        return body, keyboard(buttons)
    if action == "rules":
        rules = store.rules()
        body = (tr("Editorial rules · v{0}\nPriorities: {1}\nDepriorities: {2}\n\n{3}",
            rules.version,
            clean_text(tr(rules.priorities), 350) or tr("(empty)"),
            clean_text(tr(rules.depriorities), 350) or tr("(empty)"),
            (tr(RULE_HELP) + ", ".join(RULE_PRESETS))))
        return body, keyboard([[("🎯 Behavior & strategy", "strategy")], [('AI editorial', 'ai'), ('Menu', 'home')]])
    if action == "results":
        rows = store.results(3 if role_context.get() == "owner" else 100)
        if role_context.get() != "owner":
            rows = [row for row in rows if Team(control.db).eligible("candidate", row["id"])][:3]
        lines = [tr("#{0} · input {1} · rules v{2} · {3} · {4} ms\n{5}",
            row['id'],
            row['input_id'],
            row['rule_version'],
            clean_text(row['provider'], 40),
            row['duration_ms'],
            clean_text(row['name'], 70)) for row in rows]
        for index, row in enumerate(rows):
            evaluation = row.get("evaluation") or {}
            lines[index] += (
                tr("\nRelevance {0} · Usefulness {1} · Novelty {2}\nCategory {3} · Editorial triage {4}",
                    evaluation.get('relevance_score'),
                    evaluation.get('usefulness_score'),
                    evaluation.get('novelty_score'),
                    status_label(clean_text(evaluation.get('category'), 30)),
                    status_label(clean_text(evaluation.get('next_action'), 30)))
            )
            for key in ("summary", "reasons", "claims"):
                value = evaluation.get(key)
                if value:
                    if isinstance(value, (list, tuple)):
                        value = " / ".join(clean_text(item, 90) for item in value[:3])
                    lines[index] += f"\n{tr(key.title())}: {clean_text(value, 140)}"
        return tr("Recent evaluations\n\n") + ("\n\n".join(lines) or tr("No evaluations.")), keyboard([[("🎯 Behavior & strategy", "strategy")], [('AI editorial', 'ai'), ('Menu', 'home')]])
    if action == "failed":
        rows = store.failed_jobs(8 if role_context.get() == "owner" else 100)
        if role_context.get() != "owner":
            rows = [row for row in rows if Team(control.db).eligible("candidate", row["id"])][:8]
        buttons = []
        lines = []
        for row in rows:
            lines.append(tr("#{0} · input {1} · rules v{2} · attempts {3}\n{4}",
                row['id'],
                row['input_id'],
                row['rule_version'],
                row['attempts'],
                clean_text(row['error'], 180)))
            buttons.append([(tr("Retry #{0}", row['id']), f"editorial:retry:{row['id']}")])
        return tr("Failed editorial jobs\n\n") + ("\n\n".join(lines) or tr("No failed jobs.")), keyboard([*buttons, [('AI editorial', 'ai'), ('Menu', 'home')]])
    raise ValueError


def inbox_page(control, owner, section=None, page=0):
    db = control.db
    labels = {"requests": "Codex replies & edits", "review": "Awaiting review",
              "recommendations": "Recommendations", "saved": "Saved posts", "archived": "Archived posts"}
    def visible_entries(key):
        entries = inbox.entries(db, owner, key)
        if role_context.get() != "owner" and key == "recommendations":
            entries = [entry for entry in entries if Team(db).eligible(*target(entry[1]))]
        return entries
    if section:
        if section not in labels:
            raise ValueError
        entries = visible_entries(section)[page * PAGE_SIZE:]
        buttons = [[entry] for entry in entries[:PAGE_SIZE]]
        buttons.append(pager(f"box:{section}", page, len(entries)))
        buttons.append([("📥 Inbox", "inbox"), ("Menu","home")])
        title = tr(labels[section])
        if not entries:
            title += "\n\n" + tr("Nothing here yet.")
        return title, keyboard(buttons)
    rows = []
    for key, label in labels.items():
        count = len(visible_entries(key))
        rows.append([(f"{tr(label)} · {count}", f"box:{key}:0")])
    lines = [tr("📥 Inbox")]
    if role_context.get() == "admin":
        lines.append(tr("Shared ideas and your personal saved posts."))
    if db.execute("SELECT 1 FROM codex_suspension").fetchone():
        lines.append(tr("Codex paused pending allowance check."))
    used, cap = post_desk.writing_limits(db, post_desk.utc_start(time.time()))
    lines.append(tr("Writing batches today · {0}/{1}", used, cap))
    for table, label, action in (("editorial_jobs","Failed editorial jobs","editorial:failed"),
                                 ("investigation_jobs","Failed investigations","investigation:list:failed")):
        count = db.execute(f"SELECT count(*) FROM {table} WHERE state='failed'").fetchone()[0]
        if count:
            rows.append([(f"⚠️ {tr(label)} · {count}", action)])
    rows.append([("Settings", "settings"), ("Menu", "home")])
    return "\n\n".join(lines), keyboard(rows)


def search_reports(db, query):
    key = query.strip().casefold().lstrip("#")
    if not 1 <= len(key) <= 100:
        raise ValueError
    rows = []
    for job, title in db.execute("SELECT id,name FROM investigation_jobs WHERE state='done' ORDER BY id DESC"):
        if role_context.get() != "owner" and not Team(db).eligible("report", job):
            continue
        copy = post_desk.get_copy(db, job)
        persian = copy["title"] if copy else ""
        if key == str(job) or (not query.strip().startswith("#") and (key in title.casefold() or key in persian.casefold())):
            name = persian if language.get() == "fa" and persian else title
            rows.append([(f"#{job} · {idea_name(name,42)}", f"investigation:report:{job}")])
    text = tr("Matching reports · {0}", len(rows))
    if len(rows) > PAGE_SIZE:
        text += "\n" + tr("Showing the newest eight. Search for a more specific title.")
    return text, keyboard([*rows[:PAGE_SIZE], [("Search reports","input:search"),("Reports","investigation:list:done")]])


def draft_report(control, job, platform, locale):
    body, buttons = investigation_page(control, f"report:{job}")
    back = f"posts:{platform}:{job}:{locale}"
    for row in buttons.inline_keyboard:
        row[:] = [button for button in row if button.callback_data not in ("desk",f"backpost:{job}")]
        for button in row:
            if match := re.fullmatch(r"investigation:claim:(\d+):(\d+)",button.callback_data or ""):
                button.callback_data=f"inspect_claim:{match[1]}:{match[2]}:{platform}:{locale}"
    buttons.inline_keyboard = [row for row in buttons.inline_keyboard if row]
    buttons.inline_keyboard.insert(0, [InlineKeyboardButton(text=tr("✍️ Back to post"),callback_data=back)])
    return body, buttons



def request_page(control, owner, number, decision):
    item = draft_requests.open_request(control.db, owner, number, decision)
    locale = item["field"][-2:]
    platform = "Telegram" if item["field"].startswith("telegram_") else "X"
    job = item["job"]
    if decision != "view":
        return post_page(control, owner, job, locale, platform)
    lines = [f"{tr(platform)} · #{job} · {locale.upper()}", item["prompt"]]
    rows = []
    state = item["state"]
    if state == "pending":
        used, limit = post_desk.writing_limits(control.db, post_desk.utc_start(time.time()))
        lines.append(tr("Queued · Writing batches today {0}/{1}. Check here after the next available batch.", used, limit))
        if used >= limit:
            rows.append([("⏱ Daily limits", "daily_limits")])
        rows.append([("Refresh", f"request:view:{number}")])
    elif state == "failed":
        lines.append(tr("No usable response. Try a new request."))
    else:
        lines.extend([tr("Proposed draft" if state == "proposal" else "Codex answer"), item["result"]])
    turns = draft_requests.conversation(control.db, number)
    if turns:
        previous = turns[-1]
        lines.extend([tr("Previous turn"), previous["request"], previous["response"]])
        rows.append([(tr("Earlier draft {0}", index+1), f"alternative:{number}:{index}")
                     for index, turn in enumerate(turns) if turn["kind"] in ("edit", "manual")])
    if state in ("answer", "proposal"):
        rows.append([("Follow-up question", f"input:follow:ask:{number}"),
                     ("Request another version", f"input:follow:edit:{number}")])
    actions = []
    if state == "proposal":
        actions.append(("Use revision", f"request:use:{number}"))
    actions.append(("Cancel" if state == "pending" else "Dismiss", f"request:discard:{number}"))
    rows.extend([actions, [("✍️ Back to post", f"posts:{platform}:{job}:{locale}"),
                           ("📚 Investigation", f"investigation:report:{job}")]])
    rows.append([("📥 Inbox", "inbox")])
    return "\n\n".join(lines), keyboard(rows)


def draft_versions_page(control, owner, job, field, number=None):
    value, versions = draft_requests.versions(control.db, owner, job, field)
    target = "Telegram" if field.startswith("telegram_") else "X"
    back = ("✍️ Back to post", f"posts:{target}:{job}:{field[-2:]}")
    if number is None:
        rows = [[(clean_text(row["text"], 42), f"versions:{job}:{field}:{row['id']}")]
                for row in versions]
        return tr("Draft history"), keyboard([*rows, [back]])
    for row in versions:
        if row["id"] == number:
            token = draft_requests.fingerprint(value, field)
            return tr("Previous draft") + "\n\n" + row["text"], keyboard([
                [("Restore this version", f"restore:{number}:{token}")],
                [("Draft history", f"versions:{job}:{field}"), back]])
    raise ScoutError("Open a fresh preview.")


def published_page(control, owner, page, section="all"):
    db = control.db
    post_desk.initialize(db)
    records = publication_history.entries(db, owner)
    published = [row for row in records if row["state"] in ("published", "recorded")]
    if section == "uncertain":
        entries = [row for row in records if row["state"] == "uncertain"]
    else:
        entries = [row for row in published if section == "all" or row["platform"] == section]
    body = tr("Published posts")
    if section == "uncertain":
        body = tr("Unconfirmed publications")
    body += "\n\n" + tr("Telegram · {0} | X · {1} | Unconfirmed · {2}",
        sum(r["platform"]=="Telegram" for r in published),sum(r["platform"]=="X" for r in published),
        len(records)-len(published))
    if any(row["state"] == "recorded" for row in published):
        body += "\n" + tr("Includes {0} manually recorded links.",sum(row["state"]=="recorded" for row in published))
    entries = entries[page * PAGE_SIZE:]
    if not entries:
        body += "\n\n" + tr("Nothing here yet.")
    rows = []
    for row in entries[:PAGE_SIZE]:
        label = row["text"].partition("\n")[0] if row.get("text") else row.get("name") or str(row["id"])
        if row["state"] == "recorded":
            rows.append([(f"{tr(row['platform'])} · {tr('Recorded link')} #{row['external_id']}",
                          f"receipt:Manual:{row['id']}")])
            continue
        rows.append([(f"{tr(row['platform'])} · {clean_text(label, 44)}",
                      f"receipt:{row['platform']}:{row['id']}")])
    rows.append(pager(f"published:{section}", page, len(entries)))
    rows.extend([[("All", "published:all:0"), ("Telegram", "published:Telegram:0"), ("X", "published:X:0")],
                 [("Unconfirmed publications", "published:uncertain:0")],
                 [("Add published link", "input:published_link")],
                 [("✍️ Ready posts", "desk"), ("Menu", "home")]])
    buttons = keyboard(rows)
    buttons.inline_keyboard.append([
        InlineKeyboardButton(text=tr("↗ Telegram channel"),url="https://t.me/TheMissAI"),
        InlineKeyboardButton(text=tr("↗ X profile"),url="https://x.com/The_MissAI")])
    return body, buttons


def receipt_page(control, owner, platform, identifier):
    post_desk.initialize(control.db)
    for row in publication_history.entries(control.db, owner):
        kind = "Manual" if row["state"] == "recorded" else row["platform"]
        if kind != platform or row["id"] != identifier:
            continue
        body = tr("Publication receipt") + " · " + tr(row["platform"])
        link = None
        if row["state"] == "uncertain":
            body += "\n\n" + tr("Delivery unconfirmed. Check the channel before retrying." if platform=="Telegram"
                                  else "A publish was already attempted. Check @The_MissAI for the outcome.")
        elif row["state"] == "recorded":
            link = (post_url(row["external_id"]) if row["platform"] == "X"
                    else "https://t.me/TheMissAI/" + row["external_id"])
            body += "\n\n" + tr("Manually recorded link · {0}",utc_display(row["recorded_at"]))
            body += "\n" + tr("Publication status was not checked by Scout.")
        else:
            if platform == "X":
                link = post_url(row["post_id"])
            elif str(row["channel"]).startswith("-100"):
                link = f"https://t.me/c/{str(row['channel'])[4:]}/{row['message']}"
            body += "\n\n" + tr("Confirmed · {0}",utc_display(row["confirmed_at"]) if row["confirmed_at"] else tr("Time unavailable"))
        if row["text"]:
            body += "\n\n" + row["text"]
        else:
            body += "\n\n" + tr("The original publication text was not recorded.")
        rows = []
        if row.get("report") and post_desk.get_copy(control.db,row["report"]):
            rows.append([("📚 Investigation", f"investigation:report:{row['report']}")])
        rows.append([("Published posts", "published:0"), ("✍️ Ready posts", "desk")])
        buttons = keyboard(rows)
        if link:
            buttons.inline_keyboard.insert(0,[InlineKeyboardButton(text=tr("Open published post"),url=link)])
        return body,buttons
    raise ScoutError("Open a fresh preview.")


def image_page(control, actor, job, locale):
    post_images.initialize(control.db)
    state, token = post_images.view(control.db, actor, job)
    img_cap = post_images.daily_limit(control.db)
    lines = [tr("🎨 Post image · Report #{0}", job), "",
             tr("Image status · {0}", tr(state)),
             tr("Image model · {0}", post_images.model_label()),
             tr("Free image requests today · {0}/{1}", post_images.used(control.db), img_cap or "∞"),
             tr("Automatic images · {0}", tr("On" if post_images.automatic(control.db) else "Off"))]
    rows = []
    if state == "ready":
        rows.append([("👁 View image", f"image_view:{job}:{locale}:{token}")])
    if post_images.configured():
        if state not in ("queued","running"):
            img_row = [("🔄 Regenerate image" if state == "ready" else "🎨 Generate image",
                        f"image_make:{job}:{locale}:{token}")]
            if post_images.codex_configured():
                img_row.append(("🖼 Image with logo/ref", f"input:ready_ref_img:{job}:{locale}"))
            rows.append(img_row)
        enabled = post_images.automatic(control.db)
        rows.append([("Pause automatic images" if enabled else "Enable automatic images",
                      f"image_auto:{job}:{locale}:{int(not enabled)}"),
                     ("⏱ Image limit", "limit:images")])
    else:
        lines.append(tr("Cloudflare Free image generation needs setup."))
    try:
        chk = scheduled_posts.quality_check(control.db, actor, "ready", job, locale, with_image=(state == "ready"))
        lines.append(scheduled_posts.format_checklist(chk))
    except ScoutError:
        pass
    lines.append(tr("Generated illustration · Review before use. Active image cache · seven days."))
    rows.extend([[('Refresh', f'image_page:{job}:{locale}'), ('Back to post', f'posts:Telegram:{job}:{locale}')], [('Menu','home')]])
    return "\n".join(lines), keyboard(rows)


def schedule_picker_page(kind, target_id, locale, media_mode, src_mode, *, control=None, owner=None):
    lines = [tr("⏰ Schedule publication to @TheMissAI")]
    if control is not None and owner:
        try:
            chk = scheduled_posts.quality_check(
                control.db, owner, kind, target_id, locale,
                with_image=(media_mode == "img"), include_source=(src_mode == "src"),
            )
            lines.append(scheduled_posts.format_checklist(chk))
        except ScoutError:
            pass
    lines.append(tr("Choose when Scout should automatically publish this approved post:"))
    now_ts = time.time()
    rows = []
    if control is not None:
        _, next_lbl = scheduled_posts.next_free_slot(control.db, now=now_ts)
        rows.append([(f"➕ {tr('Next free slot')} ({next_lbl})",
                      f"sched_next:{kind}:{target_id}:{locale}:{media_mode}:{src_mode}")])
    _, t2 = scheduled_posts.compute_slot("in_2h", now=now_ts)
    _, t4 = scheduled_posts.compute_slot("in_4h", now=now_ts)
    rows.append([
        (f"{tr('⏱ +2h')} ({t2.split(' ')[1]})", f"sched_set:{kind}:{target_id}:{locale}:{media_mode}:{src_mode}:in_2h"),
        (f"{tr('⏱ +4h')} ({t4.split(' ')[1]})", f"sched_set:{kind}:{target_id}:{locale}:{media_mode}:{src_mode}:in_4h"),
    ])
    if control is not None:
        choices = scheduled_posts.upcoming_slot_choices(control.db, now=now_ts, limit=6)
        slot_btns = []
        for ch in choices:
            tag = f"{ch['label']} · {tr('Busy')}" if ch["occupied"] else f"⏰ {ch['label']}"
            slot_btns.append((tag, f"sched_slot:{kind}:{target_id}:{locale}:{media_mode}:{src_mode}:{ch['ts']}"))
        rows.extend([slot_btns[i:i + 2] for i in range(0, len(slot_btns), 2)])
    back = f"posts:Telegram:{target_id}:{locale}" if kind == "ready" else f"x2tg_view:{target_id}"
    rows.append([("Cancel", back), ("📅 Scheduled queue", "sched_list")])
    return "\n\n".join(lines), keyboard(rows)


def scheduled_queue_page(control, owner):
    plan = scheduled_posts.today_plan(control.db)
    lines = [
        tr("📅 Channel plan · @TheMissAI ({0})", plan["date_str"]),
        tr("Today · Published {0} · Queued {1} · Open slots {2}",
           plan["published_count"], plan["scheduled_count"], plan["empty_today"]),
    ]
    timeline = []
    rows = []
    for slot in plan["slots"]:
        st = slot["status"]
        if st == "published":
            timeline.append(f"{slot['clock']} · ✅ {clean_text(slot['title'], 38)}")
        elif st == "scheduled":
            timeline.append(f"{slot['clock']} · ⏰ {clean_text(slot['title'], 34)} ({slot['badges']})")
            rows.append([(f"⏰ {slot['clock']} · {clean_text(slot['title'], 28)}", f"sched_item:{slot['item']['id']}")])
        elif st == "empty":
            timeline.append(f"{slot['clock']} · ⬜ {tr('Open slot')}")
        else:
            timeline.append(f"{slot['clock']} · · {tr('Passed')}")
    for ex in plan["extra_today"]:
        timeline.append(f"{ex['clock']} · ⏰ {clean_text(ex['title'], 34)} ({ex['badges']})")
        rows.append([(f"⏰ {ex['clock']} · {clean_text(ex['title'], 28)}", f"sched_item:{ex['item']['id']}")])
    lines.append("\n".join(timeline))
    if plan["upcoming"]:
        up_lines = [tr("Upcoming days")]
        for up in plan["upcoming"][:6]:
            up_lines.append(f"{up['clock']} · ⏰ {clean_text(up['title'], 34)} ({up['badges']})")
            rows.append([(f"📅 {up['clock']} · {clean_text(up['title'], 24)}", f"sched_item:{up['item']['id']}")])
        lines.append("\n".join(up_lines))
    rows.append([("⚙️ Posting hours", "sched_slots"), ("✍️ Ready posts", "desk")])
    rows.append([("Menu", "home")])
    return "\n\n".join(lines), keyboard(rows)


def scheduled_slots_page(control):
    slots = scheduled_posts.get_slots(control.db)
    lines = [
        tr("⚙️ Daily posting hours (Tehran)"),
        tr("Current slots · {0}", " · ".join(slots)),
        tr("Choose a preset or enter custom Tehran hours. Next free slot always skips occupied slots."),
    ]
    rows = [
        [(tr("3/day · 11:30 · 17:00 · 21:30"), "sched_preset:3")],
        [(tr("4/day · 11:30 · 15:30 · 19:00 · 22:00"), "sched_preset:4")],
        [(tr("5/day · 10:30 · 13:30 · 16:30 · 19:30 · 22:30"), "sched_preset:5")],
        [("✏️ Custom hours", "input:sched_slots_custom")],
        [("📅 Scheduled queue", "sched_list"), ("Menu", "home")],
    ]
    return "\n\n".join(lines), keyboard(rows)


def scheduled_item_page(control, sched_id):
    scheduled_posts.initialize(control.db)
    item = control.db.execute("SELECT * FROM scheduled_channel_posts WHERE id=?", (sched_id,)).fetchone()
    if not item or item["state"] != "scheduled":
        raise ScoutError(tr("This scheduled post is no longer pending."))
    title = clean_text(scheduled_posts.describe_item(control.db, item), 80)
    when = scheduled_posts.format_tehran(item["publish_at"])
    lines = [
        tr("⏰ Scheduled post #{0}", sched_id),
        title,
        tr("Publish time · {0}", when),
    ]
    try:
        chk = scheduled_posts.quality_check(
            control.db, item["owner"], item["kind"], item["target_id"], item["locale"],
            with_image=bool(item["with_image"]), include_source=bool(item["include_source"]),
        )
        lines.append(scheduled_posts.format_checklist(chk))
    except ScoutError:
        pass
    return "\n\n".join(lines), keyboard([
        [("⬆️ Move earlier", f"sched_swap:{sched_id}:up"), ("⬇️ Move later", f"sched_swap:{sched_id}:down")],
        [("⏭ Next free slot", f"sched_bump:{sched_id}"), ("🚀 Publish now", f"sched_now:{sched_id}")],
        [("❌ Cancel schedule", f"sched_cancel:{sched_id}"), ("📅 Scheduled queue", "sched_list")],
        [("Menu", "home")],
    ])


def callback_view(control, data: str, *, user_id=None, request_key=None):
    if not permitted(role_context.get(), data):
        raise ScoutError(tr("This action requires owner access."))
    if role_context.get() != "owner" and (subject := target(data)):
        if not Team(control.db).eligible(*subject):
            raise ScoutError(tr("This item is restricted."))
    if match := re.fullmatch(r"image_page:(\d+):(en|fa)", data):
        return image_page(control, user_id, positive(match[1]), match[2])
    if match := re.fullmatch(r"image_make:(\d+):(en|fa):([a-f0-9]{16})", data):
        post_images.initialize(control.db)
        if not post_images.configured():
            raise ScoutError(tr("Cloudflare Free image generation needs setup."))
        post_images.queue(control.db, user_id, positive(match[1]), match[3])
        return image_page(control, user_id, positive(match[1]), match[2])
    if match := re.fullmatch(r"image_auto:(\d+):(en|fa):(0|1)", data):
        post_images.initialize(control.db)
        post_images.context(control.db, user_id, positive(match[1]))
        if match[3] == "1" and not post_images.configured():
            raise ScoutError(tr("Cloudflare Free image generation needs setup."))
        post_images.set_automatic(control.db, match[3] == "1")
        return image_page(control, user_id, positive(match[1]), match[2])
    if data.startswith("project_"):
        if not operator() or not user_id:
            raise ValueError
        backlog = ProjectBacklog(control.db)
        if match := re.fullmatch(r"project_backlog:(pending|checked|admitted|skipped):(\d{1,5})",data):
            return project_backlog_page(control,int(match[2]),match[1])
        if match := re.fullmatch(r"project_source:(tg|x|web):(\d{1,18}):(\d{1,5})",data):
            return project_backlog_page(control,int(match[3]),source=(match[1],positive(match[2])))
        if match := re.fullmatch(r"project_(detail|queue|skip):([a-f0-9]{32})",data):
            notice = ""
            if match[1] == "queue":
                count = backlog.queue(user_id,match[2])
                notice = tr("Prioritized for the next available review.") if count else tr("This lead is no longer pending.")
            if match[1] == "skip":
                if backlog.skip(user_id,match[2]):
                    notice = tr("Skipped. You can prioritize it again.")
            return project_detail(control,match[2],notice)
        if data == "project_batch":
            count = backlog.queue(user_id)
            return project_backlog_page(control,notice=tr("Queued {0} unchecked leads for scheduled review.",count))
        if match := re.fullmatch(r"project_batch:(tg|x|web):(\d{1,18})",data):
            source = (match[1],positive(match[2]))
            if role_context.get() != "owner" and not bot_sources.shared_project_source(control.db,*source):
                raise ScoutError(tr("This source's project associations are restricted."))
            count = backlog.queue(user_id,repositories=bot_sources.project_repositories(control.db,*source))
            return project_backlog_page(control,source=source,notice=tr("Queued {0} unchecked leads for scheduled review.",count))
        raise ValueError
    if data == "myid" and user_id:
        return tr("My Telegram ID")+"\n\n"+str(user_id),keyboard([[("Settings","settings"),("Menu","home")]])
    if data == "trending":
        return trending_page(control)
    if data in ("trending:x","trending:youtube","trending:reddit","trending:tiktok"):
        return trending_page(control,data.split(":")[1])
    if match := re.fullmatch(r"trending:(youtube|reddit|tiktok):(\d{1,5})",data):
        return monid_page(control,match[1],int(match[2]))
    if match := re.fullmatch(r"monid_lead:(\d{1,18})",data):
        return monid_lead_page(control,positive(match[1]))
    if data == "reports_home":
        return tr("Investigations"),keyboard([
            [("Completed reports","investigation:list:done"),("Search reports","input:search")],
            [("Pending","investigation:list:pending"),("Failed","investigation:list:failed")],
            [("Research settings","investigations"),("Menu","home")]])
    if data == "statistics" or data.startswith(("stats_", "history:", "x_budget:", "team_new:", "evidence_add:", "feedback_note:")):
        if not user_id or not permitted(role_context.get(), data):
            raise ValueError
        if data == "statistics":
            return statistics_page(control)
        if match := re.fullmatch(r"stats_activity:([01])", data):
            return activity_page(control,int(match[1]),user_id)
        if match := re.fullmatch(r"stats_results:([01]):(discard|shortlist|research):(\d{1,5})",data):
            return activity_results(control,int(match[1]),match[2],int(match[3]))
        if data == "stats_runs":
            return run_history_page(control)
        if data == "stats_week":
            return weekly_statistics(control)
        if data == "stats_conversion":
            return source_conversion_page(control, days=7)
        if match := re.fullmatch(r"stats_conversion:(7|30)", data):
            return source_conversion_page(control, days=int(match[1]))
        if data == "stats_xquota":
            return x_quota_statistics(control)
        if data == "stats_queues":
            ops = Operations(control.db)
            body = tr("Queues")+"\n\n"+tr("Eligible queues · Editorial {0} · Research {1}",
                ops.queue_count("editorial"),ops.queue_count("research"))+"\n"+tr(
                "Blocked historical jobs · Editorial {0} · Research {1}",
                ops.blocked_queue_count("editorial"),ops.blocked_queue_count("research"))
            return body,keyboard([
                [("Editorial queue","stats_editorial:0"),("Pending research","investigation:list:pending")],
                [("Failed editorial jobs","editorial:failed"),("Failed research","investigation:list:failed")],
                [("📊 Statistics","statistics"),("Menu","home")]])
        if match := re.fullmatch(r"stats_editorial:(\d{1,5})",data):
            return editorial_queue_page(control,int(match[1]))
        if data == "stats_sources":
            return tr("Source comparison"),keyboard([
                [("Web","stats_sources:web:0"),("Telegram","stats_sources:tg:0"),("X","stats_sources:x:0")],
                [("📊 Statistics","statistics")]])
        if match := re.fullmatch(r"stats_sources:(web|tg|x):(\d{1,5})",data):
            return compare_sources(control,match[1],int(match[2]),user_id)
        if match := re.fullmatch(r"stats_projects:(\d{1,5})",data):
            return project_statistics(control,int(match[1]))
        if match := re.fullmatch(r"history:(tg|web):(\d+)(?::(5|10|25))?",data):
            source = positive(match[2])
            if not match[3]:
                return backfill_page(control,match[1],source)
            if not request_key:
                raise ValueError
            return submit_backfill(control,match[1],source,match[3],request_key)
        if match := re.fullmatch(r"x_budget:(\d+)(?::(free|off|acct:[a-z0-9][a-z0-9_-]{0,39}))?",data):
            return x_budget_page(control,positive(match[1]),match[2])
        if match := re.fullmatch(r"team_new:(\d+):(admin|editor)",data):
            Team(control.db).change(positive(match[1]),match[2],owner_context.get())
            return team_page(control)
        if match := re.fullmatch(r"evidence_add:(\d+)",data):
            job = positive(match[1])
            row = InvestigationStore(control.db).job(job)
            if not row or row["state"] != "done":
                raise ScoutError("Choose a completed investigation to add a reviewed URL.")
            return tr("Add evidence URL\n\nChoose the source category. Only submit a public document whose retrieval and AI use you have reviewed."),keyboard([
                [("Official documentation",f"input:evidence:{job}:official")],
                [("Independent source",f"input:evidence:{job}:independent"),("Other public lead",f"input:evidence:{job}:public")],
                [("Cancel",f"investigation:report:{job}")]])
        if match := re.fullmatch(r"feedback_note:(candidate|investigation):(\d+)",data):
            back = f"candidate:{match[2]}" if match[1]=="candidate" else f"investigation:report:{match[2]}"
            return tr("Choose feedback to accompany your note."),keyboard([
                *[[(label, f"input:note:{match[1]}:{match[2]}:{key}")] for key,label in FEEDBACK_LABELS.items()],
                [("Cancel",back)]])
        raise ValueError
    if match := re.fullmatch(r"x_drafts:(\d{1,5})",data):
        return x_drafts_page(control,user_id,int(match[1]))
    if match := re.fullmatch(r"x_local:(\d+)",data):
        number = positive(match[1])
        row = Drafts(control.db).get(user_id,number)
        linked = inbox.linked_preview(control.db,user_id,number)
        if linked:
            inbox.check_x_preview(control.db,user_id,number)
        return x_draft_page(row,linked=linked)
    if data == "workers":
        return tr("Workers & health"), keyboard([
            [("📝 Editorial","ai"),("🔬 Investigations","investigations")],
            [("📊 Daily stats","daily:today"),("🩺 Health","health")],
            [("Settings","settings"),("Menu","home")]])
    if data == "inbox":
        return inbox_page(control, user_id)
    if data in ("ready:X", "ready:Telegram", "ready:News"):
        return ready_page(control, user_id, data.split(":")[1])
    if data == "x2tg":
        return x2tg_page(control, user_id)
    if match := re.fullmatch(r"published:(\d{1,5})", data):
        if not operator():
            raise ValueError
        return published_page(control, user_id, int(match[1]))
    if match := re.fullmatch(r"published:(all|X|Telegram|uncertain):(\d{1,5})", data):
        if not operator():
            raise ValueError
        return published_page(control, user_id, int(match[2]),match[1])
    if match := re.fullmatch(r"receipt:(X|Telegram|Manual):(\d+)",data):
        if not operator():
            raise ValueError
        return receipt_page(control,user_id,match[1],positive(match[2]))
    if match := re.fullmatch(r"versions:(\d+):((?:telegram_)?(?:fa|en))(?::(\d+))?", data):
        if not operator():
            raise ValueError
        return draft_versions_page(control, user_id, positive(match[1]), match[2],
                                   positive(match[3]) if match[3] else None)
    if match := re.fullmatch(r"restore:(\d+):([a-f0-9]{16})", data):
        if not operator():
            raise ValueError
        job, field = draft_requests.restore(control.db, user_id, positive(match[1]), match[2])
        return post_page(control, user_id, job, field[-2:], "Telegram" if field.startswith("telegram_") else "X")
    if match := re.fullmatch(r"box:(requests|review|recommendations|saved|archived):(\d{1,5})", data):
        return inbox_page(control, user_id, match[1], int(match[2]))
    if match := re.fullmatch(r"post_more:(X|Telegram):(\d+):(en|fa)", data):
        if not operator():
            raise ValueError
        return post_more_page(control, user_id, match[1], positive(match[2]), match[3])
    if match := re.fullmatch(r"move:(active|saved|archived):(\d+):(X|Telegram):(fa|en)", data):
        job = positive(match[2])
        ready, flags = available_posts(control, user_id)
        next_job = None
        if match[1] == "archived":
            tg_sub, x_sub = publication_history.submitted(control.db, user_id) if operator() else (set(), set())
            remaining_ids = []
            for r, _ in ready:
                if r["id"] == job or flags.get(r["id"]) == "archived" or not r["result"]:
                    continue
                v = json.loads(r["result"])
                if not (v.get("fa") and v.get("en")):
                    continue
                if match[3] not in post_desk.route_targets(r, v):
                    continue
                if match[3] == "Telegram" and (post_desk.is_news(r, v) or not v.get("telegram_" + match[4]) or r["input_id"] in tg_sub):
                    continue
                if match[3] == "X" and r["id"] in x_sub:
                    continue
                remaining_ids.append(r["id"])
            if remaining_ids:
                next_job = remaining_ids[0]
        inbox.move(control.db, user_id, job, match[1], ready=ready)
        if match[1] == "archived":
            if next_job is not None:
                body, markup = post_page(control, user_id, next_job, match[4], match[3])
                if markup:
                    markup.inline_keyboard.append([
                        InlineKeyboardButton(
                            text=tr("↩️ Restore archived post"),
                            callback_data=f"move:active:{job}:{match[3]}:{match[4]}",
                        )
                    ])
                return body, markup
            return tr("Archived. Find it in Inbox."), keyboard([
                [("Restore post", f"move:active:{job}:{match[3]}:{match[4]}")],
                [("✍️ Ready posts", "desk"), ("📥 Inbox", "inbox")]])
        copy = post_desk.get_copy(control.db, job)
        if not copy or not copy.get("fa") or not copy.get("en"):
            return investigation_page(control, f"report:{job}")
        return post_page(control, user_id, job, match[4], match[3])
    if match := re.fullmatch(r"inspect:(\d+):(X|Telegram):(en|fa)", data):
        return draft_report(control, positive(match[1]), match[2], match[3])
    if match := re.fullmatch(r"inspect_claim:(\d+):(\d+):(X|Telegram):(en|fa)",data):
        job,index=positive(match[1]),positive(match[2])
        body,buttons=investigation_page(control,f"claim:{job}:{index}")
        return body,keyboard([
            [("✍️ Back to post",f"posts:{match[3]}:{job}:{match[4]}"),("Report",f"inspect:{job}:{match[3]}:{match[4]}")],
            [("Reports","reports_home"),("Menu","home")]])
    if match := re.fullmatch(r"ideas:(all|X|Telegram):(\d{1,5})", data):
        return shortlist_page(control, match[1], int(match[2]), user_id)
    if user_id and operator() and (match := re.fullmatch(r"draft_queue:(\d{1,5})", data)):
        return draft_queue_page(control, user_id, int(match[1]))
    if re.fullmatch(r"investigation:list:(pending|done|failed):\d{1,5}", data):
        return investigation_page(control, data.partition(":")[2])
    if match := re.fullmatch(r"previewx:(\d+):(en|fa):([a-f0-9]{16})", data):
        job = positive(match[1])
        row, _ = draft_requests.context(control.db, user_id, job, match[2], match[3])
        text = channel_posts.draft(row, post_desk.document(control.db, row), match[2])
        back = ("Cancel", f"posts:X:{job}:{match[2]}")
        if not os.environ.get("SCOUT_X_PUBLISH_CONNECTION"):
            return text + "\n\n" + tr("X publishing needs a write-enabled connection for @The_MissAI."), keyboard([[back]])
        draft = inbox.x_preview(control.db, user_id, job, match[2], text)
        body, buttons = x_draft_page(draft, linked=True)
        if buttons:
            buttons.inline_keyboard.extend(keyboard([[back]]).inline_keyboard)
        return body, buttons
    if match := re.fullmatch(r"publication:(\d+)", data):
        sent = control.db.execute("""SELECT p.input_id FROM channel_posts p
            JOIN editorial_jobs e ON e.input_id=p.input_id
            JOIN investigation_jobs j ON j.editorial_id=e.id WHERE j.id=?""", (positive(match[1]),)).fetchone()
        if not sent:
            raise ValueError
        return receipt_page(control,user_id,"Telegram",sent[0])
    if data == "overview":
        post_desk.initialize(control.db)
        calls = control.db.execute("SELECT count(*) FROM codex_calls WHERE started_at>=unixepoch('now','start of day')").fetchone()[0]
        cap = Operations(control.db).settings()["codex_calls"]
        usage = tr("Codex today · {0}/{1} UTC", calls, cap or "∞")
        return tr("📊 Scout overview\n\nSources · retained items\nTelegram   {0} · {1}\nX   {2} · {3}\nWeb   {4} · {5}\n\nEditorial queue   {6}\nResearch queue   {7}\nRevisions   {8}\nPublished to Telegram   {9}", *bot_sources.metrics(control.db)) + "\n" + usage, keyboard([
            [("📊 Daily stats", "daily:today"), ("📊 Statistics", "statistics")],
            [("Sources", "social_sources")],
            [("✍️ Ready posts", "desk"), ("Menu", "home")]])
    if match := re.fullmatch(r"source_stats:(tg|x|web):(\d{1,18})(?::(\d{1,5}))?", data):
        if role_context.get() not in {"owner", "admin"} or not user_id:
            raise ValueError
        return source_stats_page(control, match[1], positive(match[2]), user_id,int(match[3] or 0))
    if match := re.fullmatch(r"related:(tg|x|web):(\d+):(\d{1,6})", data):
        kind, source, page = match[1], positive(match[2]), int(match[3])
        total, items = bot_sources.related(control.db, kind, source, page)
        lines = [tr("Related posts · {0} retained", total)]
        rows = []
        for identifier, date, matches, link in items:
            if role_context.get() != "owner":
                matches = [(direct, item) for direct, item in matches
                           if Team(control.db).eligible("candidate", item["id"])]
                if not matches:
                    continue
                lines.append(date[:16] + " UTC")
                link = ""
            else:
                lines.append(f"#{identifier} · {date[:16]} UTC")
            if link and isinstance(link, str) and link.startswith("https://"):
                lines.append(clean_text(link.split("?")[0].split("#")[0], 90))
            if not matches:
                lines.append(tr("No linked editorial job"))
            for direct, item in matches:
                label = tr("Direct" if direct else "Repository match")
                lines.append(f"{label} · {status_label(item['action'])}")
                rows.append([(f"#{item['id']} · {idea_name(item['name'], 35)}", f"candidate:{item['id']}")])
        if role_context.get() != "owner" and not rows:
            lines.append(tr("No shared candidates on this page."))
        nav = [(tr("Previous"), f"related:{kind}:{source}:{page-1}")] if page else []
        if total > (page+1)*6:
            nav.append(("Next", f"related:{kind}:{source}:{page+1}"))
        back = {"tg":"source", "x":"x_source", "web":"feed"}[kind]
        return "\n".join(lines), keyboard([*rows, nav,
            [("Source stats", f"source_stats:{kind}:{source}"), ("Source settings", f"{back}:{source}")],
            [("Menu", "home")]])
    if match := re.fullmatch(r"posts:(X|Telegram|News):(\d{1,18}):(en|fa)", data):
        return post_page(control, user_id, int(match[2]) or None, match[3], match[1])
    if match := re.fullmatch(r"tgbody:(\d+):(en|fa)", data):
        return post_page(control, user_id, positive(match[1]), match[2], "Telegram")
    if match := re.fullmatch(r"revise:(\d+):((?:telegram_)?(?:en|fa))", data):
        body = tr("Send your writing request like this\n/revise {0} {1} Make the opening more conversational", match[1], match[2])
        buttons = keyboard([[("✍️ Ready posts","desk")]])
        buttons.inline_keyboard.append([InlineKeyboardButton(text=tr("Copy command"),
            copy_text={"text": f"/revise {match[1]} {match[2]} "})])
        return body, buttons
    if data in {"news_alerts:0", "news_alerts:1"}:
        if not operator():
            raise ValueError
        scheduled_posts.set_news_alerts(control.db, data.endswith(":1"))
        return navigation(control, "alerts")
    if data in {"daily_digest:0", "daily_digest:1"}:
        if not operator():
            raise ValueError
        scheduled_posts.set_daily_digest(control.db, data.endswith(":1"))
        return navigation(control, "alerts")
    if data == "sched_list":
        if not operator():
            raise ValueError
        return scheduled_queue_page(control, user_id)
    if data == "sched_slots":
        if not operator():
            raise ValueError
        return scheduled_slots_page(control)
    if match := re.fullmatch(r"sched_preset:(3|4|5)", data):
        if not operator():
            raise ValueError
        scheduled_posts.set_slots(control.db, list(scheduled_posts.SLOT_PRESETS[match[1]]))
        return scheduled_slots_page(control)
    if match := re.fullmatch(r"sched_item:(\d+)", data):
        if not operator():
            raise ValueError
        return scheduled_item_page(control, positive(match[1]))
    if match := re.fullmatch(r"sched_swap:(\d+):(up|down)", data):
        if not operator():
            raise ValueError
        scheduled_posts.swap_order(control.db, positive(match[1]), match[2])
        return scheduled_queue_page(control, user_id)
    if match := re.fullmatch(r"sched_bump:(\d+)", data):
        if not operator():
            raise ValueError
        scheduled_posts.bump_to_next_slot(control.db, positive(match[1]))
        return scheduled_item_page(control, positive(match[1]))
    if match := re.fullmatch(r"sched_cancel:(\d+)", data):
        if not operator():
            raise ValueError
        scheduled_posts.cancel(control.db, user_id, positive(match[1]))
        return scheduled_queue_page(control, user_id)
    if match := re.fullmatch(r"sched_pick:(ready|x2tg):(\d+):(en|fa):(img|txt|auto):(src|nosrc)", data):
        if not operator():
            raise ValueError
        return schedule_picker_page(match[1], positive(match[2]), match[3], match[4], match[5],
                                    control=control, owner=user_id)
    if match := re.fullmatch(r"sched_next:(ready|x2tg):(\d+):(en|fa):(img|txt|auto):(src|nosrc)", data):
        if not operator():
            raise ValueError
        kind, tid, locale, media_mode, src_mode = match[1], positive(match[2]), match[3], match[4], match[5]
        publish_at, short_lbl = scheduled_posts.next_free_slot(control.db)
        if kind == "ready":
            sid = scheduled_posts.schedule_ready(
                control.db, user_id, tid, locale,
                with_image=(media_mode == "img"),
                include_source=(src_mode == "src"),
                publish_at=publish_at,
            )
        else:
            sid = scheduled_posts.schedule_x2tg(
                control.db, user_id, tid,
                include_source=(src_mode == "src"),
                publish_at=publish_at,
            )
        lines = [tr("✅ Added to next free slot · {0} Tehran", short_lbl)]
        try:
            chk = scheduled_posts.quality_check(
                control.db, user_id, kind, tid, locale,
                with_image=(media_mode == "img"), include_source=(src_mode == "src"),
            )
            lines.append(scheduled_posts.format_checklist(chk))
        except ScoutError:
            pass
        return "\n\n".join(lines), keyboard([
            [("📅 Scheduled queue", "sched_list"), ("❌ Undo", f"sched_cancel:{sid}")],
            [("✍️ Ready posts", "desk"), ("Menu", "home")],
        ])
    if match := re.fullmatch(r"sched_slot:(ready|x2tg):(\d+):(en|fa):(img|txt|auto):(src|nosrc):(\d{9,12})", data):
        if not operator():
            raise ValueError
        kind, tid, locale, media_mode, src_mode, ts_val = (
            match[1], positive(match[2]), match[3], match[4], match[5], float(match[6]),
        )
        if kind == "ready":
            sid = scheduled_posts.schedule_ready(
                control.db, user_id, tid, locale,
                with_image=(media_mode == "img"),
                include_source=(src_mode == "src"),
                publish_at=ts_val,
            )
        else:
            sid = scheduled_posts.schedule_x2tg(
                control.db, user_id, tid,
                include_source=(src_mode == "src"),
                publish_at=ts_val,
            )
        when_str = scheduled_posts.format_tehran(ts_val)
        lines = [tr("✅ Scheduled for {0}\n\nScout will publish this post to @TheMissAI automatically.", when_str)]
        try:
            chk = scheduled_posts.quality_check(
                control.db, user_id, kind, tid, locale,
                with_image=(media_mode == "img"), include_source=(src_mode == "src"),
            )
            lines.append(scheduled_posts.format_checklist(chk))
        except ScoutError:
            pass
        return "\n\n".join(lines), keyboard([
            [("📅 Scheduled queue", "sched_list"), ("❌ Undo", f"sched_cancel:{sid}")],
            [("✍️ Ready posts", "desk"), ("Menu", "home")],
        ])
    if match := re.fullmatch(r"sched_set:(ready|x2tg):(\d+):(en|fa):(img|txt|auto):(src|nosrc):(in_2h|in_4h|t_11|t_18|t_21)", data):
        if not operator():
            raise ValueError
        kind, tid, locale, media_mode, src_mode, slot_key = (
            match[1], positive(match[2]), match[3], match[4], match[5], match[6],
        )
        publish_at, when_str = scheduled_posts.compute_slot(slot_key)
        if kind == "ready":
            sid = scheduled_posts.schedule_ready(
                control.db, user_id, tid, locale,
                with_image=(media_mode == "img"),
                include_source=(src_mode == "src"),
                publish_at=publish_at,
            )
        else:
            sid = scheduled_posts.schedule_x2tg(
                control.db, user_id, tid,
                include_source=(src_mode == "src"),
                publish_at=publish_at,
            )
        lines = [tr("✅ Scheduled for {0}\n\nScout will publish this post to @TheMissAI automatically.", when_str)]
        try:
            chk = scheduled_posts.quality_check(
                control.db, user_id, kind, tid, locale,
                with_image=(media_mode == "img"), include_source=(src_mode == "src"),
            )
            lines.append(scheduled_posts.format_checklist(chk))
        except ScoutError:
            pass
        return "\n\n".join(lines), keyboard([
            [("📅 Scheduled queue", "sched_list"), ("❌ Undo", f"sched_cancel:{sid}")],
            [("✍️ Ready posts", "desk"), ("Menu", "home")],
        ])
    if match := re.fullmatch(r"previewtg:(\d+):(en|fa)", data):
        _, channel, text, token = channel_posts.preview(control.db, user_id, positive(match[1]), match[2])
        chan_label = channel_posts.CHANNEL_HANDLE if str(channel) == "-1003508934406" else str(channel)
        _, next_lbl = scheduled_posts.next_free_slot(control.db)
        return text, keyboard([
            [(tr("Approve and publish to {0}", chan_label), f"sendtg:{match[1]}:{match[2]}:{token}")],
            [(f"➕ {next_lbl}", f"sched_next:ready:{match[1]}:{match[2]}:txt:src"),
             ("⏰ Pick time", f"sched_pick:ready:{match[1]}:{match[2]}:txt:src")],
            [(tr("Publish without source link"), f"sendtg:{match[1]}:{match[2]}:{token}:txt:nosrc"),
             ("Cancel", f"posts:Telegram:{match[1]}:{match[2]}")],
        ])
    if match := re.fullmatch(r"request:(view|use|discard):(\d+)", data):
        if not operator():
            raise ValueError
        return request_page(control, user_id, positive(match[2]), match[1])
    if match := re.fullmatch(r"alternative:(\d+):([0-2])(:use)?", data):
        if not operator():
            raise ValueError
        job, field, text = draft_requests.alternative(control.db, user_id, positive(match[1]),
                                                      int(match[2]), bool(match[3]))
        if match[3]:
            return post_page(control, user_id, job, field[-2:], "Telegram" if field.startswith("telegram_") else "X")
        return tr("Previous draft") + "\n\n" + text, keyboard([
            [("Use revision", data + ":use")], [("Cancel", f"request:view:{match[1]}")]])
    if data == "strategy" or data.startswith("strategy:"):
        if not operator() or not user_id:
            raise ValueError
        body, rows = bot_strategy.page(control.db, user_id, data)
        return body, keyboard(rows)
    if match := re.fullmatch(r"interval:(web|x):(\d+)(?::(1|6|12|24))?", data):
        web = match[1] == "web"
        number = positive(match[2])
        back = f"feed:{number}" if web else f"x_source:{number}"
        if not match[3]:
            return tr("Polling interval"), keyboard([
                [(tr("{0} hours", h), f"{data}:{h}") for h in (1,6)],
                [(tr("{0} hours", h), f"{data}:{h}") for h in (12,24)],
                [("Custom interval",f"input:interval_custom:{match[1]}:{number}")],
                [("Cancel", back)]])
        seconds = int(match[3]) * 3600
        if web:
            FeedStore(control.db).configure_interval(number, seconds)
            return feeds_view(control, "feed", number)
        XSources(control.db).set_interval(number, seconds)
        return x_source_detail(XSources(control.db), number)
    if data == "team":
        return team_page(control)
    if data.startswith("team:"):
        _, user, role = data.split(":")
        Team(control.db).change(positive(user), role, owner_context.get(), existing=True)
        return team_page(control)
    if data == "desk" and user_id:
        return ready_page(control, user_id)
    if data.partition(":")[0] in {"card", "brief", "translate", "original", "backpost"} and user_id:
        return post_action(control, user_id, data)
    if data in {"settings", "collection", "alerts", "alerts_legacy", "guide", "language", "add_idea", "draft_help"}:
        return navigation(control, data)
    if data == "shortlist":
        return shortlist_page(control, user_id=user_id)
    parts = data.split(":")
    action = parts[0]
    if data == "home":
        return home(control)
    if data == "source_help":
        return tr("Add a source\n\nChoose a joined Telegram channel or register an X account or feed. Collection and AI permissions are checked separately."), keyboard([
            [("Add joined channel", "joined:0")],
            [("Add X account", "input:add_x"), ("Add feed", "input:add_feed")],
            [("Sources", "social_sources"), ("Menu", "home")],
        ])
    if data == "social_sources":
        return social_sources_page()
    if action == "x_sources" and len(parts) == 2:
        return x_source_list(XSources(control.db), 0 if parts[1] == "0" else positive(parts[1], 100_000))
    if action in {"x_source", "x_confirm"} and len(parts) == 2:
        sources = XSources(control.db)
        source_id = positive(parts[1])
        if action == "x_confirm":
            sources.inspect(source_id)
            return tr("Remove this X account from Scout’s source list?"), keyboard([
                [("Remove account", f"x_act:{source_id}:remove"), ("Cancel", f"x_source:{source_id}")],
            ])
        return x_source_detail(sources, source_id)
    if action == "x_act" and len(parts) == 3 and parts[2] in {"enable", "disable", "remove"}:
        sources = XSources(control.db)
        source_id = positive(parts[1])
        sources.change(source_id, parts[2])
        return x_source_list(sources, 0) if parts[2] == "remove" else x_source_detail(sources, source_id)
    if data == "ai":
        return editorial_page(control)
    if data == "candidate_help":
        if not operator():
            return tr("Only operators may submit staged candidates."),keyboard([[("Add an idea","add_idea"),("Menu","home")]])
        return tr("Submit a server-staged, independently authored candidate by its draft number."),keyboard([
            [("Browse staged candidates","staged:0"),("Enter draft number","input:submit_candidate")],
            [("Add an idea","add_idea"),("Menu","home")]])
    if match := re.fullmatch(r"staged:(\d{1,5})",data):
        if not operator():
            raise ValueError
        page=int(match[1])
        rows=control.db.execute("""SELECT id,name FROM candidate_drafts WHERE job_id IS NULL
            ORDER BY id DESC LIMIT ? OFFSET ?""",(PAGE_SIZE+1,page*PAGE_SIZE)).fetchall()
        buttons=[[(f"#{row['id']} · {clean_text(row['name'],42)}",f"staged_view:{row['id']}")] for row in rows[:PAGE_SIZE]]
        return tr("Staged candidates")+("\n\n"+tr("Nothing here yet.") if not rows else ""),keyboard([
            *buttons,pager("staged",page,len(rows)),[("Add an idea","add_idea"),("Menu","home")]])
    if match := re.fullmatch(r"staged_(view|submit):(\d+)",data):
        if not operator() or not user_id:
            raise ValueError
        draft=positive(match[2])
        if match[1]=="submit":
            number,_=EditorialStore(control.db).submit_candidate(draft,user_id)
            return candidate_page(control,number)
        row=control.db.execute("SELECT name,text,job_id FROM candidate_drafts WHERE id=?",(draft,)).fetchone()
        if not row:
            raise ScoutError("Open a fresh preview.")
        if row["job_id"]:
            return candidate_page(control,row["job_id"])
        payload=json.loads(row["text"])
        body=clean_text(row["name"],100)+"\n\n"+clean_text(payload.get("summary"),1200)
        return body,keyboard([[("Submit candidate",f"staged_submit:{draft}")],[("Cancel","staged:0")]])
    if len(parts) == 2 and action in {"feeds", "feed", "feed_enable", "feed_disable", "archive", "archive_yes", "archived", "restore_feed"}:
        if action in ("feeds","archived") and parts[1] == "0":
            return feeds_view(control, action, 0)
        return feeds_view(control, action, positive(parts[1]))
    if action == "feedback" and len(parts) == 3 and parts[1] in {"candidate", "investigation"}:
        prefix, job_id = parts[1], positive(parts[2])
        back = f"candidate:{job_id}" if prefix == "candidate" else f"investigation:report:{job_id}"
        body = tr("What should Scout remember about #{0}? This only saves feedback.", job_id)
        return body, keyboard([
            *feedback_buttons(prefix, job_id, more=True), [("Write feedback note",f"feedback_note:{prefix}:{job_id}")],
            [("Back", back), ("Menu", "home")],
        ])
    if action == "check" and len(parts) == 2 and request_key and user_id:
        job_id, _ = InvestigationStore(control.db).request_editorial(positive(parts[1]), request_key)
        return investigation_page(control, f"progress:{job_id}")
    if match := re.fullmatch(r"quick_edit:(hookier|shorter):(\d+):((?:telegram_)?(?:fa|en)):([a-f0-9]{16})", data):
        if not operator() or not user_id:
            raise ValueError
        preset, job_s, field_name, token_s = match.groups()
        number = draft_requests.submit(control.db, user_id, f"edit:{job_s}:{field_name}:{token_s}", QUICK_REWRITES[preset])
        return request_page(control, user_id, number, "view")
    if match := re.fullmatch(r"monid_promote:(\d{1,18})", data):
        if not operator() or not user_id:
            raise ValueError
        row = MonidDiscovery(control.db).get(positive(match[1]))
        url = row["project_url"] or row["url"]
        return submit_quick_idea(control, user_id, f"{row['title']}\n{url}")
    if action == "candidate" and len(parts) == 3 and parts[1] == "skip":
        if not operator() or user_id is None:
            raise ValueError
        EditorialStore(control.db).review_candidate(positive(parts[2]), user_id, "not_interesting")
        return shortlist_page(control, user_id=user_id)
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
    if data.startswith("limit:"):
        return edit_limit(control, data)
    if data == "fixed_limits":
        return tr("Scheduled limits\n\nReview every 30 minutes · up to 20 minutes per run\nEditorial · up to 4 batches of 12 items\nResearch · up to 8 attempts per run\nWriting · up to 2 batches of 3 items\nAutomatic documentation checks · up to 8 per run\n\nStops early when work, time or allowance runs out. Daily limits and included provider allowance also apply. Source polling intervals are under Sources."), keyboard([
            [("Sources", "social_sources"), ("Daily limits", "daily_limits")]])
    if data == "daily_limits":
        return daily_limits_page(control)
    if data in ("daily:today", "daily:yesterday"):
        day = datetime.now(UTC).date() - timedelta(days=data.endswith("yesterday"))
        daily = Operations(control.db).daily(day)
        editorial, research = daily["editorial_usage"], daily["research_usage"]
        failures = sum(sum(daily[key].values()) for key in ("editorial_call_errors", "research_attempt_errors", "research_step_errors"))
        delivered = daily["recommendation_delivery"]
        return (tr("Daily stats · {0} UTC\nTelegram posts {1} · Feed entries {2} · Admitted {3}\nPrefiltered {4} · Editorial discards {5}\nInvestigations completed {6} · Native searches {7}\nRecommendations sent {8} · Unconfirmed {9} · Feedback {10}\nEditorial {11} calls · {12}/{13} reported input/output tokens\nResearch {14} AI calls · {15}/{16} reported input/output tokens\nShared Codex reservations {17}\nPublic requests {18} · AI/research failure events {19} · Collection errors {20}",
            day.isoformat(),
            daily['collected_posts'],
            daily['feed_items_collected'],
            daily['admitted'],
            daily['prefiltered'],
            daily['editorial_actions'].get('discard', 0),
            daily['investigations_completed'],
            daily['native_search_events'],
            delivered.get('sent', 0),
            delivered.get('uncertain', 0),
            sum(daily['feedback'].values()),
            editorial['calls'],
            editorial['input_tokens'],
            editorial['output_tokens'],
            research['calls'],
            research['input_tokens'],
            research['output_tokens'],
            daily['shared_codex_calls'],
            daily['public_requests'],
            failures,
            daily['collection_error_events']),
                keyboard([[(("Yesterday", "daily:yesterday") if data == "daily:today" else ("Today", "daily:today"))],
                          [("Daily limits", "daily_limits"), ("📊 Statistics", "statistics")],
                          [("Menu","home")]]))
    if action == "recommendations" and data in ("recommendations", "recommendations:on", "recommendations:off"):
        if user_id is None:
            raise ValueError
        notices = Recommendations(control.db)
        if role_context.get() != "owner":
            team = Team(control.db)
            if len(parts) == 2:
                control.register_user(user_id)
                team.subscribe(user_id, parts[1] == "on")
            enabled = team.subscribed(user_id)
            return tr("Recommendation alerts are {0}.", tr("on" if enabled else "off")), keyboard([
                [("Turn off", "recommendations:off") if enabled else ("Turn on", "recommendations:on")], [("Menu", "home")]])
        if len(parts) == 2:
            notices.subscribe(user_id, parts[1] == "on")
        enabled = notices.subscribed(user_id)
        counts = notices.counts(user_id)
        return (tr("Recommendation alerts are {0}.\nSent {1} · Pending {2} · Unconfirmed {3}",
            tr('on' if enabled else 'off'),
            counts.get('sent', 0),
            counts.get('pending', 0),
            counts.get('uncertain', 0)),
                keyboard([[("Turn off", "recommendations:off") if enabled else ("Turn on", "recommendations:on")],
                          [("Menu", "home")]]))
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
        return tr("Investigation #{0} {1}.", new_job, tr('queued' if created else 'already requested')), keyboard([[('Investigations', 'investigations')]])
    if action == "investigation" and len(parts) == 3 and parts[1] == "retry":
        job_id = positive(parts[2])
        if not InvestigationStore(control.db).retry(job_id):
            raise ScoutError(tr("This investigation is no longer failed."))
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
            raise ScoutError(tr("Codex is not held for a usage limit."))
        return (tr("Resume Codex after a usage limit hold? Verify the provider allowance has reset first."),
                keyboard([[("Resume Codex", f"editorial:resume_limit:{generation}"), ("Cancel", "editorial:usage")]]))
    if action == "editorial" and len(parts) == 3 and parts[1] == "resume_limit":
        generation = 0 if parts[2] == "0" else positive(parts[2])
        if not EditorialStore(control.db).resume_limit("codex", generation):
            raise ScoutError(tr("This limit hold has changed. Open Usage again."))
        return editorial_page(control, "usage")
    if action == "editorial" and len(parts) == 3 and parts[1] == "toggle" and parts[2] in ("0", "1"):
        EditorialStore(control.db).set_enabled(parts[2] == "1")
        return editorial_page(control)
    if action == "editorial" and len(parts) == 3 and parts[1] == "retry":
        job_id = positive(parts[2])
        if not EditorialStore(control.db).retry(job_id):
            raise ScoutError(tr("This job is no longer failed."))
        return editorial_page(control, "failed")
    if data in ("posts", "health", "jobs", "backfill"):
        return render_page(data, control)
    if action in ("joined", "sources") and len(parts) == 2:
        return source_list(control, action, positive(parts[1], 100_000) if parts[1] != "0" else 0)
    if action == "setting" and len(parts) == 2 and parts[1] in SETTING_ACTIONS:
        control.set_setting(*SETTING_ACTIONS[parts[1]])
        return navigation(control, "collection" if parts[1] in {"resume", "pause"} else "alerts")
    if action in ("add", "source", "confirm", "help") and len(parts) == 2:
        channel_id = positive(parts[1])
        if action == "add" and not control.select_joined(channel_id):
            raise ScoutError(tr("This channel is already selected or unavailable. Wait for a fresh list from the collector."))
        if action == "confirm":
            if control.source(channel_id) is None:
                raise ScoutError(tr("This source is no longer configured."))
            return tr("Remove this source from collection?"), keyboard([
                [("Remove source", f"act:{channel_id}:remove"), ("Cancel", f"source:{channel_id}")],
            ])
        if action == "help":
            return backfill_page(control,"tg",channel_id)
        return source_detail(control, channel_id)
    if action == "act" and len(parts) == 3 and parts[2] in SOURCE_ACTIONS:
        channel_id = positive(parts[1])
        if not control.change_source(channel_id, parts[2]):
            raise ScoutError(tr("This source is no longer configured."))
        return source_list(control, "sources", 0) if parts[2] == "remove" else source_detail(control, channel_id)
    raise ValueError


async def update_commands(message):
    """Keep Telegram's command picker local to this reviewer's private chat."""
    shortcuts = (
        ("menu", "Menu"), ("shortlist", "⭐ Shortlist"), ("posts", "✍️ Ready posts"), ("x_leads", "🔎 X leads"),
        ("reports", "Reports"), ("settings", "Settings"), ("my_id", "My Telegram ID"),
        ("language", "Language · فارسی"), ("help", "Help"),
    )
    if role_context.get() in {"owner", "admin"}:
        shortcuts += (("inbox", "📥 Inbox"), ("sources", "Sources"), ("stats", "📊 Statistics"))
    try:
        await message.bot.set_my_commands(
            commands=[BotCommand(command=key, description=tr(label)) for key, label in shortcuts],
            scope=BotCommandScopeChat(chat_id=message.chat.id),
            request_timeout=4,
        )
    except (TelegramAPIError, OSError, TimeoutError):
        # Inline controls remain usable if Telegram throttles command updates.
        return


def make_dispatcher(control, bot_id: int, allowed: frozenset[int]):
    dp = Dispatcher()

    team = Team(control.db)
    team.initialize()

    @dp.update.outer_middleware()
    async def with_language(handler, update, data):
        sender = data.get("event_from_user")
        role = team.role(sender.id, allowed) if sender else None
        token = role_context.set(role)
        owner_token = owner_context.set(allowed)
        try:
            with language_context(control, sender.id if role else None):
                message = update.message
                if message and role != "owner":
                    if message.forward_origin:
                        return
                    command = (message.text or "").strip().split(maxsplit=1)[0].split("@")[0] if (message.text or "").strip() else ""
                    if command == "/my_id" and sender and authorized_private(sender.id, message.chat.type, message.chat.id, {sender.id}):
                        return await handler(update, data)
                    if not role or not sender or not authorized_private(sender.id, message.chat.type, message.chat.id, {sender.id}):
                        return
                    if command == "/team_add" or (role == "editor" and command.startswith("/") and command not in {
                        "/start", "/menu", "/help", "/language", "/reports", "/settings", "/posts",
                        "/shortlist", "/x_leads", "/candidate", "/x_draft", "/x_edit", "/x_preview",
                        "/candidate_feedback", "/investigation_feedback",
                    }):
                        await message.answer(tr("This action requires owner access."))
                        return
                    parts = (message.text or "").split()
                    if command in {"/candidate", "/candidate_feedback", "/investigation_feedback", "/investigate", "/investigation_url", "/revise"} and len(parts) >= 2:
                        try:
                            deeper = command == "/investigate" and parts[1].lower() == "deeper" and len(parts) == 3
                            kind = "report" if command in {"/investigation_feedback", "/investigation_url", "/revise"} or deeper else "candidate"
                            if not team.eligible(kind, positive(parts[2] if deeper else parts[1])):
                                raise ValueError
                            if role == "editor" and len(parts) >= 3 and parts[2] in {"approve", "reject"}:
                                raise ValueError
                        except ValueError:
                            await message.answer(tr("This item is restricted."))
                            return
                return await handler(update, data)
        finally:
            owner_context.reset(owner_token)
            role_context.reset(token)

    def allowed_message(message, user_id):
        return role_context.get() is not None and authorized_private(user_id, message.chat.type, message.chat.id, {user_id})

    @dp.message(Command("revise"))
    async def revise(message: Message):
        if not operator() or not allowed_message(message, message.from_user.id) or message.forward_origin:
            return
        match = re.fullmatch(r"/revise (\d{1,18}) ((?:telegram_)?(?:fa|en)) (.{1,400})", message.text.strip())
        if match and not re.search(r"https?://|@\w", match[3]):
            job = int(match[1])
            for row, _ in post_desk.ready_reports(control.db, message.from_user.id):
                if row["id"] == job and row["result"] and json.loads(row["result"]).get(match[2]):
                    field = match[2]
                    token = draft_requests.fingerprint(json.loads(row["result"]), field)
                    try:
                        number = draft_requests.submit(control.db, message.from_user.id,
                            f"edit:{job}:{field}:{token}", match[3])
                        body, buttons = request_page(control, message.from_user.id, number, "view")
                    except (ScoutError, ValueError):
                        body, buttons = tr("Open a fresh preview."), None
                    await message.answer(body, reply_markup=buttons, protect_content=True)
                    return
        await message.answer(tr("Open a fresh preview."))

    @dp.message(Command("my_id"))
    async def my_id(message: Message):
        if message.from_user and authorized_private(message.from_user.id, message.chat.type, message.chat.id, {message.from_user.id}):
            await message.answer(str(message.from_user.id))

    @dp.message(Command("team_add"))
    async def team_add(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id) or role_context.get() != "owner" or message.forward_origin:
            return
        try:
            _, user, role = message.text.split()
            team.change(positive(user), role, allowed)
            body, buttons = team_page(control)
        except ValueError:
            body, buttons = tr("Use /team_add USER_ID admin|editor."), None
        await message.answer(body, reply_markup=buttons, protect_content=True)

    @dp.message(Command("shortlist"))
    async def shortlist(message: Message):
        if message.from_user and allowed_message(message, message.from_user.id):
            body, buttons = shortlist_page(control, user_id=message.from_user.id)
            await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))

    @dp.message(Command("x_draft", "x_edit", "x_preview"))
    async def x_draft(message: Message):
        if not message.from_user or message.forward_origin or not allowed_message(message, message.from_user.id):
            return
        user_id = message.from_user.id
        cmd, _, args = (message.text or "").partition(" ")
        cmd = cmd.split("@", 1)[0]
        buttons = None
        try:
            drafts = Drafts(control.db)
            if cmd == "/x_draft":
                row = drafts.save(user_id, args)
            elif cmd == "/x_edit":
                draft, _, exact_text = args.partition(" ")
                if inbox.linked_preview(control.db, user_id, positive(draft)):
                    raise ScoutError("Edit this draft in Ready posts.")
                row = drafts.save(user_id, exact_text, positive(draft))
            else:
                row = drafts.get(user_id, positive(args))
            linked = inbox.linked_preview(control.db, user_id, row["id"])
            if linked:
                inbox.check_x_preview(control.db, user_id, row["id"])
            body, buttons = x_draft_page(row, linked=linked)
        except ValueError:
            body = tr("Use /x_draft TEXT, /x_edit ID TEXT or /x_preview ID.")
        except ScoutError as error:
            body = translated_error(error)
        await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))

    @dp.message(CommandStart())
    @dp.message(Command("menu"))
    async def menu(message: Message):
        if message.from_user and allowed_message(message, message.from_user.id):
            control.register_user(message.from_user.id)
            body, buttons = home(control)
            await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))
            await update_commands(message)

    @dp.message(Command("help", "language", "reports", "settings", "sources", "posts", "inbox","stats"))
    async def shortcut(message: Message):
        if message.from_user and allowed_message(message, message.from_user.id):
            command = message.text.split()[0].split("@")[0][1:]
            await open_shortcut(message, command)

    async def open_shortcut(message, text):
        destinations = {
            "home": ("menu", "home", "start", "منو", "خانه", "شروع", "سلام", "hi", "hello"),
            "inbox": ("inbox", "صندوق", "صندوق ورودی"),
            "desk": ("posts", "ready", "drafts", "پست", "پست ها", "پستهای آماده", "پست های آماده", "پست آماده"),
            "ready:News": ("news", "اخبار", "خبر", "خبرها"),
            "x2tg": ("x2tg", "تبدیل", "ایکس به تلگرام"),
            "guide": ("help", "راهنما", "کمک"),
            "language": ("language", "زبان", "فارسی", "english"),
            "settings": ("settings", "تنظیمات"),
            "social_sources": ("sources", "منابع"),
            "shortlist": ("shortlist", "ideas", "ایده", "ایده ها", "پیشنهادها"),
            "reports_home": ("reports", "گزارش", "گزارش ها"),
            "statistics": ("stats","statistics","آمار","نمای کلی"),
            "project_backlog:pending:0": ("backlog","discovery","صف کشف","سرنخ های بررسی نشده"),
            "x_leads": ("x", "leads", "سرنخ ها", "سرنخ", "ایکس"),
            "add_idea": ("add", "ایده جدید", "افزودن ایده"),
        }
        key = " ".join(text.casefold().replace("\u200c", " ").replace("ي", "ی").replace("ك", "ک").split())
        action = next((name for name, words in destinations.items() if key in words), None)
        if action == "x_leads":
            body, buttons = x_leads_page(control)
        elif match := re.fullmatch(r"(idea|candidate|report|ایده|گزارش) #?([0-9۰-۹٠-٩]{1,19})", key):
            try:
                job_id = positive(match[2])
                if match[1] in {"report", "گزارش"}:
                    body, buttons = investigation_page(control, f"report:{job_id}")
                else:
                    body, buttons = candidate_page(control, job_id)
            except (ScoutError, ValueError):
                body, buttons = tr("No matching idea or report. Check the number."), keyboard([[("Menu", "home")]])
        elif action and permitted(role_context.get(), action):
            body, buttons = callback_view(control, action, user_id=message.from_user.id)
        else:
            body, buttons = home(control)
            body = tr("I didn’t recognize that. Choose a button or type help.")
        await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))

    @dp.message(Command("limits"))
    async def daily_limits_command(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id) or message.forward_origin:
            return
        parts = (message.text or "").split()
        try:
            if len(parts) == 3 and parts[1] in DAILY_LIMIT_FIELDS:
                value = 0 if parts[2].lower() in {"0", "off"} else positive(parts[2], 10_000)
                Operations(control.db).configure(**{DAILY_LIMIT_FIELDS[parts[1]]: value})
            elif len(parts) != 1:
                raise ValueError
            body, buttons = daily_limits_page(control)
        except ValueError:
            body, buttons = tr(DAILY_LIMIT_HELP) + tr(" Choose a value from 1 to 10,000."), None
        await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))

    @dp.message(Command("backfill"))
    async def backfill_command(message: Message, event_update: Update):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        control.register_user(message.from_user.id)
        try:
            args = parse_backfill(message.text or "")
            job_id, created = control.queue_backfill(*args, f"{bot_id}:{event_update.update_id}")
            body = tr("Backfill #{0} {1}.", job_id, tr('queued' if created else 'already requested'))
        except (ValueError, ScoutError) as error:
            body = translated_error(error)
        await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("source_add", "x_interval", "x_allocate"))
    async def social_source_command(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        parts = (message.text or "").split()
        command = parts[0].split("@", 1)[0] if parts else ""
        buttons = None
        try:
            if message.forward_origin:
                raise ValueError
            if command == "/source_add" and len(parts) == 3 and parts[1].lower() == "telegram":
                body, buttons = source_detail(control, control.select_joined_handle(parts[2]))
            elif command == "/source_add" and len(parts) in (3, 4) and parts[1].lower() == "x":
                sources = XSources(control.db)
                source_id = sources.add(parts[2], positive(parts[3]) if len(parts) == 4 else DEFAULT_X_INTERVAL)
                body, buttons = x_source_detail(sources, source_id)
            elif command == "/x_interval" and len(parts) == 3:
                sources = XSources(control.db)
                source_id = positive(parts[1])
                sources.set_interval(source_id, positive(parts[2]))
                body, buttons = x_source_detail(sources, source_id)
            elif command == "/x_allocate" and len(parts) == 3:
                source_id = positive(parts[1])
                XQuota(control.db).allocate(source_id, None if parts[2] == "off" else parts[2])
                body, buttons = x_source_detail(XSources(control.db), source_id)
            else:
                raise ValueError
        except ValueError:
            body = {
                "/x_interval": tr("Use /x_interval X_SOURCE_ID SECONDS."),
                "/x_allocate": tr("Use /x_allocate X_SOURCE_ID LABEL or off."),
            }.get(command, tr(SOCIAL_SOURCE_HELP))
        except ScoutError as error:
            body = translated_error(error)
        await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))

    @dp.message(Command("feed_add", "feed_backfill"))
    async def feed_command(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        parts = (message.text or "").split()
        buttons = None
        try:
            if message.forward_origin:
                raise ValueError
            feeds = FeedStore(control.db)
            if parts[0].split("@", 1)[0] == "/feed_add" and len(parts) in {2, 3}:
                source_id = feeds.add(parts[1], positive(parts[2]) if len(parts) == 3 else 1800)
            elif parts[0].split("@", 1)[0] == "/feed_backfill":
                source_id, limit, since, until = parse_backfill(message.text or "")
                feeds.backfill(source_id, limit, datetime.fromisoformat(since).timestamp() if since else None,
                               datetime.fromisoformat(until).timestamp() if until else None)
            else:
                raise ValueError
            body, buttons = feeds_view(control, "feed", source_id)
        except (ScoutError, ValueError) as error:
            body = translated_error(error) if isinstance(error, ScoutError) else (
                tr("Use /feed_add HTTPS_URL [SECONDS] or /feed_backfill FEED_ID LIMIT [SINCE|-] [UNTIL|-]."))
        await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))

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
            body = tr("Investigation #{0} {1}.", job_id, tr('queued' if created else 'already requested'))
        except ValueError:
            body = tr("Use /investigate EDITORIAL_ID or /investigate deeper JOB_ID.")
        except ScoutError as error:
            body = clean_text(translated_error(error), 300)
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
                body = tr("Candidate decision saved.")
            else:
                body = tr(CANDIDATE_HELP)
        except (ScoutError, ValueError) as error:
            body = clean_text(translated_error(error), 300) if isinstance(error, ScoutError) else (
                tr("Use /candidate_feedback JOB_ID ") + "|".join(FEEDBACK_LABELS) + tr(" [TEXT].")
                if command == "/candidate_feedback" else tr(CANDIDATE_HELP))
        await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))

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
            body = tr("Investigation decision saved.")
        except ValueError:
            body = tr("Use /investigation_feedback JOB_ID ") + "|".join(FEEDBACK_LABELS) + tr(" [TEXT].")
        except ScoutError as error:
            body = clean_text(translated_error(error), 300)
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
            body = tr("Investigation #{0} {1}.",
                job_id,
                tr('queued with the reviewed URL' if created else 'already requested'))
        except ValueError:
            body = tr("Use /investigation_url JOB_ID public|official|independent HTTPS_URL for a permitted public document.")
        except ScoutError as error:
            body = clean_text(translated_error(error), 300)
        await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("rules_set"))
    async def rules_set_command(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        control.register_user(message.from_user.id)
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) != 3 or parts[1] not in ("priorities", "depriorities"):
            body = (tr(RULE_HELP) + ", ".join(RULE_PRESETS))
        else:
            try:
                presets = tuple(dict.fromkeys(value.strip() for value in parts[2].split(",")))
                criteria = " ".join(RULE_PRESETS[value] for value in presets)
                version = EditorialStore(control.db).update_rule(parts[1], criteria)
                body = tr("Rule updated · v{0}.", version)
            except KeyError:
                body = (tr(RULE_HELP) + ", ".join(RULE_PRESETS))
            except ScoutError as error:
                body = clean_text(translated_error(error), 200)
        await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(Command("x_leads"))
    async def x_leads(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        body, buttons = x_leads_page(control)
        await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True,
                             **typography(body, buttons))

    async def handle_x2tg_submission(message: Message, owner: int, *, raw_text: str,
                                     media_kind=None, media_file_id=None):
        with control.db:
            control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
        await message.answer(tr("⏳ Expanding your X post for @TheMissAI..."), link_preview_options=NO_PREVIEW, protect_content=True)
        try:
            if media_kind:
                x_url = None
                x_text = (raw_text or "").strip()
                source_url = x_to_telegram._extract_source_url(x_text)
                media_bytes, media_ext = None, None
            else:
                fetched = await x_to_telegram.fetch_x_post(raw_text)
                x_url = fetched["x_url"]
                x_text = fetched["x_text"]
                source_url = fetched["source_url"]
                media_kind = fetched["media_kind"]
                media_bytes = fetched["media_bytes"]
                media_ext = fetched["media_ext"]
            tg_fa = await x_to_telegram.expand_with_codex(control.db, x_text, source_url, media_kind=media_kind)
            draft_id = x_to_telegram.save_draft(
                control.db, owner,
                x_text=x_text, telegram_fa=tg_fa, x_url=x_url, source_url=source_url,
                media_kind=media_kind, media_file_id=media_file_id,
                media_bytes=media_bytes, media_ext=media_ext,
            )
            row = x_to_telegram.get_draft(control.db, owner, draft_id)
            await send_x2tg_preview(message, row, db=control.db)
        except (ScoutError, ValueError) as error:
            body = translated_error(error) if isinstance(error, ScoutError) else tr("Check the value and reply again.")
            await message.answer(body, reply_markup=keyboard([[("🔁 X → Telegram", "x2tg"), ("Menu", "home")]]),
                                 link_preview_options=NO_PREVIEW, protect_content=True)

    @dp.message(F.photo | F.video)
    async def handle_x2tg_media(message: Message):
        if not message.from_user or not allowed_message(message, message.from_user.id):
            return
        owner = message.from_user.id
        parent = message.reply_to_message
        reply_hit = (parent and parent.from_user and parent.from_user.id == bot_id
                     and bot_strategy.reply_field(control.db, owner, parent.message_id))
        active = bot_strategy.active_field(control.db, owner)
        field = reply_hit or active
        if not field or not permitted(role_context.get(), "input:" + field):
            return
        if message.photo:
            media_kind, file_id = "photo", message.photo[-1].file_id
        else:
            media_kind, file_id = "video", message.video.file_id
        if match := re.fullmatch(r"ready_ref_img:(\d+):(en|fa)", field):
            if not message.photo:
                await message.answer(tr("Please send a photo (logo or screenshot), not a video."),
                                     link_preview_options=NO_PREVIEW, protect_content=True)
                return
            with control.db:
                control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
            await message.answer(tr("🎨 Generating a Miss AI cover image with your reference (takes ~20–40s)..."),
                                 link_preview_options=NO_PREVIEW, protect_content=True)
            try:
                job_num, locale = positive(match[1]), match[2]
                ref_img = await download_telegram_photo(message.bot, file_id)
                if not ref_img:
                    raise ScoutError(tr("Could not read that reference image. Send a standard PNG or JPG photo."))
                img_bytes, ext = await post_images.generate_with_reference(
                    control.db, owner, job_num, ref_img[0], ref_img[1],
                    extra_note=(message.caption or "").strip(),
                )
                await message.answer_photo(
                    BufferedInputFile(img_bytes, filename=f"miss-ai-{job_num}.{ext}"),
                    caption=tr("🎨 Cover ready · Report #{0}", job_num),
                    reply_markup=keyboard([
                        [("Preview publication", f"previewtg:{job_num}:{locale}"),
                         ("🎨 Post image", f"image_page:{job_num}:{locale}")],
                        [("✍️ Back to post", f"posts:Telegram:{job_num}:{locale}"), ("Menu", "home")],
                    ]),
                    protect_content=True,
                )
            except (ScoutError, ValueError) as error:
                body = translated_error(error) if isinstance(error, ScoutError) else tr("Image generation did not return a valid image. Try again.")
                await message.answer(body, reply_markup=keyboard([[("✍️ Ready posts", "desk"), ("Menu", "home")]]),
                                     link_preview_options=NO_PREVIEW, protect_content=True)
            return
        if match := re.fullmatch(r"x2tg_ref_img:(\d+)", field):
            if not message.photo:
                await message.answer(tr("Please send a photo (logo or screenshot), not a video."),
                                     link_preview_options=NO_PREVIEW, protect_content=True)
                return
            with control.db:
                control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
            await message.answer(tr("🎨 Generating a Miss AI cover image with your reference (takes ~20–40s)..."),
                                 link_preview_options=NO_PREVIEW, protect_content=True)
            try:
                draft_id = positive(match[1])
                row = x_to_telegram.get_draft(control.db, owner, draft_id)
                ref_img = await download_telegram_photo(message.bot, file_id)
                if not ref_img:
                    raise ScoutError(tr("Could not read that reference image. Send a standard PNG or JPG photo."))
                img_bytes, ext = await x_to_telegram.generate_cover_image(
                    control.db, row["x_text"], row["telegram_fa"], row["source_url"],
                    reference_image=ref_img, extra_note=(message.caption or "").strip(),
                )
                x_to_telegram.update_draft_media(
                    control.db, owner, draft_id,
                    media_kind="photo", media_file_id=None, media_bytes=img_bytes, media_ext=ext,
                )
                updated = x_to_telegram.get_draft(control.db, owner, draft_id)
                await send_x2tg_preview(message, updated, db=control.db)
            except (ScoutError, ValueError) as error:
                body = translated_error(error) if isinstance(error, ScoutError) else tr("Image generation did not return a valid image. Try again.")
                await message.answer(body, reply_markup=keyboard([[("🔁 X → Telegram", "x2tg"), ("Menu", "home")]]),
                                     link_preview_options=NO_PREVIEW, protect_content=True)
            return
        if match := re.fullmatch(r"x2tg_media:(\d+)", field):
            try:
                draft_id = positive(match[1])
                x_to_telegram.update_draft_media(control.db, owner, draft_id, media_kind=media_kind, media_file_id=file_id)
                with control.db:
                    control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
                row = x_to_telegram.get_draft(control.db, owner, draft_id)
                await send_x2tg_preview(message, row, db=control.db)
            except (ScoutError, ValueError) as error:
                body = translated_error(error) if isinstance(error, ScoutError) else tr("Check the value and reply again.")
                await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)
            return
        if field == "x2tg":
            await handle_x2tg_submission(message, owner, raw_text=(message.caption or "").strip(),
                                         media_kind=media_kind, media_file_id=file_id)

    @dp.message(F.text)
    async def pick_x_lead(message: Message, event_update: Update):
        if not message.from_user or message.forward_origin or not allowed_message(message, message.from_user.id):
            return
        parent = message.reply_to_message
        owner = message.from_user.id
        reply_hit = (parent and parent.from_user and parent.from_user.id == bot_id
                     and bot_strategy.reply_field(control.db, owner, parent.message_id))
        active_prompt = bot_strategy.active_field(control.db, owner)
        active_x2tg = (not reply_hit and active_prompt
                       and (active_prompt in {"x2tg", "quick_idea", "sched_slots_custom"}
                            or active_prompt.startswith(("x2tg_revise:", "x2tg_edit:", "x2tg_link:", "edit:", "ask:", "manual:", "follow:")))
                       and (message.text or "").strip().casefold() not in {"menu", "منو", "cancel", "انصراف"})
        field = reply_hit or (active_prompt if active_x2tg else None)
        if field and permitted(role_context.get(), "input:" + field):
            if field == "x2tg":
                await handle_x2tg_submission(message, owner, raw_text=message.text.strip())
                return
            if match := re.fullmatch(r"x2tg_revise:(\d+)", field):
                with control.db:
                    control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
                await message.answer(tr("⏳ Applying your changes with Codex..."), link_preview_options=NO_PREVIEW, protect_content=True)
                try:
                    draft_id = positive(match[1])
                    row = x_to_telegram.get_draft(control.db, owner, draft_id)
                    revised = await x_to_telegram.revise_with_codex(
                        control.db, row["x_text"], row["telegram_fa"], message.text.strip(),
                        row["source_url"], media_kind=row["media_kind"],
                    )
                    x_to_telegram.update_draft_text(control.db, owner, draft_id, revised)
                    updated = x_to_telegram.get_draft(control.db, owner, draft_id)
                    await send_x2tg_preview(message, updated, db=control.db)
                except (ScoutError, ValueError) as error:
                    body = translated_error(error) if isinstance(error, ScoutError) else tr("Check the value and reply again.")
                    await message.answer(body, reply_markup=keyboard([[("🔁 X → Telegram", "x2tg"), ("Menu", "home")]]),
                                         link_preview_options=NO_PREVIEW, protect_content=True)
                return
            if match := re.fullmatch(r"x2tg_link:(\d+)", field):
                try:
                    draft_id = positive(match[1])
                    x_to_telegram.update_draft_source_url(control.db, owner, draft_id, message.text.strip())
                    with control.db:
                        control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
                    updated = x_to_telegram.get_draft(control.db, owner, draft_id)
                    await send_x2tg_preview(message, updated, db=control.db)
                except (ScoutError, ValueError) as error:
                    body = translated_error(error) if isinstance(error, ScoutError) else tr("Use a valid HTTPS website or GitHub repository URL.")
                    await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)
                return
            if match := re.fullmatch(r"x2tg_edit:(\d+)", field):
                try:
                    draft_id = positive(match[1])
                    row = x_to_telegram.get_draft(control.db, owner, draft_id)
                    value = message.text.strip()
                    max_len = 920 if row["media_kind"] else 1800
                    if not post_desk.valid_text(value, max_len, True) or not post_desk.rtl_lines_ok(value):
                        raise ScoutError(tr("Generated Telegram draft failed length or Persian RTL checks. Try again."))
                    x_to_telegram.update_draft_text(control.db, owner, draft_id, value)
                    with control.db:
                        control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
                    updated = x_to_telegram.get_draft(control.db, owner, draft_id)
                    await send_x2tg_preview(message, updated, db=control.db)
                except (ScoutError, ValueError) as error:
                    body = translated_error(error) if isinstance(error, ScoutError) else tr("Check the value and reply again.")
                    await message.answer(body, link_preview_options=NO_PREVIEW, protect_content=True)
                return
            try:
                if role_context.get() != "owner" and (subject := target("input:" + field)) and not team.eligible(*subject):
                    raise ScoutError(tr("This item is restricted."))
                value = message.text.strip()
                if field == "search":
                    body, buttons = search_reports(control.db, value)
                elif field == "sched_slots_custom":
                    scheduled_posts.set_slots(control.db, scheduled_posts.parse_slots_text(value))
                    body, buttons = scheduled_slots_page(control)
                elif field == "published_link":
                    publication_history.record_link(control.db,owner,value)
                    body,buttons = published_page(control,owner,0)
                elif draft_requests.REQUEST.fullmatch(field) or draft_requests.FOLLOW_UP.fullmatch(field):
                    number = draft_requests.submit(control.db, owner, field, value)
                    with control.db:
                        control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
                    if not field.startswith("manual:"):
                        await message.answer(tr("⏳ Applying your changes with Codex..."),
                                             link_preview_options=NO_PREVIEW, protect_content=True)
                        await draft_requests.run_now(control.db, owner, number)
                    body, buttons = request_page(control, owner, number, "view")
                elif field == "add_x":
                    sources = XSources(control.db)
                    body, buttons = x_source_detail(sources, sources.add(value))
                elif field == "add_feed":
                    number = FeedStore(control.db).add(value)
                    body, buttons = feeds_view(control, "feed", number)
                elif result := menu_reply(control,owner,field,value,f"bot:{bot_id}:update:{event_update.update_id}"):
                    body,buttons = result
                else:
                    number = strategy.propose(control.db, owner, field, value)
                    body, buttons = callback_view(control, f"strategy:view:{number}", user_id=owner)
                with control.db:
                    control.db.execute("DELETE FROM strategy_replies WHERE owner=?", (owner,))
            except (ScoutError, ValueError) as error:
                body = translated_error(error) if isinstance(error, ScoutError) else tr("Check the value and reply again.")
                buttons = None
            await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True)
            return
        if lead := pasted_lead(message.text):
            created = XDiscovery(control.db).pick(*lead)
            body = tr("X lead queued.") if created else tr("X lead already recorded.")
            if lead[1]:
                body += tr(" The project link can be reviewed without an X read.")
            await message.answer(body, reply_markup=keyboard([[("🔎 X leads", "x_leads"), ("Menu", "home")]]),
                                 link_preview_options=NO_PREVIEW, protect_content=True)
        elif re.fullmatch(r"\s*https://[^\s<>\"')]{6,1024}\s*", message.text or "") and permitted(role_context.get(), "input:quick_idea"):
            try:
                body, buttons = submit_quick_idea(control, owner, message.text)
            except (ScoutError, ValueError) as error:
                body, buttons = (translated_error(error) if isinstance(error, ScoutError) else tr("Check the value and reply again.")), None
            await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW, protect_content=True)
        else:
            await open_shortcut(message, message.text)

    @dp.callback_query()
    async def callback(query: CallbackQuery):
        message = query.message
        if (
            not isinstance(message, Message)
            or not allowed_message(message, query.from_user.id)
            or not message.from_user
            or message.from_user.id != bot_id
        ):
            await query.answer(tr("This menu is restricted."), show_alert=True)
            return
        try:
            data = query.data or ""
            role = role_context.get()
            if not permitted(role, data):
                raise ScoutError(tr("This action requires owner or admin access."))
            if role != "owner":
                subject = target(data)
                if subject and not team.eligible(*subject):
                    raise ScoutError(tr("This item is restricted."))
            if match := re.fullmatch(r"image_view:(\d+):(en|fa):([a-f0-9]{16})", data):
                image = post_images.image(control.db, query.from_user.id, positive(match[1]), match[3])
                await query.answer()
                await message.answer_photo(BufferedInputFile(image, filename=f"miss-ai-{match[1]}.{post_images.image_suffix(image)}"),
                                           caption=tr("AI-generated illustration · Report #{0}", positive(match[1])),
                                           protect_content=False)
                return
            if data.startswith("input:"):
                field = data.split(":", 1)[1]
                if field == "search":
                    prompt = tr("Reply with a title, keyword or report number.")
                elif field == "sched_slots_custom":
                    prompt = tr("Reply with 1 to 8 Tehran posting times in HH:MM format, e.g.:\n11:30 15:30 19:00 22:00")
                elif field == "x2tg":
                    prompt = tr("Send your X post right here:\n• Photo or video + X caption\n• X post text (+ optional tool link)\n• Or X post link (https://x.com/.../status/...)")
                elif match := re.fullmatch(r"x2tg_revise:(\d+)", field):
                    x_to_telegram.get_draft(control.db, query.from_user.id, positive(match[1]))
                    prompt = tr("What should change in this Telegram post? Reply with your instructions in Persian or English.")
                elif match := re.fullmatch(r"x2tg_edit:(\d+)", field):
                    x_to_telegram.get_draft(control.db, query.from_user.id, positive(match[1]))
                    prompt = tr("Reply with the complete replacement Persian text (without @TheMissAI or raw links).")
                elif match := re.fullmatch(r"x2tg_media:(\d+)", field):
                    x_to_telegram.get_draft(control.db, query.from_user.id, positive(match[1]))
                    prompt = tr("Send the photo or video you want to attach to this Telegram post.")
                elif match := re.fullmatch(r"ready_ref_img:(\d+):(en|fa)", field):
                    post_images.initialize(control.db)
                    post_images.context(control.db, query.from_user.id, positive(match[1]))
                    prompt = tr("Send the app logo or reference photo right here (you can also add a short caption with visual instructions).")
                elif match := re.fullmatch(r"x2tg_ref_img:(\d+)", field):
                    x_to_telegram.get_draft(control.db, query.from_user.id, positive(match[1]))
                    prompt = tr("Send the app logo or reference photo right here (you can also add a short caption with visual instructions).")
                elif match := re.fullmatch(r"x2tg_link:(\d+)", field):
                    x_to_telegram.get_draft(control.db, query.from_user.id, positive(match[1]))
                    prompt = tr("Send the official tool or source HTTPS link to attach to this Telegram post.")
                elif field == "published_link":
                    prompt = tr("Reply with a published post link from @TheMissAI on Telegram or @The_MissAI on X.")
                elif match := draft_requests.FOLLOW_UP.fullmatch(field):
                    draft_requests.follow_up_target(control.db, query.from_user.id, positive(match[2]))
                    prompt = tr("Reply with your follow-up question." if match[1] == "ask" else
                                "Describe the alternative version you want.")
                elif match := draft_requests.REQUEST.fullmatch(field):
                    draft_requests.context(control.db, query.from_user.id, positive(match[2]), match[3], match[4])
                    prompt = tr("What do you want to know about this post? Codex will use the draft and saved report."
                                if match[1] == "ask" else
                                "What should change? Reply with your instructions. You can review the revision before using it.")
                    if match[1] == "manual":
                        prompt = tr("Reply with the complete replacement text. Leave out links and credits. Scout adds them. No Codex call.")
                    prompt = f"#{match[2]} · {match[3]}\n" + prompt
                else:
                    prompt = menu_prompt(control,query.from_user.id,field) or bot_strategy.prompt(field)
                sent = await message.answer(prompt, reply_markup=ForceReply(), protect_content=True)
                bot_strategy.remember(control.db, query.from_user.id, sent.message_id, field)
                await query.answer()
                return
            if data == "channel_check" or data.startswith(("previewtg:", "sendtg:", "x2tg_pub:")):
                status, ready = await channel_posts.check_access(query.bot)
                if not ready and data != "channel_check":
                    raise ScoutError(status)
            if match := re.fullmatch(r"quick_edit:(hookier|shorter):(\d+):((?:telegram_)?(?:fa|en)):([a-f0-9]{16})", data):
                if not operator():
                    raise ValueError
                preset, job_s, field_name, token_s = match.groups()
                number = draft_requests.submit(control.db, query.from_user.id, f"edit:{job_s}:{field_name}:{token_s}", QUICK_REWRITES[preset])
                await query.answer(tr("⏳ Applying your changes with Codex..."))
                await message.answer(tr("⏳ Applying your changes with Codex..."),
                                     link_preview_options=NO_PREVIEW, protect_content=True)
                await draft_requests.run_now(control.db, query.from_user.id, number)
                body, buttons = request_page(control, query.from_user.id, number, "view")
                await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW,
                                     protect_content=True, **typography(body, buttons))
                return
            if match := re.fullmatch(r"quick_draft_tg:(\d+)", data):
                if not operator():
                    raise ValueError
                cand_id = positive(match[1])
                item = EditorialStore(control.db).candidate_review(cand_id)
                try:
                    payload = json.loads(item["text"])
                except (TypeError, ValueError):
                    payload = {}
                raw_summary = (payload.get("summary") or item["name"] or "").strip()
                raw_urls = [
                    s["url"] for s in (payload.get("sources") or [])
                    if isinstance(s, dict) and isinstance(s.get("url"), str)
                ]
                if isinstance(payload.get("discovery_url"), str):
                    raw_urls.insert(0, payload["discovery_url"])
                source_url = x_to_telegram._extract_source_url(raw_summary, raw_urls)
                await query.answer(tr("⏳ Drafting your Telegram post with Codex (~15s)..."))
                await message.answer(tr("⏳ Drafting your Telegram post with Codex (~15s)..."),
                                     link_preview_options=NO_PREVIEW, protect_content=True)
                try:
                    tg_fa = await x_to_telegram.expand_with_codex(control.db, raw_summary, source_url)
                    draft_id = x_to_telegram.save_draft(
                        control.db, query.from_user.id,
                        x_text=raw_summary, telegram_fa=tg_fa, source_url=source_url,
                    )
                    draft_row = x_to_telegram.get_draft(control.db, query.from_user.id, draft_id)
                    await send_x2tg_preview(message, draft_row, db=control.db)
                except (ScoutError, ValueError) as error:
                    body = translated_error(error) if isinstance(error, ScoutError) else tr("Check the value and reply again.")
                    await message.answer(body, reply_markup=keyboard([[("🔥 Picks", "shortlist"), ("Menu", "home")]]),
                                         link_preview_options=NO_PREVIEW, protect_content=True)
                return
            if match := re.fullmatch(r"sched_now:(\d+)", data):
                if not operator():
                    raise ValueError
                outcome = await scheduled_posts.publish_one(query.bot, control.db, allowed, force_id=positive(match[1]))
                if not outcome:
                    raise ScoutError(tr("This scheduled post is no longer pending."))
                _, ok, detail, title = outcome
                body = (tr("✅ Published to @TheMissAI") + "\n" + detail) if ok else (tr("⚠️ Scheduled publish failed") + f"\n{title}\n{detail}")
                await message.answer(
                    body,
                    reply_markup=keyboard([[("📅 Scheduled queue", "sched_list"), ("Menu", "home")]]),
                    link_preview_options=NO_PREVIEW,
                )
                await query.answer()
                return
            if match := re.fullmatch(r"x2tg_view:(\d+)", data):
                row = x_to_telegram.get_draft(control.db, query.from_user.id, positive(match[1]))
                await send_x2tg_preview(message, row, db=control.db)
                await query.answer()
                return
            if match := re.fullmatch(r"x2tg_pub:(\d+):(src|nosrc)", data):
                draft_id = positive(match[1])
                include_src = match[2] == "src"
                url = await x_to_telegram.publish_draft(
                    query.bot, control.db, query.from_user.id, draft_id,
                    include_source=include_src,
                    authorize=lambda: team.role(query.from_user.id, allowed) in {"owner", "admin"},
                )
                await message.answer(
                    tr("✅ Published to @TheMissAI") + "\n" + url,
                    reply_markup=keyboard([[("🔁 X → Telegram", "x2tg"), ("Menu", "home")]]),
                    link_preview_options=NO_PREVIEW,
                )
                await query.answer()
                return
            if match := re.fullmatch(r"x2tg_img:(\d+)", data):
                draft_id = positive(match[1])
                row = x_to_telegram.get_draft(control.db, query.from_user.id, draft_id)
                await query.answer(tr("🎨 Generating cover image..."))
                await message.answer(tr("🎨 Generating a Miss AI cover image (takes ~20–40s)..."),
                                     link_preview_options=NO_PREVIEW, protect_content=True)
                try:
                    ref_img = None
                    if row["media_kind"] == "photo":
                        if row["media_bytes"]:
                            ext_guess = post_images.image_suffix(row["media_bytes"]) or row["media_ext"] or "jpg"
                            if len(row["media_bytes"]) <= post_images.MAX_IMAGE:
                                ref_img = (row["media_bytes"], ext_guess)
                        elif row["media_file_id"]:
                            ref_img = await download_telegram_photo(query.bot, row["media_file_id"])
                    img_bytes, ext = await x_to_telegram.generate_cover_image(
                        control.db, row["x_text"], row["telegram_fa"], row["source_url"],
                        reference_image=ref_img,
                    )
                    x_to_telegram.update_draft_media(
                        control.db, query.from_user.id, draft_id,
                        media_kind="photo", media_file_id=None, media_bytes=img_bytes, media_ext=ext,
                    )
                    updated = x_to_telegram.get_draft(control.db, query.from_user.id, draft_id)
                    await send_x2tg_preview(message, updated, db=control.db)
                except (ScoutError, ValueError) as error:
                    body = translated_error(error) if isinstance(error, ScoutError) else tr("Image generation did not return a valid image. Try again.")
                    await message.answer(body, reply_markup=keyboard([[("🔁 X → Telegram", "x2tg"), ("Menu", "home")]]),
                                         link_preview_options=NO_PREVIEW, protect_content=True)
                return
            if match := re.fullmatch(r"x2tg_regen:(\d+)", data):
                draft_id = positive(match[1])
                row = x_to_telegram.get_draft(control.db, query.from_user.id, draft_id)
                await query.answer(tr("⏳ Expanding your X post for @TheMissAI..."))
                tg_fa = await x_to_telegram.expand_with_codex(
                    control.db, row["x_text"], row["source_url"], media_kind=row["media_kind"],
                )
                x_to_telegram.update_draft_text(control.db, query.from_user.id, draft_id, tg_fa)
                updated = x_to_telegram.get_draft(control.db, query.from_user.id, draft_id)
                await send_x2tg_preview(message, updated, db=control.db)
                return
            if match := re.fullmatch(r"x2tg_del:(\d+)", data):
                x_to_telegram.discard_draft(control.db, query.from_user.id, positive(match[1]))
                await message.answer(
                    tr("Draft discarded."),
                    reply_markup=keyboard([[("🔁 X → Telegram", "x2tg"), ("Menu", "home")]]),
                    link_preview_options=NO_PREVIEW,
                )
                await query.answer()
                return
            if data == "channel_check":
                body, buttons = status, keyboard([[("Refresh", "channel_check"), ("Settings", "settings")]])
            elif data in {"language:fa", "language:en"}:
                locale = data.split(":")[1]
                control.set_language(query.from_user.id, locale)
                language.set(locale)
                body, buttons = home(control)
            elif data == "x_leads":
                body, buttons = x_leads_page(control)
            elif data.startswith("x_lead:"):
                _, identifier, *choice = data.split(":")
                if len(choice) > 1:
                    raise ValueError
                body, buttons = x_lead_page(control, identifier, positive(choice[0], 4) if choice else None)
            elif match := re.fullmatch(r"previewtg:(\d+):(en|fa)", data):
                job_num, locale = positive(match[1]), match[2]
                _, channel, text, token = channel_posts.preview(control.db, query.from_user.id, job_num, locale)
                link = next((u for r, u in post_desk.ready_reports(control.db, query.from_user.id) if r["id"] == job_num), None)
                shown_text = channel_posts.with_source_link(text, link, locale) if link else text
                photo = channel_posts.ready_image(control.db, query.from_user.id, job_num)
                if photo and channel_posts.units(shown_text) <= channel_posts.CAPTION_LIMIT:
                    img_bytes, suffix = photo
                    _, next_lbl = scheduled_posts.next_free_slot(control.db)
                    preview_kb = keyboard([
                        [(tr("🖼 Publish with image + link"), f"sendtg:{job_num}:{locale}:{token}:img:src"),
                         (f"➕ {next_lbl}", f"sched_next:ready:{job_num}:{locale}:img:src")],
                        [(tr("🖼 Publish with image (no link)"), f"sendtg:{job_num}:{locale}:{token}:img:nosrc"),
                         ("⏰ Pick time", f"sched_pick:ready:{job_num}:{locale}:img:src")],
                        [(tr("📝 Text only + link"), f"sendtg:{job_num}:{locale}:{token}:txt:src"),
                         (tr("📝 Text only (no link)"), f"sendtg:{job_num}:{locale}:{token}:txt:nosrc")],
                        [("Cancel", f"posts:Telegram:{job_num}:{locale}")],
                    ])
                    await message.answer_photo(
                        BufferedInputFile(img_bytes, filename=f"miss-ai-{job_num}.{suffix}"),
                        caption=shown_text,
                        caption_entities=channel_posts.formatting(shown_text),
                        reply_markup=preview_kb,
                        protect_content=True,
                    )
                    await query.answer()
                    return
                body, buttons = callback_view(control, data, user_id=query.from_user.id, request_key=f"callback:{query.id}")
                if photo and channel_posts.units(shown_text) > channel_posts.CAPTION_LIMIT:
                    await query.answer(tr("Text is over 1,024 chars for a photo caption. Tap Shorter or publish text only."), show_alert=True)
            elif data.startswith("sendtg:"):
                parts = data.split(":")
                if len(parts) == 4:
                    _, job, locale, digest = parts
                    with_image, include_source = False, True
                elif len(parts) == 6 and parts[4] in ("img", "txt") and parts[5] in ("src", "nosrc"):
                    _, job, locale, digest, mode_media, mode_src = parts
                    with_image = mode_media == "img"
                    include_source = mode_src == "src"
                else:
                    raise ValueError
                shown = message.caption if message.photo else message.text
                body = await channel_posts.publish(
                    query.bot, control.db, query.from_user.id,
                    positive(job), locale, digest, shown,
                    authorize=lambda: team.role(query.from_user.id, allowed) in {"owner", "admin"},
                    with_image=with_image, include_source=include_source,
                )
                buttons = keyboard([[("Published posts", "published:Telegram:0"), ("✍️ Ready posts", "desk")]])
                if message.photo:
                    await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW)
                    await query.answer()
                    return
            elif data.startswith("x_publish:"):
                _, draft, version = data.split(":")
                body = await Drafts(control.db).approve(query.from_user.id, positive(draft), positive(version), connect=connected_x,
                                                       authorize=lambda: team.role(query.from_user.id, allowed) in {"owner","admin"})
                buttons = keyboard([[("Published posts", "published:X:0"), ("✍️ Ready posts", "desk")]])
            else:
                body, buttons = callback_view(control, data, user_id=query.from_user.id, request_key=f"callback:{query.id}")
            if message.photo or message.video:
                await message.answer(body, reply_markup=buttons, link_preview_options=NO_PREVIEW,
                                     protect_content=True, **typography(body, buttons))
            else:
                await message.edit_text(body, reply_markup=buttons, link_preview_options=NO_PREVIEW,
                                        **typography(body, buttons))
        except TelegramBadRequest:
            await query.answer(tr("This menu is no longer current. Send /menu if needed."))
        except ScoutError as error:
            await query.answer(translated_error(error), show_alert=True)
        except ValueError:
            await query.answer(tr("This action is invalid or outdated."), show_alert=True)
        else:
            await query.answer()
            if data in {"language:fa", "language:en"}:
                await update_commands(message)

    return dp


async def deliver_notification(bot, control, item):
    with language_context(control, item.user_id):
        body = tr("New post in {0}", clean_text(item.title, 100))
        if item.raw:
            body += "\n" + (clean_text(item.text, 1100) or tr("[No text]"))
    link = permalink(item.permalink)
    if link:
        body += "\n" + link
    await send_notice(bot, item, body, control.finish_notification)


def recommendation_message(item):
    report = item.report
    claims = report.get("claims", [])
    statuses = Counter(claim.get("status") for claim in claims)
    lines = [tr("Scout recommendation #{0} · {1}", item.job_id, idea_name(item.name, 100)),
             clean_text(report.get("summary"), 260),
             tr("Practical benefit · ") + report_text(report.get("practical_value"), 220),
             tr("Evidence · ") + " · ".join(f"{statuses[key]} {tr(label)}" for key, label in (
                 ("supported", "supported"), ("partially_supported", "partial"),
                 ("contradicted", "contradicted"), ("unverified", "unverified")) if statuses[key]),
             tr("Verification · ") + (tr("Hands-on evidence recorded") if report.get("hands_on") else tr("Document review. Hands-on testing pending where needed.")),
             tr("Limitations · ") + (" / ".join(report_text(x, 125) for x in report.get("limitations", [])[:3]) or tr("None recorded."))]
    unresolved = [claim for claim in claims if claim.get("status") in ("unverified", "partially_supported")]
    if unresolved:
        lines.append(tr("Open claim · ") + clean_text(unresolved[0].get("text"), 155))
    links = []
    for claim in claims:
        for evidence in claim.get("evidence", []):
            try:
                url = reviewable_url(evidence.get("url"))
            except ScoutError:
                continue
            if url not in links and len(url) <= 240:
                links.append(url)
    if links:
        lines.extend([tr("Evidence sources"), *links[:3]])
    buttons = keyboard([
        [("Open report", f"investigation:report:{item.job_id}"), ("🇮🇷 فارسی", f"translate:{item.job_id}")],
        [("✍️ Ready posts", "desk"), ("Menu", "home")],
        *feedback_buttons("investigation", item.job_id),
    ])
    return "\n".join(lines), buttons


async def send_notice(bot, item, body, finish, **options):
    try:
        await bot.send_message(item.user_id, body, link_preview_options=NO_PREVIEW, protect_content=True, **options)
    except TelegramUnauthorizedError:
        finish(item.id, "pending")
        raise ScoutError("Telegram rejected the configured bot token.") from None
    except TelegramRetryAfter as error:
        finish(item.id, "pending", retry_after=max(1, error.retry_after))
    except (TelegramForbiddenError, TelegramBadRequest):
        finish(item.id, "skipped")
    except (TelegramAPIError, OSError, TimeoutError):
        finish(item.id, "uncertain")
    else:
        finish(item.id, "sent")


async def send_notifications(bot, control, allowed):
    recommendations = Recommendations(control.db)
    team = Team(control.db)
    inbox.initialize(control.db)
    scheduled_posts.initialize(control.db)
    owner_context.set(allowed)
    last_news_check = 0.0
    while True:
        # 1. Execute any due scheduled @TheMissAI posts
        try:
            due = await scheduled_posts.publish_one(bot, control.db, allowed)
            if due:
                owner, ok, detail, title = due
                with language_context(control, owner):
                    msg = (
                        tr("✅ Scheduled post published to @TheMissAI") + f"\n{clean_text(title, 80)}\n{detail}"
                        if ok else
                        tr("⚠️ Scheduled publish failed") + f"\n{clean_text(title, 80)}\n{detail}"
                    )
                    try:
                        await bot.send_message(
                            owner, msg,
                            reply_markup=keyboard([[("📅 Scheduled queue", "sched_list"), ("✍️ Ready posts", "desk")]]),
                            link_preview_options=NO_PREVIEW,
                        )
                    except (TelegramAPIError, OSError, TimeoutError):
                        pass
        except Exception as error:
            logging.getLogger(__name__).warning("Scheduled publisher tick error: %s", type(error).__name__)
        # 2. Proactive push alerts for freshly written breaking AI news & time-limited promos
        if time.time() - last_news_check >= 15:
            last_news_check = time.time()
            try:
                alert = scheduled_posts.claim_news_alert(control.db, allowed)
                if alert:
                    targets = sorted(allowed | team.admins())
                    for uid in targets:
                        if uid not in allowed and not team.eligible("report", alert["job_id"]):
                            continue
                        with language_context(control, uid):
                            header = (
                                tr("📰 Breaking AI news draft ready")
                                if alert["kind"] == "news" else
                                tr("⚡ Time-limited AI offer draft ready")
                            )
                            body = f"{header}\n\n{clean_text(alert['title'], 120)}\n\n{alert['preview']}"
                            kb = keyboard([
                                [("👁 Open post", f"posts:Telegram:{alert['job_id']}:fa"), ("📰 News", "ready:News")],
                            ])
                            try:
                                await bot.send_message(uid, body, reply_markup=kb, link_preview_options=NO_PREVIEW, protect_content=True)
                            except (TelegramAPIError, OSError, TimeoutError):
                                pass
            except Exception as error:
                logging.getLogger(__name__).warning("News alert tick error: %s", type(error).__name__)
            try:
                idea_alert = scheduled_posts.claim_operator_idea_alert(control.db, allowed)
                if idea_alert:
                    uid = idea_alert["owner"]
                    with language_context(control, uid):
                        if idea_alert["stage"] == "ready" and idea_alert["inv_id"]:
                            header = tr("✅ Your submitted idea is ready to publish")
                            kb = keyboard([
                                [("👁 Open post", f"posts:Telegram:{idea_alert['inv_id']}:fa"), ("✍️ Ready posts", "desk")],
                            ])
                        elif idea_alert["stage"] == "discarded":
                            header = tr("💡 Your submitted idea was reviewed (not shortlisted)")
                            kb = keyboard([
                                [("⚡ Draft for Telegram now (~15s)", f"quick_draft_tg:{idea_alert['editorial_id']}")],
                                [("👁 View details", f"candidate:{idea_alert['editorial_id']}"), ("Menu", "home")],
                            ])
                        else:
                            header = tr("💡 Your submitted idea needs source confirmation or quick drafting")
                            kb = keyboard([
                                [("⚡ Draft for Telegram now (~15s)", f"quick_draft_tg:{idea_alert['editorial_id']}")],
                                [("👁 View details", f"candidate:{idea_alert['editorial_id']}"), ("Menu", "home")],
                            ])
                        body = f"{header}\n\n{clean_text(idea_alert['name'], 120)}"
                        if idea_alert["summary"]:
                            body += f"\n\n{clean_text(idea_alert['summary'], 220)}"
                        try:
                            await bot.send_message(uid, body, reply_markup=kb, link_preview_options=NO_PREVIEW, protect_content=True)
                        except (TelegramAPIError, OSError, TimeoutError):
                            pass
            except Exception as error:
                logging.getLogger(__name__).warning("Idea alert tick error: %s", type(error).__name__)
            try:
                digest = scheduled_posts.claim_daily_digest(control.db, allowed)
                if digest:
                    for uid in sorted(allowed):
                        with language_context(control, uid):
                            lines = [
                                tr("☀️ Daily @TheMissAI Plan · {0}", digest["day"]),
                                tr("Ready drafts · {0} News · {1} Telegram posts", digest["ready_news"], digest["ready_tg"]),
                                tr("Today's queue · {0} scheduled · {1} open slots", digest["scheduled"], digest["empty_today"]),
                            ]
                            if digest["highlights"]:
                                lines.append("\n".join(digest["highlights"]))
                            kb = keyboard([
                                [("📰 News", "ready:News"), ("✍️ Ready posts", "desk")],
                                [("📅 Scheduled queue", "sched_list")],
                            ])
                            try:
                                await bot.send_message(uid, "\n\n".join(lines), reply_markup=kb,
                                                       link_preview_options=NO_PREVIEW, protect_content=True)
                            except (TelegramAPIError, OSError, TimeoutError):
                                pass
            except Exception as error:
                logging.getLogger(__name__).warning("Daily digest tick error: %s", type(error).__name__)
        notice = inbox.claim(control.db, allowed | team.admins())
        if notice:
            token = role_context.set(team.role(notice.user_id, allowed))
            with language_context(control, notice.user_id):
                label = {"answer": "Read answer", "proposal": "Review revision", "failed": "Request failed"}[notice.state]
                buttons = keyboard([[(label, f"request:view:{notice.id}"), ("📥 Inbox", "inbox")]])
                await send_notice(bot, notice, f"#{notice.job} · {tr(label)}",
                                  lambda *args, **kwargs: inbox.finish(control.db, *args, **kwargs),
                                  reply_markup=buttons)
            role_context.reset(token)
        members = team.members()
        if members:
            team.share(allowed)
        recipients = allowed | frozenset(row[0] for row in members)
        recommendation = recommendations.claim(recipients, owners=allowed)
        if recommendation:
            token = role_context.set(team.role(recommendation.user_id, allowed))
            try:
                with language_context(control, recommendation.user_id):
                    body, buttons = recommendation_message(recommendation)
            finally:
                role_context.reset(token)
            await send_notice(bot, recommendation, body, recommendations.finish, reply_markup=buttons,
                              **typography(body, buttons))
        item = control.next_notification(allowed)
        if item:
            await deliver_notification(bot, control, item)
        if recommendation is None and item is None:
            await asyncio.sleep(2)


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
        post_desk.initialize(control.db)
        x_to_telegram.initialize(control.db)
        scheduled_posts.recover(control.db)
        Drafts(control.db)
        publication_history.initialize(control.db)
        dp = make_dispatcher(control, identity.id, allowed)
        control.recover_notifications()
        Recommendations(control.db).recover()
        polling = asyncio.create_task(dp.start_polling(
            bot, handle_as_tasks=True, handle_signals=False, close_bot_session=False,
            allowed_updates=["message", "callback_query"], polling_timeout=10,
        ))
        deliveries = asyncio.create_task(send_notifications(bot, control, allowed))
        images = asyncio.create_task(post_images.worker(control.db, allowed))
        authorization = asyncio.create_task(rejected.wait())
        tasks = (polling, deliveries, images, authorization)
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
