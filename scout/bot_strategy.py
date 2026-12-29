"""Private owner settings and confirmation pages."""
import json
import time

from . import strategy, style_learning
from .bot_language import language, tr
from .control import transaction
from .editorial_store import EditorialStore
from .investigation_store import InvestigationStore
from .local import ScoutError


def local(en, fa):
    return fa if language.get() == "fa" else en


LABELS = {
    "priorities": ("Prioritize", "اولویت‌ها"),
    "depriorities": ("Avoid", "کم‌اهمیت‌ها"),
    "relevance": ("Relevance", "ارتباط با مخاطب"),
    "usefulness": ("Usefulness", "کاربردی بودن"),
    "depth": ("Initial depth", "عمق اولیه"),
    "max_depth": ("Max depth", "حداکثر عمق"),
    "evidence": ("Evidence requirements", "شرایط مدارک"),
    "x": ("X style", "لحن ایکس"),
    "telegram": ("Telegram style", "لحن تلگرام"),
}
INPUTS = (*strategy.FIELDS, *strategy.STYLES, "add_x", "add_feed")


def label(field):
    return local(*LABELS[field])


def edit_preferences(db, owner, parts):
    back = [("Learn from edits", "strategy:edits")]
    if len(parts) == 4:
        style_learning.apply(db, owner, parts[2], parts[3])
        return tr("Writing preference saved."), [back, [("🎯 Behavior & strategy", "strategy")]]
    suggestions = style_learning.suggestions(db, owner)

    def title(field):
        platform = "Telegram" if style_learning.platform(field) == "telegram" else "X"
        return f"{tr(platform)} · {tr('Persian' if field.endswith('fa') else 'English')}"

    if len(parts) == 2:
        body = tr("Learn from edits") + "\n\n" + tr(
            "Scout looks for repeated formatting changes in distinct drafts you saved, then suggests a preference for that platform and language.")
        if not suggestions:
            body += "\n\n" + tr("No recurring change yet. Save similar changes on at least two distinct drafts.")
        return body, [[(title(field), f"strategy:edits:{field}")] for field in suggestions] + [
            [("🎯 Behavior & strategy", "strategy")]]
    field = parts[2]
    option = suggestions.get(field)
    if not option:
        raise ScoutError("Open a fresh preview.")
    lines = [title(field)]
    for rule, count in option["rules"]:
        lines.append(tr("{0} of {1} edited drafts", count, option["samples"]) + "\n" + tr(rule))
    rows = []
    if option["fits"]:
        lines.extend([tr("Current") + "\n" + option["old"], tr("Proposed") + "\n" + option["new"]])
        rows.append([("Apply writing preference", f"strategy:edits:{field}:{option['token']}")])
    else:
        lines.append(tr("Your style instructions are near the size limit. You can incorporate the suggestion in the style editor."))
        rows.append([(label(style_learning.platform(field)), f"strategy:{style_learning.platform(field)}")])
    return "\n\n".join(lines), [*rows, back]


def prompt(field):
    if field == "add_x":
        return local("Reply with an X handle, e.g. @example", "نام حساب ایکس را بفرستید، مثل @example")
    if field == "add_feed":
        return local("Reply with the HTTPS feed URL.", "لینک HTTPS خوراک را بفرستید.")
    if field not in INPUTS:
        raise ValueError
    return label(field) + "\n" + local(
        "Reply with the complete replacement in Persian or English. Review before applying.",
        "متن کامل جایگزین را به فارسی یا انگلیسی بفرستید. پیش از ثبت آن را بررسی می‌کنید.")


def remember(db, owner, message, field):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS strategy_replies (
            owner INTEGER, message INTEGER, field TEXT, expires REAL, PRIMARY KEY(owner,message))""")
        db.execute("DELETE FROM strategy_replies WHERE owner=? OR expires<unixepoch()", (owner,))
        db.execute("INSERT INTO strategy_replies VALUES (?,?,?,?)", (owner, message, field, time.time()+900))


def reply_field(db, owner, message):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='strategy_replies'").fetchone():
        return None
    row = db.execute("SELECT field FROM strategy_replies WHERE owner=? AND message=? AND expires>unixepoch()",
                     (owner, message)).fetchone()
    return row[0] if row else None


def active_field(db, owner, expected=None):
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='strategy_replies'").fetchone():
        return None
    row = db.execute("SELECT field FROM strategy_replies WHERE owner=? AND expires>unixepoch() ORDER BY expires DESC LIMIT 1",
                     (owner,)).fetchone()
    if not row:
        return None
    if expected is not None and row[0] != expected:
        return None
    return row[0]


def page(db, owner, action):
    strategy.initialize(db)
    store = EditorialStore(db)
    rules = store.rules()
    back = [(local("‹ Strategy", "‹ راهبرد"), "strategy"), ("Menu", "home")]
    if action == "strategy":
        cfg = InvestigationStore(db).settings()
        body = local(
            f"🎯 Strategy · v{rules.version}\n\nNew items use the active profile. Queued items keep their original rules.\n\nAutomatic checks require a reviewable idea, relevance ≥ {cfg['relevance']} and usefulness ≥ {cfg['usefulness']}. Recommendations still require evidence.",
            f"🎯 راهبرد · نسخهٔ {rules.version}\n\nقوانین جدید برای ایده‌های تازه است. موارد در صف با قوانین قبلی بررسی می‌شوند.\n\nبرای تحقیق خودکار، ایده باید ارزش بررسی داشته باشد، امتیاز ارتباط حداقل {cfg['relevance']} و کاربرد حداقل {cfg['usefulness']} باشد. ارسال پیشنهاد همچنان به مدرک نیاز دارد.")
        rows = [[(label(key), "strategy:"+key) for key in group]
                for group in (strategy.FIELDS, strategy.SCORES[:2], strategy.SCORES[2:], strategy.STYLES)]
        rows.append([(label("evidence"), "strategy:evidence")])
        rows.append([("Learn from edits", "strategy:edits")])
        rows.append([("Editorial memory", "memory"), (local("History", "تاریخچه"), "strategy:history")])
        for row in db.execute("""SELECT id,field FROM strategy_changes WHERE state='pending'
                AND base=? AND owner=? ORDER BY id DESC""", (rules.version, owner)):
            rows.append([("⏳ " + label(row["field"]), f"strategy:view:{row['id']}")])
        return body, [*rows, [("Settings","settings"), ("Menu","home")]]
    parts = action.split(":")
    key = parts[1]
    if key == "edits":
        if len(parts) not in (2,3,4) or (len(parts)>2 and parts[2] not in style_learning.FIELDS):
            raise ValueError
        return edit_preferences(db, owner, parts)
    if key in LABELS:
        value = strategy.current(db, key)
        body = label(key) + "\n\n" + tr(value)
        if key == "evidence":
            other = "standard" if value == "strict" else "strict"
            body = label(key) + " · " + tr(value) + local(
                "\n\nStrict adds a requirement for scheduled alerts. Every claim must have direct official support, with no open questions. Standard uses the existing source-specific checks.",
                "\n\nدر حالت سخت‌گیرانه، پیشنهاد زمان‌بندی‌شده برای هر ادعا به مدرک مستقیم رسمی نیاز دارد و نباید پرسش بازی باقی بماند. حالت عادی از قواعد فعلی هر منبع استفاده می‌کند.")
            return body, [[(tr(other), f"strategy:set:evidence:{other}")],back]
        if key in strategy.SCORES:
            choices = (1,2,3,4,5,6) if "depth" in key else (50,60,65,70,75,80,85,90,95)
            if "depth" in key:
                body += local("\n\nScheduled runs still use one round and up to one page, two for offers.",
                              "\n\nبررسی زمان‌بندی‌شده یک دور و یک صفحه است؛ برای پیشنهادهای قیمت تا دو صفحه.")
            buttons = [(str(n), f"strategy:set:{key}:{n}") for n in choices if str(n) != value]
            return body, [buttons[i:i+3] for i in range(0,len(buttons),3)] + [back]
        return body, [[(local("Edit", "ویرایش"), "input:"+key)], back]
    if key == "history":
        rows = [[(f"v{v['version']} · {v['priorities'][:32]}", f"strategy:version:{v['version']}")]
                for v in store.profiles.versions() if v["version"] >= 2]
        for row in db.execute("""SELECT id,field FROM strategy_changes WHERE state='applied'
                AND field NOT IN ('priorities','depriorities') ORDER BY id DESC LIMIT 12"""):
            rows.append([(local("Undo", "بازگردانی") + f" #{row['id']} · " + label(row["field"]),
                          f"strategy:undo:{row['id']}")])
        return local("Select a version to inspect or restore.", "نسخه‌ای را برای مشاهده یا بازگردانی انتخاب کنید."), rows+[back]
    if key in ("version", "restore"):
        version = int(parts[2])
        row = db.execute("SELECT * FROM editorial_rules WHERE version=? AND version>=2", (version,)).fetchone()
        if not row:
            raise ValueError
        if key == "restore":
            with transaction(db):
                if store.profiles.active() != int(parts[3]):
                    raise ScoutError("Open a fresh preview.")
                store.profiles._activate(version, rules.version, "rollback", owner)
            return page(db, owner, "strategy")
        rows = [] if version == rules.version else [[(local("Restore", "بازگردانی"), f"strategy:restore:{version}:{rules.version}")]]
        return f"v{version}\n\n{row['priorities']}\n\n{row['depriorities']}", rows+[back]
    if key == "set" and parts[2] in (*strategy.SCORES, "evidence"):
        number = strategy.propose(db, owner, parts[2], parts[3])
    elif key == "undo":
        row = db.execute("SELECT * FROM strategy_changes WHERE id=? AND state='applied'", (int(parts[2]),)).fetchone()
        if not row:
            raise ValueError
        number = strategy.propose(db, owner, row["field"], row["previous"])
    else:
        number = int(parts[2])
    if key == "apply":
        strategy.apply(db, owner, number)
        return page(db, owner, "strategy")
    item = strategy.pending(db, owner, number)
    if key == "cancel":
        with db:
            db.execute("UPDATE strategy_changes SET state='cancelled' WHERE id=?", (number,))
        return page(db, owner, "strategy")
    if key == "test" and item["field"] in strategy.FIELDS:
        with db:
            db.execute("UPDATE strategy_changes SET trial='queued' WHERE id=? AND trial IS NULL", (number,))
        item = strategy.pending(db, owner, number)
    body = label(item["field"]) + "\n\n" + local("Current", "فعلی") + "\n" + item["previous"]
    body += "\n\n" + local("Proposed", "پیشنهادی") + "\n" + item["proposed"]
    if item["field"] == "evidence":
        body = label("evidence") + "\n" + tr(item["previous"]) + " → " + tr(item["proposed"])
    rows = []
    if item["field"] in strategy.SCORES[:2]:
        total, before, after = strategy.preview_scores(db, item["field"], item["proposed"])
        body += local(f"\n\nLast {total} decisions passing score filters · {before} → {after}",
                      f"\n\nاز {total} ارزیابی اخیر، تعداد واجد حد نصاب · {before} ← {after}")
    if item["field"] in strategy.FIELDS:
        if item["result"]:
            job, old, a, b, new, c, d = json.loads(item["result"])
            body += local("\n\nTrial · Relevance / Usefulness", "\n\nآزمایش · ارتباط / کاربرد")
            body += f"\n#{job} · {tr(old)} {a}/{b} → {tr(new)} {c}/{d}"
        elif item["trial"]:
            body += "\n\n" + tr(item["trial"])
            if item["trial"] in ("interrupted","failed","unavailable"):
                body += local(" · Edit again to request another test.", " · برای آزمایش دوباره، متن را مجدداً ویرایش کنید.")
            rows.append([("Refresh", f"strategy:view:{number}")])
        else:
            rows.append([(local("Test on one recent item · 1 Codex call", "آزمایش روی یک ایده · ۱ تماس کدکس"),
                          f"strategy:test:{number}")])
    rows.append([(local("Apply changes", "اعمال تغییرات"), f"strategy:apply:{number}"),
                 ("Cancel", f"strategy:cancel:{number}")])
    return body, rows+[back]
