"""Local publication receipts. Existing send reservations remain authoritative."""
import re
import time
from urllib.parse import urlsplit

from .control import transaction
from .bot_access import Team, owner_context


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS telegram_publication_receipts (
        input_id INTEGER PRIMARY KEY REFERENCES channel_posts(input_id),
        owner INTEGER NOT NULL, report INTEGER NOT NULL, locale TEXT NOT NULL,
        text TEXT NOT NULL, confirmed_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS x_publication_receipts (
        draft INTEGER PRIMARY KEY REFERENCES x_publish_drafts(id),
        confirmed_at REAL NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS publication_bookmarks (
        id INTEGER PRIMARY KEY, owner INTEGER NOT NULL, platform TEXT NOT NULL,
        external_id TEXT NOT NULL, recorded_at REAL NOT NULL,
        UNIQUE(owner,platform,external_id))""")


def telegram_confirmed(db, input_id, owner, report, locale, text):
    db.execute("INSERT INTO telegram_publication_receipts VALUES (?,?,?,?,?,?)",
               (input_id, owner, report, locale, text, time.time()))


def x_confirmed(db, draft):
    db.execute("INSERT INTO x_publication_receipts VALUES (?,?)", (draft, time.time()))


def exists(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (name,)).fetchone())


def submitted(db, owner):
    telegram = {r[0] for r in db.execute("SELECT input_id FROM channel_posts")}
    x = set()
    if exists(db, "desk_x_previews"):
        x = {r[0] for r in db.execute("""SELECT other_j.id FROM desk_x_previews l
            JOIN x_publish_drafts d ON d.id=l.draft
            JOIN investigation_jobs j ON j.id=l.job JOIN editorial_jobs e ON e.id=j.editorial_id
            JOIN editorial_jobs other_e ON other_e.input_id=e.input_id
            JOIN investigation_jobs other_j ON other_j.editorial_id=other_e.id
            WHERE d.state IN ('published','checking','sending')""")}
    return telegram, x


def record_link(db, owner, value):
    url = urlsplit(value.strip())
    if url.scheme != "https":
        raise ValueError
    if url.netloc.casefold() == "t.me":
        match = re.fullmatch(r"/TheMissAI/([1-9][0-9]{0,18})/?", url.path,re.I)
        platform = "Telegram"
    elif url.netloc.casefold() in ("x.com", "twitter.com"):
        match = re.fullmatch(r"/The_MissAI/status/([1-9][0-9]{0,19})/?", url.path,re.I)
        platform = "X"
    else:
        raise ValueError
    if not match:
        raise ValueError
    initialize(db)
    with transaction(db):
        db.execute("INSERT OR IGNORE INTO publication_bookmarks(owner,platform,external_id,recorded_at) VALUES (?,?,?,?)",
                   (owner,platform,match[1],time.time()))


def entries(db, owner):
    from .channel_posts import destination
    from .x_publish import Drafts

    Drafts(db)
    initialize(db)
    owners = owner_context.get()
    team = Team(db)
    shared_history = bool(owners and owner in owners | team.admins())
    scope = (shared_history, owner)
    telegram = []
    if exists(db, "channel_posts"):
        telegram = db.execute("""SELECT p.input_id AS id,p.channel,p.message,
        r.text,r.locale,r.confirmed_at,r.report,r.owner AS actor
        FROM channel_posts p LEFT JOIN telegram_publication_receipts r USING(input_id)
        WHERE r.owner IS NULL OR ? OR r.owner=?""", scope).fetchall()
    linked = """LEFT JOIN desk_x_previews l ON l.draft=d.id AND l.owner=d.user_id"""
    if not exists(db, "desk_x_previews"):
        linked = "LEFT JOIN (SELECT NULL AS draft,NULL AS job,NULL AS locale,NULL AS owner) l ON 0"
    x = db.execute(f"""SELECT d.id,d.post_id,d.state,d.text,r.confirmed_at,l.job AS report,l.locale,d.user_id AS actor
        FROM x_publish_drafts d LEFT JOIN x_publication_receipts r ON r.draft=d.id
        {linked}
        WHERE (? OR d.user_id=?) AND d.state IN ('published','sending','checking')""", scope).fetchall()
    rows = []
    for item in telegram:
        value = dict(item)
        value.update(platform="Telegram", state="published" if item["message"] else "uncertain")
        rows.append(value)
    for item in x:
        value = dict(item)
        value.update(platform="X", state="published" if item["state"]=="published" else "uncertain")
        rows.append(value)
    if owner not in owners and owners:
        for row in rows:
            report = row.get("report")
            shared_report = bool(report and team.eligible("report", report))
            if report and not shared_report:
                row["report"] = None
            if row["state"] != "published" and not shared_report and (report or row["actor"] != owner):
                row["text"] = None
    channel = destination()
    known = {(r["platform"], str(r.get("message") or r.get("post_id"))) for r in rows
             if r["state"]=="published" and (r["platform"]=="X" or r.get("channel")==channel)}
    for item in db.execute("SELECT * FROM publication_bookmarks WHERE ? OR owner=?", scope):
        key = item["platform"], item["external_id"]
        if key in known:
            continue
        known.add(key)
        rows.append(dict(id=item["id"], platform=item["platform"], state="recorded",
                         confirmed_at=None, recorded_at=item["recorded_at"], external_id=item["external_id"],
                         text=None, locale=None, report=None))
    return sorted(rows, key=lambda row: (row["confirmed_at"] or row.get("recorded_at") or 0,
                                         row["platform"],row["id"]),reverse=True)
