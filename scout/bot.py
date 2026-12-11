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


def home(control):
    state = control.settings()
    return "Scout", keyboard([
        [("Sources", "sources:0"), ("Add source", "joined:0")],
        [("Recent posts", "posts"), ("Health", "health")],
        [("Backfill", "backfill"), ("Jobs", "jobs")],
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


def callback_view(control, data: str):
    parts = data.split(":")
    action = parts[0]
    if data == "home":
        return home(control)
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
            body, buttons = callback_view(control, query.data or "")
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
