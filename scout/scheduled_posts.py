"""Scheduled @TheMissAI publishing queue and proactive breaking-news push alerts."""

from __future__ import annotations

import json
import re
import time
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

from . import channel_posts, inbox, post_desk, publication_history, x_to_telegram
from .bot_language import tr
from .control import transaction
from .local import ScoutError

TEHRAN_OFFSET = timedelta(hours=3, minutes=30)
DEFAULT_SLOTS = ("11:30", "15:30", "19:00", "22:00")
SLOT_PRESETS = {
    "3": ("11:30", "17:00", "21:30"),
    "4": ("11:30", "15:30", "19:00", "22:00"),
    "5": ("10:30", "13:30", "16:30", "19:30", "22:30"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS scheduled_channel_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('ready', 'x2tg')),
    target_id INTEGER NOT NULL,
    locale TEXT NOT NULL DEFAULT 'fa',
    with_image INTEGER NOT NULL DEFAULT 0,
    include_source INTEGER NOT NULL DEFAULT 1,
    publish_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'scheduled' CHECK(state IN ('scheduled', 'sending', 'published', 'cancelled', 'failed')),
    created_at REAL NOT NULL,
    published_message INTEGER,
    error TEXT
);
CREATE TABLE IF NOT EXISTS bot_news_alerts (
    job_id INTEGER PRIMARY KEY,
    alerted_at REAL NOT NULL,
    title TEXT
);
CREATE TABLE IF NOT EXISTS bot_idea_alerts (
    job_id INTEGER PRIMARY KEY,
    stage TEXT NOT NULL,
    alerted_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS operator_submitted_ideas (
    editorial_id INTEGER PRIMARY KEY,
    owner INTEGER NOT NULL,
    created_at REAL NOT NULL,
    alerted_stage TEXT
);
CREATE TABLE IF NOT EXISTS bot_alert_prefs (
    id INTEGER PRIMARY KEY CHECK(id=1),
    news_alerts INTEGER NOT NULL DEFAULT 1 CHECK(news_alerts IN (0, 1)),
    daily_digest INTEGER NOT NULL DEFAULT 1 CHECK(daily_digest IN (0, 1))
);
CREATE TABLE IF NOT EXISTS bot_schedule_slots (
    id INTEGER PRIMARY KEY CHECK(id=1),
    slots_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_digest_sent (
    day TEXT PRIMARY KEY,
    sent_at REAL NOT NULL
);
"""


def initialize(db):
    db.executescript(SCHEMA)
    with nullcontext() if db.in_transaction else db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(bot_news_alerts)")}
        if "title" not in cols:
            db.execute("ALTER TABLE bot_news_alerts ADD COLUMN title TEXT")
        pref_cols = {row[1] for row in db.execute("PRAGMA table_info(bot_alert_prefs)")}
        if "daily_digest" not in pref_cols:
            db.execute("ALTER TABLE bot_alert_prefs ADD COLUMN daily_digest INTEGER NOT NULL DEFAULT 1")
        db.execute("INSERT OR IGNORE INTO bot_alert_prefs(id, news_alerts, daily_digest) VALUES (1, 1, 1)")


def news_alerts_enabled(db) -> bool:
    initialize(db)
    row = db.execute("SELECT news_alerts FROM bot_alert_prefs WHERE id=1").fetchone()
    return bool(row[0]) if row else True


def set_news_alerts(db, enabled: bool):
    initialize(db)
    with transaction(db):
        db.execute("UPDATE bot_alert_prefs SET news_alerts=? WHERE id=1", (int(bool(enabled)),))


def daily_digest_enabled(db) -> bool:
    initialize(db)
    row = db.execute("SELECT daily_digest FROM bot_alert_prefs WHERE id=1").fetchone()
    return bool(row[0]) if row else True


def set_daily_digest(db, enabled: bool):
    initialize(db)
    with transaction(db):
        db.execute("UPDATE bot_alert_prefs SET daily_digest=? WHERE id=1", (int(bool(enabled)),))


def get_slots(db) -> list[str]:
    initialize(db)
    row = db.execute("SELECT slots_json FROM bot_schedule_slots WHERE id=1").fetchone()
    if row and row[0]:
        try:
            vals = json.loads(row[0])
            cleaned = sorted({s for s in vals if isinstance(s, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", s)})
            if cleaned:
                return cleaned
        except (TypeError, ValueError):
            pass
    return list(DEFAULT_SLOTS)


def parse_slots_text(raw: str) -> list[str]:
    normalized = (raw or "").translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩،,", "01234567890123456789  "))
    found = []
    for match in re.finditer(r"\b(\d{1,2}):(\d{2})\b", normalized):
        h, m = int(match[1]), int(match[2])
        if 0 <= h <= 23 and 0 <= m <= 59:
            val = f"{h:02d}:{m:02d}"
            if val not in found:
                found.append(val)
    found.sort()
    if not 1 <= len(found) <= 8:
        raise ScoutError(tr("Enter 1 to 8 Tehran times in HH:MM format, e.g. 11:30 15:30 19:00 22:00."))
    return found


def set_slots(db, slots: list[str]) -> list[str]:
    cleaned = sorted({s for s in slots if isinstance(s, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", s)})
    if not 1 <= len(cleaned) <= 8:
        raise ScoutError(tr("Enter 1 to 8 Tehran times in HH:MM format, e.g. 11:30 15:30 19:00 22:00."))
    initialize(db)
    with transaction(db):
        db.execute(
            "INSERT OR REPLACE INTO bot_schedule_slots(id, slots_json) VALUES (1, ?)",
            (json.dumps(cleaned),),
        )
    return cleaned


def tehran_dt(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, UTC) + TEHRAN_OFFSET


def short_slot_label(ts: float, now: float | None = None) -> str:
    now = time.time() if now is None else now
    now_dt = tehran_dt(now)
    target_dt = tehran_dt(ts)
    clock = target_dt.strftime("%H:%M")
    if target_dt.date() == now_dt.date():
        return f"{tr('Today')} {clock}"
    if target_dt.date() == (now_dt + timedelta(days=1)).date():
        return f"{tr('Tomorrow')} {clock}"
    return target_dt.strftime("%m-%d %H:%M")


def _occupied_timestamps(db, now: float, *, exclude_id: int | None = None) -> list[float]:
    occupied = []
    for row in db.execute(
        "SELECT id, publish_at FROM scheduled_channel_posts WHERE state IN ('scheduled','sending','published') AND publish_at>=?",
        (now - 2 * 3600,),
    ):
        if exclude_id is not None and row[0] == exclude_id:
            continue
        occupied.append(float(row[1]))
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='telegram_publication_receipts'").fetchone():
        for (ts,) in db.execute(
            "SELECT confirmed_at FROM telegram_publication_receipts WHERE confirmed_at>=?",
            (now - 2 * 3600,),
        ):
            if ts:
                occupied.append(float(ts))
    return occupied


def next_free_slot(db, now: float | None = None, *, after: float | None = None, exclude_id: int | None = None) -> tuple[float, str]:
    """Return the next unoccupied configured Tehran posting slot (Buffer-style auto-spacing)."""
    initialize(db)
    now = time.time() if now is None else now
    floor = max(now + 15 * 60, (after + 60) if after is not None else 0)
    slots = get_slots(db)
    occupied = _occupied_timestamps(db, now, exclude_id=exclude_id)
    local_now = tehran_dt(now)
    base_day = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    for day_offset in range(14):
        day = base_day + timedelta(days=day_offset)
        for hhmm in slots:
            h, m = map(int, hhmm.split(":"))
            cand_local = day.replace(hour=h, minute=m)
            cand_ts = (cand_local - TEHRAN_OFFSET).replace(tzinfo=UTC).timestamp()
            if cand_ts < floor:
                continue
            if any(abs(cand_ts - taken) < 30 * 60 for taken in occupied):
                continue
            return cand_ts, short_slot_label(cand_ts, now=now)
    fallback = floor + 3600
    return fallback, short_slot_label(fallback, now=now)


def upcoming_slot_choices(db, now: float | None = None, limit: int = 6) -> list[dict]:
    """Return the next `limit` configured Tehran slots with occupied status for dynamic Schedule Picker."""
    initialize(db)
    now = time.time() if now is None else now
    floor = now + 15 * 60
    slots = get_slots(db)
    occupied = _occupied_timestamps(db, now)
    local_now = tehran_dt(now)
    base_day = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for day_offset in range(4):
        day = base_day + timedelta(days=day_offset)
        for hhmm in slots:
            h, m = map(int, hhmm.split(":"))
            cand_local = day.replace(hour=h, minute=m)
            cand_ts = (cand_local - TEHRAN_OFFSET).replace(tzinfo=UTC).timestamp()
            if cand_ts < floor:
                continue
            busy = any(abs(cand_ts - taken) < 30 * 60 for taken in occupied)
            out.append({
                "ts": int(cand_ts),
                "label": short_slot_label(cand_ts, now=now),
                "occupied": busy,
            })
            if len(out) >= limit:
                return out
    return out


def track_operator_idea(db, editorial_id: int, owner: int):
    """Record a manually submitted user idea so ONLY user-submitted ideas trigger completion alerts."""
    initialize(db)
    with transaction(db):
        db.execute(
            "INSERT OR IGNORE INTO operator_submitted_ideas(editorial_id, owner, created_at, alerted_stage) VALUES (?,?,?,NULL)",
            (editorial_id, owner, time.time()),
        )


def recover(db):
    initialize(db)
    with transaction(db):
        db.execute(
            "UPDATE scheduled_channel_posts SET state='failed', error='Restarted during send — check channel' WHERE state='sending'"
        )


def format_tehran(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, UTC) + TEHRAN_OFFSET
    return dt.strftime("%Y-%m-%d %H:%M") + " تهران"


def compute_slot(slot_key: str, now: float | None = None) -> tuple[float, str]:
    now = time.time() if now is None else now
    if slot_key == "in_2h":
        target = now + 2 * 3600
    elif slot_key == "in_4h":
        target = now + 4 * 3600
    elif slot_key in ("t_11", "t_18", "t_21"):
        hour = int(slot_key.split("_")[1])
        local_now = datetime.fromtimestamp(now, UTC) + TEHRAN_OFFSET
        candidate = local_now.replace(hour=hour, minute=0, second=0, microsecond=0)
        if candidate <= local_now + timedelta(minutes=15):
            candidate += timedelta(days=1)
        target = (candidate - TEHRAN_OFFSET).replace(tzinfo=UTC).timestamp()
    else:
        raise ValueError("Unknown schedule slot")
    return target, format_tehran(target)


def schedule_ready(db, owner: int, job: int, locale: str, *, with_image: bool, include_source: bool, publish_at: float) -> int:
    initialize(db)
    _, _, text, _ = channel_posts.preview(db, owner, job, locale)
    link = next((url for row, url in post_desk.ready_reports(db, owner) if row["id"] == job), None)
    outgoing = channel_posts.with_source_link(text, link, locale) if include_source and link else text
    if with_image:
        if not channel_posts.ready_image(db, owner, job):
            raise ScoutError(tr("Generated image is no longer ready. Open a fresh preview."))
        if channel_posts.units(outgoing) > channel_posts.CAPTION_LIMIT:
            raise ScoutError(tr("Caption exceeds Telegram's 1,024-character photo limit. Shorten the draft or publish text only."))
    now = time.time()
    with transaction(db):
        existing = db.execute(
            "SELECT id FROM scheduled_channel_posts WHERE kind='ready' AND target_id=? AND state='scheduled'",
            (job,),
        ).fetchone()
        if existing:
            db.execute(
                """UPDATE scheduled_channel_posts
                   SET owner=?, locale=?, with_image=?, include_source=?, publish_at=?, error=NULL
                   WHERE id=?""",
                (owner, locale, int(with_image), int(include_source), publish_at, existing[0]),
            )
            return existing[0]
        return db.execute(
            """INSERT INTO scheduled_channel_posts
               (owner, kind, target_id, locale, with_image, include_source, publish_at, state, created_at)
               VALUES (?,?,?,?,?,?,?,'scheduled',?)""",
            (owner, "ready", job, locale, int(with_image), int(include_source), publish_at, now),
        ).lastrowid


def schedule_x2tg(db, owner: int, draft_id: int, *, include_source: bool, publish_at: float) -> int:
    initialize(db)
    row = x_to_telegram.get_draft(db, owner, draft_id)
    if row["state"] == "published":
        raise ScoutError(tr("Already submitted. Check the channel."))
    base = x_to_telegram.render_telegram(row["telegram_fa"])
    outgoing = channel_posts.with_source_link(base, row["source_url"], "fa") if include_source and row["source_url"] else base
    has_media = bool(row["media_kind"] in ("photo", "video") and (row["media_file_id"] or row["media_bytes"]))
    if has_media and channel_posts.units(outgoing) > channel_posts.CAPTION_LIMIT:
        raise ScoutError(tr("Caption exceeds Telegram's 1,024-character limit. Regenerate or shorten it."))
    now = time.time()
    with transaction(db):
        existing = db.execute(
            "SELECT id FROM scheduled_channel_posts WHERE kind='x2tg' AND target_id=? AND state='scheduled'",
            (draft_id,),
        ).fetchone()
        if existing:
            db.execute(
                """UPDATE scheduled_channel_posts
                   SET owner=?, include_source=?, publish_at=?, error=NULL WHERE id=?""",
                (owner, int(include_source), publish_at, existing[0]),
            )
            return existing[0]
        return db.execute(
            """INSERT INTO scheduled_channel_posts
               (owner, kind, target_id, locale, with_image, include_source, publish_at, state, created_at)
               VALUES (?,?,?,?,?,?,?,'scheduled',?)""",
            (owner, "x2tg", draft_id, "fa", 0, int(include_source), publish_at, now),
        ).lastrowid


def list_scheduled(db, owner: int | None = None, limit: int = 12):
    initialize(db)
    if owner is None:
        return db.execute(
            "SELECT * FROM scheduled_channel_posts WHERE state='scheduled' ORDER BY publish_at ASC LIMIT ?",
            (limit,),
        ).fetchall()
    return db.execute(
        "SELECT * FROM scheduled_channel_posts WHERE state='scheduled' AND owner=? ORDER BY publish_at ASC LIMIT ?",
        (owner, limit),
    ).fetchall()


def count_scheduled(db, owner: int | None = None) -> int:
    initialize(db)
    if owner is None:
        return db.execute("SELECT count(*) FROM scheduled_channel_posts WHERE state='scheduled'").fetchone()[0]
    return db.execute(
        "SELECT count(*) FROM scheduled_channel_posts WHERE state='scheduled' AND owner=?",
        (owner,),
    ).fetchone()[0]


def cancel(db, owner: int, sched_id: int) -> bool:
    initialize(db)
    with transaction(db):
        return bool(
            db.execute(
                "UPDATE scheduled_channel_posts SET state='cancelled' WHERE id=? AND state='scheduled'",
                (sched_id,),
            ).rowcount
        )


def swap_order(db, sched_id: int, direction: str) -> bool:
    """Swap publish_at of sched_id with its adjacent scheduled neighbor ('up' or 'down')."""
    initialize(db)
    with transaction(db):
        items = db.execute(
            "SELECT id, publish_at FROM scheduled_channel_posts WHERE state='scheduled' ORDER BY publish_at ASC, id ASC"
        ).fetchall()
        idx = next((i for i, r in enumerate(items) if r[0] == sched_id), None)
        if idx is None:
            return False
        other_idx = idx - 1 if direction == "up" else idx + 1
        if not 0 <= other_idx < len(items):
            return False
        a_id, a_ts = items[idx][0], items[idx][1]
        b_id, b_ts = items[other_idx][0], items[other_idx][1]
        db.execute("UPDATE scheduled_channel_posts SET publish_at=? WHERE id=?", (b_ts, a_id))
        db.execute("UPDATE scheduled_channel_posts SET publish_at=? WHERE id=?", (a_ts, b_id))
        return True


def bump_to_next_slot(db, sched_id: int, now: float | None = None) -> tuple[float, str]:
    """Move a scheduled post forward into the next unoccupied slot."""
    initialize(db)
    row = db.execute(
        "SELECT id, publish_at FROM scheduled_channel_posts WHERE id=? AND state='scheduled'",
        (sched_id,),
    ).fetchone()
    if not row:
        raise ScoutError(tr("This scheduled post is no longer pending."))
    new_ts, label = next_free_slot(db, now=now, after=float(row[1]), exclude_id=sched_id)
    with transaction(db):
        db.execute("UPDATE scheduled_channel_posts SET publish_at=? WHERE id=?", (new_ts, sched_id))
    return new_ts, label


def item_badges(db, item) -> str:
    if item["kind"] == "x2tg":
        row = db.execute("SELECT media_kind, source_url FROM x_to_telegram_drafts WHERE id=?", (item["target_id"],)).fetchone()
        m = "🖼" if row and row[0] == "photo" else ("🎬" if row and row[0] == "video" else "📝")
        has_link = bool(item["include_source"] and row and row[1])
    else:
        m = "🖼" if item["with_image"] else "📝"
        has_link = bool(item["include_source"])
    return f"{m} + {'🔗' if has_link else '—'}"


def _recent_published_texts(db, now: float, days: int = 7) -> list[str]:
    cutoff = now - days * 86400
    texts = []
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='telegram_publication_receipts'").fetchone():
        for (txt,) in db.execute(
            "SELECT text FROM telegram_publication_receipts WHERE confirmed_at>=?", (cutoff,)
        ):
            if txt:
                texts.append(txt.splitlines()[0])
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='x_to_telegram_drafts'").fetchone():
        for (txt,) in db.execute(
            "SELECT telegram_fa FROM x_to_telegram_drafts WHERE state='published' AND created_at>=?", (cutoff,)
        ):
            if txt:
                texts.append(txt.splitlines()[0])
    return texts


def _has_recent_duplicate(db, title_text: str, now: float) -> bool:
    tokens = post_desk._topic_tokens(title_text)
    if len(tokens) < 2:
        return False
    for existing in _recent_published_texts(db, now):
        other = post_desk._topic_tokens(existing)
        if len(other) >= 2 and len(tokens & other) >= 2 and len(tokens & other) / min(len(tokens), len(other)) >= 0.65:
            return True
    return False


def quality_check(db, owner: int, kind: str, target_id: int, locale: str = "fa", *,
                  with_image: bool = False, include_source: bool = True, now: float | None = None) -> dict:
    """Compute pre-queue checklist badges for a Ready or X→TG draft."""
    now = time.time() if now is None else now
    if kind == "x2tg":
        row = x_to_telegram.get_draft(db, owner, target_id)
        base = x_to_telegram.render_telegram(row["telegram_fa"])
        has_link = bool(include_source and row["source_url"])
        outgoing = channel_posts.with_source_link(base, row["source_url"], "fa") if has_link else base
        has_media = bool(row["media_kind"] in ("photo", "video") and (row["media_file_id"] or row["media_bytes"]))
        media = row["media_kind"] if has_media else "none"
        title_check = f"{row['x_text'] or ''} {(row['telegram_fa'] or '').splitlines()[0] if row['telegram_fa'] else ''}"
    else:
        _, _, text, _ = channel_posts.preview(db, owner, target_id, locale)
        row_pair = next(((r, u) for r, u in post_desk.ready_reports(db, owner) if r["id"] == target_id), None)
        link = row_pair[1] if row_pair else None
        has_link = bool(include_source and link)
        outgoing = channel_posts.with_source_link(text, link, locale) if has_link else text
        photo_ready = bool(channel_posts.ready_image(db, owner, target_id))
        media = "photo" if (with_image and photo_ready) else ("photo_ready" if photo_ready else "none")
        title_check = row_pair[0]["name"] if row_pair else ""
    length = channel_posts.units(outgoing)
    return {
        "has_link": has_link,
        "media": media,
        "length": length,
        "over_caption": length > channel_posts.CAPTION_LIMIT,
        "duplicate_7d": _has_recent_duplicate(db, title_check, now),
    }


def format_checklist(check: dict) -> str:
    link_part = tr("🔗 Tool link: Yes") if check["has_link"] else tr("⚠️ No tool link")
    media_map = {
        "photo": tr("🖼 Cover: Attached"),
        "photo_ready": tr("🖼 Cover: Ready"),
        "video": tr("🎬 Video: Attached"),
        "none": tr("📝 Text only"),
    }
    media_part = media_map.get(check["media"], tr("📝 Text only"))
    len_part = (
        tr("⚠️ Length: {0}/1024", check["length"])
        if check["over_caption"] else
        tr("📏 Length: {0}/1024", check["length"])
    )
    line = f"{link_part} · {media_part} · {len_part}"
    if check["duplicate_7d"]:
        line += "\n" + tr("♻️ Heads-up: a similar topic was published on @TheMissAI in the last 7 days.")
    return line


def today_plan(db, now: float | None = None) -> dict:
    """Build Today's @TheMissAI slot-by-slot publishing timeline + upcoming queue."""
    initialize(db)
    now = time.time() if now is None else now
    local_now = tehran_dt(now)
    today_date = local_now.date()
    day_start_ts = (local_now.replace(hour=0, minute=0, second=0, microsecond=0) - TEHRAN_OFFSET).replace(tzinfo=UTC).timestamp()
    day_end_ts = day_start_ts + 86400

    published_today = []
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='telegram_publication_receipts'").fetchone():
        for row in db.execute(
            "SELECT confirmed_at, text FROM telegram_publication_receipts WHERE confirmed_at>=? AND confirmed_at<? ORDER BY confirmed_at ASC",
            (day_start_ts, day_end_ts),
        ):
            first = (row[1] or "").splitlines()[0].strip() if row[1] else "Published post"
            published_today.append({"ts": float(row[0]), "title": first[:42], "used": False})
    for row in db.execute(
        "SELECT publish_at, id, kind, target_id FROM scheduled_channel_posts WHERE state='published' AND publish_at>=? AND publish_at<? ORDER BY publish_at ASC",
        (day_start_ts, day_end_ts),
    ):
        ts_val = float(row[0])
        if not any(abs(ts_val - p["ts"]) < 180 for p in published_today):
            published_today.append({"ts": ts_val, "title": describe_item(db, {"kind": row[2], "target_id": row[3]})[:42], "used": False})

    scheduled = list(db.execute("SELECT * FROM scheduled_channel_posts WHERE state='scheduled' ORDER BY publish_at ASC, id ASC").fetchall())
    used_sched = set()
    slot_rows = []
    for hhmm in get_slots(db):
        h, m = map(int, hhmm.split(":"))
        slot_local = local_now.replace(hour=h, minute=m, second=0, microsecond=0)
        slot_ts = (slot_local - TEHRAN_OFFSET).replace(tzinfo=UTC).timestamp()
        matched_sched = next((it for it in scheduled if it["id"] not in used_sched and abs(float(it["publish_at"]) - slot_ts) <= 45 * 60), None)
        if matched_sched is not None:
            used_sched.add(matched_sched["id"])
            slot_rows.append({
                "clock": hhmm, "status": "scheduled", "item": matched_sched,
                "title": describe_item(db, matched_sched), "badges": item_badges(db, matched_sched),
            })
            continue
        matched_pub = next((p for p in published_today if not p["used"] and abs(p["ts"] - slot_ts) <= 75 * 60), None)
        if matched_pub is not None:
            matched_pub["used"] = True
            slot_rows.append({"clock": hhmm, "status": "published", "item": None, "title": matched_pub["title"], "badges": ""})
            continue
        slot_rows.append({
            "clock": hhmm,
            "status": "passed" if slot_ts < now else "empty",
            "item": None, "title": "", "badges": "",
        })

    extra_today = []
    upcoming = []
    for it in scheduled:
        if it["id"] in used_sched:
            continue
        dt = tehran_dt(float(it["publish_at"]))
        entry = {
            "clock": dt.strftime("%H:%M") if dt.date() == today_date else short_slot_label(float(it["publish_at"]), now=now),
            "item": it, "title": describe_item(db, it), "badges": item_badges(db, it),
        }
        if dt.date() == today_date:
            extra_today.append(entry)
        else:
            upcoming.append(entry)

    return {
        "date_str": local_now.strftime("%Y-%m-%d"),
        "slots": slot_rows,
        "extra_today": extra_today,
        "upcoming": upcoming,
        "published_count": len(published_today),
        "scheduled_count": len(scheduled),
        "empty_today": sum(1 for s in slot_rows if s["status"] == "empty"),
    }


def claim_daily_digest(db, owners, *, now: float | None = None):
    """Fire ONE calm daily editorial digest at 10:00-13:00 Tehran time."""
    initialize(db)
    if not daily_digest_enabled(db) or not owners:
        return None
    now = time.time() if now is None else now
    local_now = tehran_dt(now)
    if not (10 <= local_now.hour < 13):
        return None
    day_key = local_now.strftime("%Y-%m-%d")
    if db.execute("SELECT 1 FROM bot_digest_sent WHERE day=?", (day_key,)).fetchone():
        return None
    primary = min(owners)
    post_desk.initialize(db)
    eligible = post_desk.ready_reports(db, primary)
    tg_sub, _ = publication_history.submitted(db, primary)
    archived = {
        r[0] for r in db.execute("SELECT job FROM desk_folders WHERE folder='archived'")
    } if db.execute("SELECT 1 FROM sqlite_schema WHERE name='desk_folders'").fetchone() else set()
    ready_news = 0
    ready_tg = 0
    highlights = []
    for row, _ in eligible:
        if row["id"] in archived or row["input_id"] in tg_sub or not row["result"]:
            continue
        try:
            copy = json.loads(row["result"])
        except (TypeError, ValueError):
            continue
        if not copy.get("telegram_fa"):
            continue
        is_n = post_desk.is_news(row, copy)
        if is_n:
            ready_news += 1
        ready_tg += 1
        if len(highlights) < 3:
            icon = "📰" if is_n else "🔹"
            highlights.append(f"{icon} {(copy.get('title') or row['name'])[:56]}")
    plan = today_plan(db, now=now)
    with transaction(db):
        inserted = db.execute("INSERT OR IGNORE INTO bot_digest_sent(day, sent_at) VALUES (?,?)", (day_key, now)).rowcount
    if not inserted:
        return None
    return {
        "day": day_key,
        "ready_news": ready_news,
        "ready_tg": ready_tg,
        "scheduled": plan["scheduled_count"],
        "empty_today": plan["empty_today"],
        "highlights": highlights,
    }


def describe_item(db, item) -> str:
    if item["kind"] == "x2tg":
        row = db.execute("SELECT telegram_fa FROM x_to_telegram_drafts WHERE id=?", (item["target_id"],)).fetchone()
        first = (row[0] or "").splitlines()[0].strip() if row and row[0] else f"X→TG #{item['target_id']}"
        return first[:48]
    copy = post_desk.get_copy(db, item["target_id"])
    if copy and copy.get("title"):
        return copy["title"][:48]
    return f"Report #{item['target_id']}"


async def publish_one(bot, db, owners, *, force_id: int | None = None, now: float | None = None):
    """Publish the next due scheduled post (or force_id). Returns (owner, ok, detail, title) or None."""
    initialize(db)
    now = time.time() if now is None else now
    with transaction(db):
        if force_id is not None:
            item = db.execute(
                "SELECT * FROM scheduled_channel_posts WHERE id=? AND state='scheduled'",
                (force_id,),
            ).fetchone()
        else:
            item = db.execute(
                "SELECT * FROM scheduled_channel_posts WHERE state='scheduled' AND publish_at<=? ORDER BY publish_at ASC LIMIT 1",
                (now,),
            ).fetchone()
        if not item:
            return None
        if not db.execute(
            "UPDATE scheduled_channel_posts SET state='sending' WHERE id=? AND state='scheduled'",
            (item["id"],),
        ).rowcount:
            return None
    title = describe_item(db, item)
    owner = item["owner"]
    try:
        if item["kind"] == "x2tg":
            url = await x_to_telegram.publish_draft(
                bot, db, owner, item["target_id"],
                include_source=bool(item["include_source"]),
                authorize=lambda: True,
            )
        else:
            _, _, text, token = channel_posts.preview(db, owner, item["target_id"], item["locale"])
            url = await channel_posts.publish(
                bot, db, owner, item["target_id"], item["locale"], token, text,
                authorize=lambda: True,
                with_image=bool(item["with_image"]),
                include_source=bool(item["include_source"]),
            )
    except ScoutError as error:
        with transaction(db):
            db.execute(
                "UPDATE scheduled_channel_posts SET state='failed', error=? WHERE id=?",
                (str(error)[:240], item["id"]),
            )
        return owner, False, str(error), title
    except Exception as error:
        with transaction(db):
            db.execute(
                "UPDATE scheduled_channel_posts SET state='failed', error=? WHERE id=?",
                (type(error).__name__, item["id"]),
            )
        return owner, False, type(error).__name__, title
    msg_id = int(url.rsplit("/", 1)[-1]) if url.rsplit("/", 1)[-1].isdigit() else None
    with transaction(db):
        db.execute(
            "UPDATE scheduled_channel_posts SET state='published', published_message=?, error=NULL WHERE id=?",
            (msg_id, item["id"]),
        )
    return owner, True, url, title


def claim_news_alert(db, owners, *, max_age: float = 6 * 3600, now: float | None = None):
    """Return the next freshly-written genuine breaking AI news draft not yet alerted (topic-deduplicated)."""
    initialize(db)
    if not news_alerts_enabled(db):
        return None
    post_desk.initialize(db)
    now = time.time() if now is None else now
    # Respect quiet night hours (00:00-08:00 Tehran) and cap at 3 breaking news alerts/day.
    local_hour = tehran_dt(now).hour
    if 0 <= local_hour < 8:
        return None
    day_floor = post_desk.utc_start(now)
    if db.execute("SELECT count(*) FROM bot_news_alerts WHERE alerted_at>=?", (day_floor,)).fetchone()[0] >= 3:
        return None
    cutoff = now - max_age
    if not owners:
        return None
    primary = min(owners)
    eligible = post_desk.ready_reports(db, primary)
    if not eligible:
        return None
    tg_submitted, _ = publication_history.submitted(db, primary)
    archived = {
        row[0] for row in db.execute("SELECT job FROM desk_folders WHERE folder='archived'")
    } if db.execute("SELECT 1 FROM sqlite_schema WHERE name='desk_folders'").fetchone() else set()
    alerted = {row[0] for row in db.execute("SELECT job_id FROM bot_news_alerts")}
    recent_titles = [
        row[0] for row in db.execute(
            "SELECT title FROM bot_news_alerts WHERE alerted_at>=? AND title IS NOT NULL",
            (now - 24 * 3600,),
        )
    ]
    recent_tokens = [post_desk._topic_tokens(t) for t in recent_titles if t]
    op_ed_ids = {row[0] for row in db.execute("SELECT editorial_id FROM operator_submitted_ideas")}
    for row, url in eligible:
        job_id = row["id"]
        if job_id in alerted or job_id in archived or row["input_id"] in tg_submitted:
            continue
        if row["editorial_id"] in op_ed_ids:
            continue
        if not row["result"]:
            continue
        attempted_at = row["attempted_at"] or 0
        if attempted_at < cutoff:
            continue
        try:
            copy = json.loads(row["result"])
        except (TypeError, ValueError):
            continue
        if not copy.get("telegram_fa"):
            continue
        # Strictly breaking AI news ONLY (never general open-source/free tools).
        if not post_desk.is_news(row, copy):
            continue
        toks = post_desk._topic_tokens(row["name"])
        if len(toks) >= 2 and any(
            len(toks & other) >= 2 and len(toks & other) / min(len(toks), len(other)) >= 0.65
            for other in recent_tokens if len(other) >= 2
        ):
            with transaction(db):
                db.execute(
                    "INSERT OR IGNORE INTO bot_news_alerts(job_id, alerted_at, title) VALUES (?,?,?)",
                    (job_id, now, row["name"]),
                )
            continue
        with transaction(db):
            inserted = db.execute(
                "INSERT OR IGNORE INTO bot_news_alerts(job_id, alerted_at, title) VALUES (?,?,?)",
                (job_id, now, row["name"]),
            ).rowcount
        if inserted:
            return {
                "job_id": job_id,
                "kind": "news",
                "title": copy.get("title") or row["name"],
                "preview": "\n".join((copy.get("telegram_fa") or "").splitlines()[:3])[:260],
                "url": url,
            }
    return None


def claim_operator_idea_alert(db, owners, *, max_age: float = 24 * 3600, now: float | None = None):
    """Notify ONLY the user who manually submitted an idea via Quick Idea, at most ONCE."""
    initialize(db)
    post_desk.initialize(db)
    now = time.time() if now is None else now
    if not owners:
        return None
    cutoff = now - max_age
    rows = db.execute(
        """SELECT os.editorial_id, os.owner, ej.state AS ed_state, i.name, er.evaluation,
                  ij.id AS inv_id, ij.state AS inv_state, ir.report,
                  bc.result AS copy_result
           FROM operator_submitted_ideas os
           JOIN editorial_jobs ej ON ej.id=os.editorial_id
           JOIN editorial_inputs i ON i.id=ej.input_id
           LEFT JOIN editorial_results er ON er.job_id=ej.id
           LEFT JOIN investigation_jobs ij ON ij.id=(
               SELECT max(id) FROM investigation_jobs WHERE editorial_id=ej.id
           )
           LEFT JOIN investigation_reports ir ON ir.job_id=ij.id
           LEFT JOIN bot_post_copies bc ON bc.job_id=ij.id
           WHERE os.alerted_stage IS NULL AND os.created_at>=?
           ORDER BY os.editorial_id DESC LIMIT 10""",
        (cutoff,),
    ).fetchall()
    for row in rows:
        eid = row["editorial_id"]
        stage = None
        summary = ""
        inv_id = row["inv_id"]
        if row["copy_result"]:
            try:
                copy = json.loads(row["copy_result"])
            except (TypeError, ValueError):
                copy = {}
            if copy.get("telegram_fa"):
                stage = "ready"
                summary = copy.get("title") or row["name"]
        elif row["ed_state"] == "done":
            try:
                ev = json.loads(row["evaluation"] or "{}")
            except (TypeError, ValueError):
                ev = {}
            if ev.get("next_action") == "discard":
                stage = "discarded"
                summary = (ev.get("summary") or "")[:220]
            elif row["inv_state"] in ("done", "failed"):
                try:
                    rep = json.loads(row["report"] or "{}")
                except (TypeError, ValueError):
                    rep = {}
                if row["inv_state"] == "failed" or rep.get("next_action") in ("seek_evidence", "discard", "reject"):
                    stage = "needs_action"
                    summary = (rep.get("summary") or ev.get("summary") or "")[:220]
        if not stage:
            continue
        with transaction(db):
            updated = db.execute(
                "UPDATE operator_submitted_ideas SET alerted_stage=? WHERE editorial_id=? AND alerted_stage IS NULL",
                (stage, eid),
            ).rowcount
            if updated and inv_id:
                db.execute(
                    "INSERT OR IGNORE INTO bot_news_alerts(job_id, alerted_at, title) VALUES (?,?,?)",
                    (inv_id, now, row["name"]),
                )
        if updated:
            return {
                "editorial_id": eid,
                "owner": row["owner"],
                "inv_id": inv_id,
                "stage": stage,
                "name": row["name"],
                "summary": summary,
            }
    return None
