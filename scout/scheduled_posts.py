"""Scheduled @TheMissAI publishing queue and proactive breaking-news push alerts."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

from . import channel_posts, inbox, post_desk, publication_history, x_to_telegram
from .bot_language import tr
from .control import transaction
from .local import ScoutError

TEHRAN_OFFSET = timedelta(hours=3, minutes=30)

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
    alerted_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bot_idea_alerts (
    job_id INTEGER PRIMARY KEY,
    stage TEXT NOT NULL,
    alerted_at REAL NOT NULL
);
"""


def initialize(db):
    db.executescript(SCHEMA)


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
                "UPDATE scheduled_channel_posts SET state='cancelled' WHERE id=? AND owner=? AND state='scheduled'",
                (sched_id, owner),
            ).rowcount
        )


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
    """Return the next freshly-written breaking news or time-limited offer draft not yet alerted."""
    initialize(db)
    post_desk.initialize(db)
    now = time.time() if now is None else now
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
    for row, url in eligible:
        job_id = row["id"]
        if job_id in alerted or job_id in archived or row["input_id"] in tg_submitted:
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
        news = post_desk.is_news(row, copy)
        offer = bool(post_desk.OFFER_SIGNAL.search(f"{row['name']}\n{copy.get('title', '')}\n{copy.get('telegram_fa', '')}"))
        if not (news or offer):
            continue
        with transaction(db):
            inserted = db.execute(
                "INSERT OR IGNORE INTO bot_news_alerts(job_id, alerted_at) VALUES (?,?)",
                (job_id, now),
            ).rowcount
        if inserted:
            return {
                "job_id": job_id,
                "kind": "news" if news else "offer",
                "title": copy.get("title") or row["name"],
                "preview": "\n".join((copy.get("telegram_fa") or "").splitlines()[:3])[:260],
                "url": url,
            }
    return None


def claim_operator_idea_alert(db, owners, *, max_age: float = 24 * 3600, now: float | None = None):
    """Notify operators when a manually submitted idea finishes review or becomes a Ready draft."""
    initialize(db)
    post_desk.initialize(db)
    now = time.time() if now is None else now
    if not owners:
        return None
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='candidate_drafts'").fetchone():
        return None
    cutoff = now - max_age
    rows = db.execute(
        """SELECT cd.job_id AS editorial_id, cd.name, cd.created_at,
                  ej.state AS ed_state, er.evaluation,
                  ij.id AS inv_id, ij.state AS inv_state, ir.report,
                  bc.result AS copy_result
           FROM candidate_drafts cd
           JOIN editorial_jobs ej ON ej.id=cd.job_id
           LEFT JOIN editorial_results er ON er.job_id=ej.id
           LEFT JOIN investigation_jobs ij ON ij.id=(
               SELECT max(id) FROM investigation_jobs WHERE editorial_id=ej.id
           )
           LEFT JOIN investigation_reports ir ON ir.job_id=ij.id
           LEFT JOIN bot_post_copies bc ON bc.job_id=ij.id
           WHERE cd.job_id IS NOT NULL AND cd.created_at>=?
           ORDER BY cd.id DESC LIMIT 15""",
        (cutoff,),
    ).fetchall()
    for row in rows:
        eid = row["editorial_id"]
        prev = db.execute("SELECT stage FROM bot_idea_alerts WHERE job_id=?", (eid,)).fetchone()
        prev_stage = prev[0] if prev else None
        stage = None
        summary = ""
        inv_id = row["inv_id"]
        if row["copy_result"]:
            try:
                copy = json.loads(row["copy_result"])
            except (TypeError, ValueError):
                copy = {}
            if copy.get("telegram_fa") and prev_stage != "ready":
                stage = "ready"
                summary = copy.get("title") or row["name"]
        elif row["ed_state"] == "done" and prev_stage is None:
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
            db.execute(
                """INSERT INTO bot_idea_alerts(job_id, stage, alerted_at) VALUES (?,?,?)
                   ON CONFLICT(job_id) DO UPDATE SET stage=excluded.stage, alerted_at=excluded.alerted_at""",
                (eid, stage, now),
            )
        return {
            "editorial_id": eid,
            "inv_id": inv_id,
            "stage": stage,
            "name": row["name"],
            "summary": summary,
        }
    return None
