"""Reviewer-specific lists and at-most-once completion notices."""
import json
from types import SimpleNamespace

from . import post_desk, publication_history
from .bot_language import tr, language
from .control import transaction
from .editorial_memory import EditorialMemory
from .local import ScoutError
from .source_permissions import ELIGIBLE_INPUT

ARCHIVE_FEEDBACK = "Archived from Ready posts"


def initialize(db):
    post_desk.initialize(db)
    db.execute("""CREATE TABLE IF NOT EXISTS desk_folders (
        owner INTEGER, job INTEGER REFERENCES investigation_reports(job_id) ON DELETE CASCADE,
        folder TEXT, PRIMARY KEY(owner,job))""")
    db.execute("""CREATE TABLE IF NOT EXISTS desk_notices (
        request INTEGER PRIMARY KEY REFERENCES draft_requests(id) ON DELETE CASCADE,
        state TEXT, retry REAL DEFAULT 0)""")


def folders(db, owner):
    initialize(db)
    return dict(db.execute("SELECT job,folder FROM desk_folders WHERE owner=?", (owner,)))


def move(db, owner, job, folder, *, ready=None):
    initialize(db)
    with transaction(db):
        if not any(row["id"] == job for row, _ in (post_desk.ready_reports(db, owner) if ready is None else ready)):
            raise ScoutError("Open a fresh preview.")
        if folder == "active":
            db.execute("DELETE FROM desk_folders WHERE owner=? AND job=?", (owner, job))
            # If the latest editorial feedback was our automatic archive signal, clear it on restore.
            row = db.execute("""SELECT m.id, m.subject, m.action, m.feedback
                FROM investigation_jobs j JOIN editorial_jobs e ON e.id=j.editorial_id
                JOIN memory_feedback m ON m.subject='input:'||e.input_id
                WHERE j.id=? ORDER BY m.id DESC LIMIT 1""", (job,)).fetchone()
            if row and row["action"] == "not_interesting" and row["feedback"] == ARCHIVE_FEEDBACK:
                db.execute("DELETE FROM memory_feedback WHERE id=?", (row["id"],))
                if not db.execute("SELECT 1 FROM memory_feedback WHERE subject=?", (row["subject"],)).fetchone():
                    db.execute("DELETE FROM memory_fts WHERE rowid IN (SELECT id FROM memory_examples WHERE origin='review' AND ref=?)", (row["subject"],))
                    db.execute("DELETE FROM memory_examples WHERE origin='review' AND ref=?", (row["subject"],))
        elif folder in ("saved","archived"):
            db.execute("INSERT OR REPLACE INTO desk_folders VALUES (?,?,?)", (owner, job, folder))
        else:
            raise ValueError
    if folder == "archived":
        try:
            EditorialMemory(db).record_feedback("investigation", job, owner, "not_interesting", ARCHIVE_FEEDBACK)
        except ScoutError:
            pass


def entries(db, owner, section, *, ready=None):
    flags = folders(db, owner)
    ready = {row["id"]: row for row, _ in (post_desk.ready_reports(db, owner) if ready is None else ready)}
    rows = []
    if section == "requests":
        for item in db.execute("""SELECT * FROM draft_requests WHERE owner=?
                AND created>unixepoch()-604800 ORDER BY id DESC""", (owner,)):
            if item["job"] in ready:
                status = {"answer":"Read answer","proposal":"Review revision",
                          "pending":"Codex request queued","failed":"Request failed"}[item["state"]]
                rows.append((f"#{item['job']} · {tr(status)} · {item['field']}", f"request:view:{item['id']}"))
    elif section == "recommendations":
        for row in db.execute(f"""SELECT o.job_id,i.name FROM recommendation_outbox o
                JOIN editorial_inputs i ON i.id=o.input_id
                WHERE o.user_id=? AND o.status='sent' AND {ELIGIBLE_INPUT} ORDER BY o.finished_at DESC""", (owner,)):
            job = row["job_id"]
            copy = post_desk.get_copy(db, job) if language.get() == "fa" else None
            title = copy["title"] if copy else row["name"]
            rows.append((f"#{job} · {title[:44]}", f"investigation:report:{job}"))
    else:
        telegram_submitted,x_submitted = publication_history.submitted(db,owner)
        for job, row in ready.items():
            flag = flags.get(job, "active")
            value = json.loads(row["result"] or "{}")
            if section == "review":
                targets = post_desk.route_targets(row, value)
                if flag == "archived" or all(
                    row["input_id"] in telegram_submitted if t=="Telegram" else job in x_submitted
                    for t in targets):
                    continue
            elif flag != section:
                continue
            title = value.get("title") if language.get() == "fa" else None
            action = f"backpost:{job}" if value.get("fa") else f"investigation:report:{job}"
            targets = post_desk.route_targets(row, value)
            if not value.get("fa") or (targets == ["Telegram"] and not value.get("telegram_fa")):
                title = "⏳ " + (title or row["name"])
            rows.append((f"#{job} · {(title or row['name'])[:44]}", action))
    return rows


def claim(db, allowed):
    row = db.execute("""SELECT r.id,r.owner,r.job,r.state FROM draft_requests r
        LEFT JOIN desk_notices n ON n.request=r.id
        WHERE r.kind!='manual' AND r.state IN ('answer','proposal','failed') AND r.created>unixepoch()-604800
        AND (n.state IS NULL OR (n.state='pending' AND n.retry<=unixepoch())) ORDER BY r.id LIMIT 1""").fetchone()
    if not row:
        return None
    with transaction(db):
        if not db.execute("""INSERT INTO desk_notices(request,state)
                SELECT id,'sending' FROM draft_requests WHERE id=? AND state=?
                ON CONFLICT(request) DO UPDATE SET state='sending'
                WHERE desk_notices.state='pending' AND desk_notices.retry<=unixepoch()""",
                (row["id"], row["state"])).rowcount:
            return None
        if row["owner"] not in allowed or not any(
                report["id"] == row["job"] for report, _ in post_desk.ready_reports(db, row["owner"])):
            db.execute("UPDATE desk_notices SET state='skipped' WHERE request=?", (row["id"],))
            return None
        return SimpleNamespace(id=row["id"], user_id=row["owner"], job=row["job"], state=row["state"])


def finish(db, request, state, retry_after=0):
    with db:
        db.execute("UPDATE desk_notices SET state=?,retry=unixepoch()+? WHERE request=?",
                   (state, retry_after, request))


def x_preview(db, owner, job, locale, text):
    from .x_publish import Drafts, validate_text
    validate_text(text)
    drafts = Drafts(db)
    db.execute("""CREATE TABLE IF NOT EXISTS desk_x_previews (
        owner INTEGER, job INTEGER, locale TEXT, draft INTEGER UNIQUE REFERENCES x_publish_drafts(id),
        PRIMARY KEY(owner,job))""")
    with transaction(db):
        row = db.execute("SELECT draft,locale FROM desk_x_previews WHERE owner=? AND job=?", (owner,job)).fetchone()
        if row:
            draft = drafts.get(owner,row["draft"])
            if draft["state"] == "draft" and (draft["text"] != text or locale != row["locale"]):
                db.execute("UPDATE x_publish_drafts SET text=?,version=version+1 WHERE id=?", (text,row["draft"]))
                db.execute("UPDATE desk_x_previews SET locale=? WHERE draft=?", (locale,row["draft"]))
            return drafts.get(owner,row["draft"])
        number = db.execute("INSERT INTO x_publish_drafts(user_id,text) VALUES (?,?)", (owner,text)).lastrowid
        db.execute("INSERT INTO desk_x_previews VALUES (?,?,?,?)", (owner,job,locale,number))
        return drafts.get(owner,number)


def linked_preview(db, owner, draft):
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE name='desk_x_previews'").fetchone()
                and db.execute("SELECT 1 FROM desk_x_previews WHERE owner=? AND draft=?", (owner,draft)).fetchone())


def linked_publication_attempt(db, draft):
    if not publication_history.exists(db, "desk_x_previews"):
        return False
    return db.execute("""SELECT 1 FROM desk_x_previews current
        JOIN investigation_jobs j ON j.id=current.job
        JOIN editorial_jobs e ON e.id=j.editorial_id
        JOIN editorial_jobs other_e ON other_e.input_id=e.input_id
        JOIN investigation_jobs other_j ON other_j.editorial_id=other_e.id
        JOIN desk_x_previews other ON other.job=other_j.id
        JOIN x_publish_drafts d ON d.id=other.draft
        WHERE current.draft=? AND other.draft<>current.draft
          AND d.state IN ('checking','sending','published') LIMIT 1""", (draft,)).fetchone() is not None


def check_x_preview(db, owner, draft):
    from .channel_posts import draft as render
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='desk_x_previews'").fetchone():
        return
    preview = db.execute("""SELECT p.job,p.locale,d.text,d.state FROM desk_x_previews p
        JOIN x_publish_drafts d ON d.id=p.draft WHERE p.owner=? AND p.draft=?""", (owner,draft)).fetchone()
    if preview and preview["state"] in ("draft", "checking"):
        for row, url in post_desk.ready_reports(db, owner):
            if row["id"] == preview["job"] and render(row,url,preview["locale"]) == preview["text"]:
                return
        raise ScoutError("Open a fresh preview.")

