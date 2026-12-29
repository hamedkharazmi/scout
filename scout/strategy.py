"""Owner-reviewed changes and isolated scoring previews."""
import json
import time

from .control import transaction
from .editorial_store import EditorialStore, Work
from .investigation_store import InvestigationStore
from .local import ScoutError
from .providers import EvaluationInput, ProviderError, Rules
from .source_permissions import ELIGIBLE_INPUT
from .bot_access import Team

FIELDS = ("priorities", "depriorities")
STYLES = ("x", "telegram")
SCORES = ("relevance", "usefulness", "depth", "max_depth")
DEFAULTS = {
    "x": "Start with a punchy Persian benefit hook + emoji (🤯/😳/⚡) and highlight 'رایگان' when verified free. "
         "Add 2–4 short • bullets (exact free quota, RAM, catches) and optional save CTA. Start every Persian line with a Persian word for RTL. 180–265 chars, no URL.",
    "telegram": "Use '📰 خبر | ...' for AI news (reserve '⚡️ خبر فوری' only for urgent time-limited drops) or bold outcome headline + emoji, calling out 'رایگان' when verified free. "
                "Fluent Persian, 🔹 bullets, `code` pills, > quote for highlights/catches, >> expandable quote, 2-3 hashtags. Start every Persian line in Persian.",
}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS strategy_changes (
        id INTEGER PRIMARY KEY, owner INTEGER, field TEXT, previous TEXT, proposed TEXT,
        base INTEGER, state TEXT, created REAL, trial TEXT, result TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS archived_feeds (
        source INTEGER PRIMARY KEY REFERENCES feed_sources(id))""")


def styles(db):
    initialize(db)
    result = DEFAULTS.copy()
    for field in STYLES:
        row = db.execute("""SELECT proposed FROM strategy_changes
            WHERE field=? AND state='applied' ORDER BY id DESC LIMIT 1""", (field,)).fetchone()
        if row:
            result[field] = row[0]
    return result


def evidence_mode(db):
    initialize(db)
    row = db.execute("""SELECT proposed FROM strategy_changes
        WHERE field='evidence' AND state='applied' ORDER BY id DESC LIMIT 1""").fetchone()
    return row[0] if row else "standard"


def current(db, field):
    if field == "evidence":
        return evidence_mode(db)
    if field in STYLES:
        return styles(db)[field]
    if field in SCORES:
        return str(InvestigationStore(db).settings()[field])
    if field in FIELDS:
        return getattr(EditorialStore(db).rules(), field)
    raise ValueError


def propose(db, owner, field, text):
    initialize(db)
    text = text.strip()
    if field == "evidence" and text not in ("standard", "strict"):
        raise ValueError
    if not text or len(text) > (1500 if field in FIELDS else 500):
        raise ValueError
    with transaction(db):
        old = current(db, field)
        if field in SCORES:
            depth = field in ("depth", "max_depth")
            if not (1 if depth else 0) <= int(text) <= (6 if depth else 100):
                raise ValueError
        base = EditorialStore(db).rules().version
        db.execute("""UPDATE strategy_changes SET state='cancelled'
            WHERE owner=? AND field=? AND state='pending'""", (owner, field))
        return db.execute("""INSERT INTO strategy_changes(owner,field,previous,proposed,base,state,created)
            VALUES(?,?,?,?,?,'pending',?)""", (owner, field, old, text, base, time.time())).lastrowid


def pending(db, owner, number):
    row = db.execute("""SELECT * FROM strategy_changes WHERE id=? AND owner=? AND state='pending'""",
                     (number, owner)).fetchone()
    if (not row or row["previous"] != current(db, row["field"]) or
            row["base"] != EditorialStore(db).rules().version):
        raise ScoutError("Open a fresh preview.")
    return row


def apply(db, owner, number):
    with transaction(db):
        row = pending(db, owner, number)
        field, value = row["field"], row["proposed"]
        if field in FIELDS:
            store = EditorialStore(db)
            rules = store.rules()
            store.profiles.new_version(value if field == "priorities" else rules.priorities,
                                       value if field == "depriorities" else rules.depriorities,
                                       "manual_edit", rules.version, owner)
        elif field in SCORES:
            settings = InvestigationStore(db).settings()
            settings[field] = int(value)
            if settings["depth"] > settings["max_depth"]:
                raise ScoutError("Initial research depth cannot exceed maximum research depth.")
            db.execute(f"UPDATE investigation_settings SET {field}=? WHERE id=1", (int(value),))
        db.execute("UPDATE strategy_changes SET state='applied' WHERE id=?", (number,))


def preview_scores(db, field, value):
    settings = InvestigationStore(db).settings()
    proposed = dict(settings, **{field: int(value)})
    counts = [0, 0]
    rows = db.execute(f"""SELECT r.evaluation FROM editorial_results r JOIN editorial_jobs e ON e.id=r.job_id
        JOIN editorial_inputs i ON i.id=e.input_id WHERE e.rule_version>=2 AND {ELIGIBLE_INPUT}
        ORDER BY e.id DESC LIMIT 20""").fetchall()
    for row in rows:
        result = json.loads(row[0])
        for index, config in enumerate((settings, proposed)):
            if (result["next_action"] in ("investigate", "review")
                    and result["relevance_score"] >= config["relevance"]
                    and result["usefulness_score"] >= config["usefulness"]):
                counts[index] += 1
    return len(rows), *counts


async def trial(editorial, provider, owner):
    """One explicit request, one scoped item, no editorial or research state changes."""
    db = editorial.db
    initialize(db)
    if not provider.gate.available() or not editorial.status()["enabled"]:
        return
    with transaction(db):
        # The scheduler holds the exclusive worker lock. An earlier process may
        # have exited after dispatch, so never retry that call automatically.
        db.execute("UPDATE strategy_changes SET trial='interrupted' WHERE trial='running'")
        admins = Team(db).admins()
        actors = sorted(admins | {owner})
        placeholders = ",".join("?" for _ in actors)
        row = db.execute(f"""SELECT * FROM strategy_changes WHERE owner IN ({placeholders}) AND state='pending'
            AND trial='queued' AND base=(SELECT active_profile FROM memory_settings)
            AND field IN ('priorities','depriorities') ORDER BY id LIMIT 1""", actors).fetchone()
        if not row:
            return
        trial_scope = "AND i.provenance='independent_fixture'" if row["owner"] != owner else ""
        query = f"""SELECT j.id,i.text,r.evaluation FROM editorial_jobs j JOIN editorial_inputs i ON i.id=j.input_id
            JOIN editorial_results r ON r.job_id=j.id WHERE j.rule_version=? AND {editorial.source_scope}
            AND i.provenance IN ('authorized_feed','independent_fixture') AND {ELIGIBLE_INPUT} {trial_scope}
            ORDER BY j.id DESC LIMIT 1"""
        args = (row["base"], *editorial.args)
        example = db.execute(query, args).fetchone()
        db.execute("UPDATE strategy_changes SET trial=? WHERE id=?",
                   ("running" if example else "unavailable", row["id"]))
        if not example:
            return
        rules = editorial.rules()
        proposed = Rules(rules.version, row["proposed"] if row["field"] == "priorities" else rules.priorities,
                         row["proposed"] if row["field"] == "depriorities" else rules.depriorities)
        work = Work(example["id"], 0, 0, "preview", EvaluationInput(example["text"], proposed), 0)
        packet = editorial.batch_payloads([work])[0]

    def eligible():
        return ((row["owner"] == owner or row["owner"] in Team(db).admins()) and
                editorial.status()["enabled"] and editorial.rules() == rules and
                db.execute(query, args).fetchone() == example and
                db.execute("SELECT state FROM strategy_changes WHERE id=?", (row["id"],)).fetchone()[0] == "pending"
                and packet.text == example["text"] + editorial.documentation_context(example["id"]))

    status, result = "failed", None
    try:
        with provider.gate.eligibility(eligible):
            if eligible():
                new = (await provider.evaluate(packet)).evaluation
                old = json.loads(example["evaluation"])
                if eligible():
                    result = json.dumps([example["id"], old["next_action"], old["relevance_score"],
                                         old["usefulness_score"], new.next_action, new.relevance_score,
                                         new.usefulness_score])
                    status = "done"
    except ProviderError as error:
        if error.code == "deferred":
            status = "queued"
    finally:
        with db:
            db.execute("UPDATE strategy_changes SET trial=?,result=? WHERE id=? AND state='pending'",
                       (status, result, row["id"]))
