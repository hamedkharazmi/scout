"""Deterministic feedback analysis and explicit editorial profile activation."""

import json
import time

from .control import transaction
from .editorial_memory import json_text
from .local import ScoutError
from .providers import MAX_RULE

# These are candidate changes for operator review. They are never applied by the analyzer.
GUIDANCE = {
    "approve": ("priorities", "Favor concrete workflows with a documented practical benefit and a usable next step.",
                "Approved examples offer a positive editorial signal.",
                "A focus on immediate use may underweight foundational ideas."),
    "reject": ("depriorities", "Deprioritize candidates that offer no concrete benefit or action for the reader.",
               "Explicit rejections are an editorial signal.",
               "A narrower practical standard can miss exploratory discoveries."),
    "not_interesting": ("depriorities", "Deprioritize repetitive or generic coverage when it adds no practical detail.",
                        "The operator marked items as uninteresting.",
                        "Unusual introductory material may be undervalued."),
    "already_known": ("priorities", "For familiar tools, look for a meaningful feature, technique, or material change before recommending coverage.",
                      "Already-known feedback indicates redundant coverage.",
                      "Familiar tools may still be useful to new readers."),
    "misleading": ("depriorities", "Flag unsupported product, cost, or performance claims for verification before recommending them.",
                   "The operator flagged potentially misleading claims.",
                   "Additional verification can delay coverage of early releases."),
    "needs_research": ("priorities", "Route promising discoveries with missing evidence to investigation and identify the evidence needed.",
                       "Requests for more research indicate uncertainty rather than editorial rejection.",
                       "A broader investigation queue can consume more research capacity."),
    "hands_on": ("priorities", "Distinguish documentation from claims that require a hands-on check and state what to test.",
                 "The operator requested hands-on verification.",
                 "Testing requirements may slow review of otherwise useful discoveries."),
}


class EditorialProfiles:
    def __init__(self, db):
        self.db = db

    def versions(self, limit=20):
        return [dict(row) for row in self.db.execute("""SELECT version, priorities, depriorities,
            version = (SELECT active_profile FROM memory_settings WHERE id=1) AS active
            FROM editorial_rules ORDER BY version DESC LIMIT ?""", (limit,))]

    def propose(self):
        with transaction(self.db):
            cfg = self.db.execute("SELECT * FROM memory_settings WHERE id=1").fetchone()
            pending = self.db.execute("SELECT id FROM memory_proposals WHERE state='pending'").fetchone()
            if pending:
                return pending[0], False
            bounds = self.db.execute("""SELECT count(*) AS n, max(id) AS through FROM memory_feedback WHERE id > ?""",
                                     (cfg["proposal_cursor"],)).fetchone()
            if bounds["n"] < cfg["feedback_threshold"]:
                raise ScoutError(f"Received {bounds['n']} of {cfg['feedback_threshold']} new feedback entries.")
            # The gate counts append-only entries. Repeated corrections to one subject get one vote per operator.
            current = self.db.execute("""SELECT action, count(*) AS n FROM memory_feedback m
                WHERE id > ? AND id <= ? AND NOT EXISTS (
                    SELECT 1 FROM memory_feedback newer
                    WHERE newer.subject=m.subject AND newer.user_id=m.user_id AND newer.id > m.id AND newer.id <= ?
                ) GROUP BY action ORDER BY n DESC, action""",
                (cfg["proposal_cursor"], bounds["through"], bounds["through"])).fetchall()
            rules = self.db.execute("SELECT priorities,depriorities FROM editorial_rules WHERE version=?",
                                    (cfg["active_profile"],)).fetchone()
            proposed = dict(rules)
            changes = []
            for row in current:
                field, addition, reason, risk = GUIDANCE[row["action"]]
                if addition in proposed[field] or len(proposed[field]) + len(addition) + 1 > MAX_RULE:
                    continue
                examples = [item[0] for item in self.db.execute("""SELECT id FROM memory_feedback m
                    WHERE action=? AND id > ? AND id <= ? AND NOT EXISTS (
                        SELECT 1 FROM memory_feedback newer
                        WHERE newer.subject=m.subject AND newer.user_id=m.user_id AND newer.id > m.id AND newer.id <= ?
                    ) ORDER BY id DESC LIMIT 3""",
                    (row["action"], cfg["proposal_cursor"], bounds["through"], bounds["through"]))]
                proposed[field] += " " + addition
                changes.append({"field": field, "addition": addition, "reason": reason, "risk": risk,
                                "action": row["action"], "count": row["n"], "feedback_ids": examples})
                if len(changes) == 3:
                    break
            if not changes:
                raise ScoutError("This feedback window has no new suggestion that fits the current profile.")
            proposal = self.db.execute("""INSERT INTO memory_proposals(base_version,through_feedback,created_at,changes)
                VALUES (?,?,?,?)""", (cfg["active_profile"], bounds["through"], time.time(), json_text(changes))).lastrowid
            self.db.execute("UPDATE memory_settings SET proposal_cursor=? WHERE id=1", (bounds["through"],))
            return proposal, True

    def proposal(self, proposal_id):
        row = self.db.execute("SELECT * FROM memory_proposals WHERE id=?", (proposal_id,)).fetchone()
        if row is None:
            raise ScoutError("This editorial profile proposal does not exist.")
        result = dict(row)
        result["changes"] = json.loads(result["changes"])
        for change in result["changes"]:
            # The examples are for the operator. Written feedback is never inserted in a profile.
            examples = []
            for key in change["feedback_ids"]:
                item = self.db.execute("""SELECT m.id,m.origin,m.target_id,m.action,m.feedback,
                    coalesce(i.name,q.name) AS name
                    FROM memory_feedback m
                    LEFT JOIN editorial_jobs j ON m.origin='candidate' AND j.id=m.target_id
                    LEFT JOIN editorial_inputs i ON i.id=j.input_id
                    LEFT JOIN investigation_jobs q ON m.origin='investigation' AND q.id=m.target_id
                    WHERE m.id=?""", (key,)).fetchone()
                if item is not None:
                    examples.append(dict(item))
            change["examples"] = examples
        return result

    def active(self):
        return self.db.execute("SELECT active_profile FROM memory_settings WHERE id=1").fetchone()[0]

    def _activate(self, version, previous, action, actor=None):
        self.db.execute("UPDATE memory_settings SET active_profile=? WHERE id=1", (version,))
        self.db.execute("""INSERT INTO memory_profile_events(version,action,previous_version,actor_user_id,recorded_at)
            VALUES(?,?,?,?,?)""", (version, action, previous, actor, time.time()))

    def new_version(self, priorities, depriorities, action, previous, actor=None):
        version = self.db.execute("SELECT max(version)+1 FROM editorial_rules").fetchone()[0]
        self.db.execute("INSERT INTO editorial_rules VALUES (?,?,?)", (version, priorities, depriorities))
        self._activate(version, previous, action, actor)
        return version

    def approve(self, proposal_id, actor=None):
        with transaction(self.db):
            row = self.db.execute("SELECT * FROM memory_proposals WHERE id=?", (proposal_id,)).fetchone()
            if row is None or row["state"] != "pending":
                raise ScoutError("Choose a pending editorial profile proposal.")
            previous = self.active()
            if row["base_version"] != previous:
                raise ScoutError("The active profile changed. Dismiss this proposal before reviewing another.")
            rules = dict(self.db.execute("SELECT priorities,depriorities FROM editorial_rules WHERE version=?", (previous,)).fetchone())
            for item in json.loads(row["changes"]):
                rules[item["field"]] += " " + item["addition"]
            version = self.new_version(rules["priorities"], rules["depriorities"], "approved_proposal", previous, actor)
            self.db.execute("UPDATE memory_proposals SET state='approved', applied_version=? WHERE id=?", (version, proposal_id))
            return version

    def dismiss(self, proposal_id):
        with self.db:
            changed = self.db.execute("UPDATE memory_proposals SET state='dismissed' WHERE id=? AND state='pending'",
                                      (proposal_id,)).rowcount
            if not changed:
                raise ScoutError("Choose a pending editorial profile proposal.")

    def rollback(self, version):
        with transaction(self.db):
            previous = self.active()
            if self.db.execute("SELECT 1 FROM editorial_rules WHERE version=?", (version,)).fetchone() is None:
                raise ScoutError("Choose an existing editorial profile version.")
            if version != previous:
                self._activate(version, previous, "rollback")
