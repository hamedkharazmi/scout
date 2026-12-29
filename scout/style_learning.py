"""Approval-gated writing suggestions from measurable changes to saved drafts."""
import hashlib
import json
import re

from . import strategy
from .local import ScoutError
from .control import transaction


FIELDS = ("fa", "en", "telegram_fa", "telegram_en")
MIN_EDITS = 2
SIGNALS = (
    ("shorter", "Keep drafts shorter when the same useful detail fits."),
    ("longer", "Give the reader more practical detail where the evidence supports it."),
    ("add_steps", "Prefer a numbered sequence when the documented workflow has clear steps."),
    ("remove_steps", "Prefer prose unless the reader needs an ordered sequence."),
    ("add_quote", "Use a final 💡 quote for a useful documented caveat or takeaway."),
    ("remove_quote", "Use plain paragraphs for closing notes unless a quote adds value."),
)


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS draft_style_edits (
        owner INTEGER NOT NULL, job INTEGER NOT NULL REFERENCES investigation_reports(job_id) ON DELETE CASCADE,
        field TEXT NOT NULL, fingerprint TEXT NOT NULL, signals TEXT NOT NULL,
        edited_at INTEGER NOT NULL DEFAULT (unixepoch()), PRIMARY KEY(owner,job,field))""")


def changes(field, before, after):
    signals = []
    delta = len(after) - len(before)
    if abs(delta) >= max(15 if field in ("fa", "en") else 35, len(before) * .2):
        signals.append("shorter" if delta < 0 else "longer")
    if field.startswith("telegram_"):
        def has_steps(text):
            return len(re.findall(r"(?m)^\s*\d+[.)٫،]\s+", text)) >= 2

        def has_quote(text):
            blocks = text.strip().split("\n\n")
            return len(blocks) >= 3 and blocks[-1].startswith("💡")

        for key, test in (("steps", has_steps), ("quote", has_quote)):
            old, new = test(before), test(after)
            if old != new:
                signals.append(f"{'add' if new else 'remove'}_{key}")
    return signals


def record(db, owner, job, field, before, after, token):
    if field not in FIELDS or not before or before == after:
        return
    db.execute("DELETE FROM draft_style_edits WHERE edited_at<unixepoch()-2592000")
    db.execute("""INSERT INTO draft_style_edits(owner,job,field,fingerprint,signals)
        VALUES (?,?,?,?,?) ON CONFLICT(owner,job,field) DO UPDATE
        SET fingerprint=excluded.fingerprint,signals=excluded.signals,edited_at=excluded.edited_at""",
        (owner, job, field, token, json.dumps(changes(field, before, after))))


def platform(field):
    return "telegram" if field.startswith("telegram_") else "x"


def suggestions(db, owner):
    from .draft_requests import fingerprint
    from .post_desk import ready_reports

    initialize(db)
    copies = {row["id"]: json.loads(row["result"]) for row, _ in ready_reports(db, owner) if row["result"]}
    styles = strategy.styles(db)
    samples = {field: [] for field in FIELDS}
    for row in db.execute("SELECT * FROM draft_style_edits WHERE owner=? AND edited_at>=unixepoch()-2592000", (owner,)):
        field = row["field"]
        value = copies.get(row["job"])
        if field in samples and value and value.get(field) and fingerprint(value, field) == row["fingerprint"]:
            samples[field].append(json.loads(row["signals"]))
    results = {}
    for field, rows in samples.items():
        if len(rows) < MIN_EDITS:
            continue
        rules = [(text, count) for key, text in SIGNALS
                 if (count := sum(key in row for row in rows)) >= MIN_EDITS and count * 2 > len(rows)]
        if not rules:
            continue
        original = styles[platform(field)]
        locale = "Persian" if field.endswith("fa") else "English"
        prefix = f"For {locale} drafts from edits: "
        sentence = prefix + " ".join(text for text, _ in rules)
        lines = [line for line in original.splitlines() if not line.startswith(prefix)]
        updated = "\n".join([*lines, sentence]).strip()
        if updated == original:
            continue
        token = hashlib.sha256(json.dumps([field, original, updated, rules, len(rows)]).encode()).hexdigest()[:16]
        results[field] = dict(old=original, new=updated, rules=rules, samples=len(rows),
                              token=token, fits=len(updated) <= 500)
    return results


def apply(db, owner, field, token):
    with transaction(db):
        option = suggestions(db, owner).get(field)
        if not option or option["token"] != token or not option["fits"]:
            raise ScoutError("Open a fresh preview.")
        key = platform(field)
        if db.execute("""SELECT 1 FROM strategy_changes
            WHERE owner=? AND field=? AND state='pending'""", (owner, key)).fetchone():
            raise ScoutError("Review or cancel your pending style change first.")
        db.execute("""INSERT INTO strategy_changes(owner,field,previous,proposed,base,state,created)
            VALUES (?,?,?,?,(SELECT active_profile FROM memory_settings),'applied',unixepoch())""",
            (owner, key, option["old"], option["new"]))
