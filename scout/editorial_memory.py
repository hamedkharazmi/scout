"""Local editorial examples and bounded retrieval for independently authored inputs."""

import json
import sqlite3
import time
from collections import defaultdict

from .control import transaction
from .local import ScoutError
from .memory_content import (
    ACCOUNT, LINK, candidate_features, feature_data, keywords, read_import, remove_links, text_digest, valid_string,
)

FEEDBACK_LABELS = {
    "approve": "Approve",
    "reject": "Reject",
    "needs_research": "Needs more research",
    "already_known": "Already known",
    "not_interesting": "Not interesting",
    "misleading": "Misleading claim",
    "hands_on": "Hands on",
}
NEGATIVE = frozenset({"reject", "not_interesting", "already_known", "misleading"})

MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    active_profile INTEGER REFERENCES editorial_rules(version),
    example_limit INTEGER NOT NULL DEFAULT 4,
    item_budget INTEGER NOT NULL DEFAULT 560,
    batch_budget INTEGER NOT NULL DEFAULT 2200,
    feedback_threshold INTEGER NOT NULL DEFAULT 25,
    proposal_cursor INTEGER NOT NULL DEFAULT 0,
    legacy_migrated INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO memory_settings (id) VALUES (1);
CREATE TABLE IF NOT EXISTS memory_x_posts (
    post_id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    url TEXT NOT NULL,
    published_at TEXT NOT NULL,
    conversation_id TEXT,
    reply_to_id TEXT,
    links TEXT NOT NULL,
    categories TEXT NOT NULL,
    benefits TEXT NOT NULL,
    entities TEXT NOT NULL,
    collected_at TEXT,
    imported_at REAL NOT NULL,
    account TEXT NOT NULL,
    provenance TEXT NOT NULL CHECK (provenance = 'owner_supplied_x_json')
);
CREATE TABLE IF NOT EXISTS memory_x_metrics (
    post_id TEXT NOT NULL REFERENCES memory_x_posts(post_id),
    collected_at TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (post_id, collected_at)
);
CREATE TABLE IF NOT EXISTS memory_examples (
    id INTEGER PRIMARY KEY,
    origin TEXT NOT NULL,
    ref TEXT NOT NULL,
    label TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    features TEXT NOT NULL,
    UNIQUE(origin, ref)
);
CREATE TABLE IF NOT EXISTS memory_example_posts (
    example_id INTEGER NOT NULL REFERENCES memory_examples(id) ON DELETE CASCADE,
    post_id TEXT NOT NULL REFERENCES memory_x_posts(post_id),
    PRIMARY KEY (example_id, post_id)
);
CREATE TABLE IF NOT EXISTS memory_keys (
    example_id INTEGER NOT NULL REFERENCES memory_examples(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (kind, value, example_id)
);
CREATE INDEX IF NOT EXISTS memory_keys_example ON memory_keys(example_id);
CREATE TABLE IF NOT EXISTS memory_feedback (
    id INTEGER PRIMARY KEY,
    origin TEXT NOT NULL CHECK (origin IN ('candidate', 'investigation')),
    target_id INTEGER NOT NULL,
    subject TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    action TEXT NOT NULL,
    feedback TEXT,
    decided_at REAL NOT NULL,
    legacy_id INTEGER,
    UNIQUE(origin, legacy_id)
);
CREATE INDEX IF NOT EXISTS memory_feedback_subject ON memory_feedback(subject, id DESC);
CREATE INDEX IF NOT EXISTS memory_feedback_target ON memory_feedback(origin, target_id, id DESC);
CREATE TABLE IF NOT EXISTS memory_proposals (
    id INTEGER PRIMARY KEY,
    base_version INTEGER NOT NULL REFERENCES editorial_rules(version),
    through_feedback INTEGER NOT NULL REFERENCES memory_feedback(id),
    created_at REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    changes TEXT NOT NULL,
    applied_version INTEGER REFERENCES editorial_rules(version)
);
CREATE TABLE IF NOT EXISTS memory_profile_events (
    id INTEGER PRIMARY KEY,
    version INTEGER NOT NULL REFERENCES editorial_rules(version),
    action TEXT NOT NULL,
    previous_version INTEGER REFERENCES editorial_rules(version),
    actor_user_id INTEGER,
    recorded_at REAL NOT NULL
);
"""


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def context_cost(value):
    # UTF-8 bytes provide a conservative budget proxy without a tokenizer dependency.
    # Use the same non-ASCII and escaping behavior as the actual Codex prompt.
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8")) if value else 0


class EditorialMemory:
    def __init__(self, db):
        self.db = db

    def initialize(self):
        self.db.executescript(MEMORY_SCHEMA)
        rebuild = not self.fts_available()
        try:
            self.db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(terms, tokenize='unicode61')")
        except sqlite3.OperationalError as error:
            if "no such module: fts5" not in str(error):
                raise
        with transaction(self.db):
            if rebuild and self.fts_available():
                for row in self.db.execute("SELECT id,features FROM memory_examples").fetchall():
                    self._write_fts(row["id"], json.loads(row["features"]))
            self.db.execute("""UPDATE memory_settings SET active_profile = (SELECT max(version) FROM editorial_rules)
                WHERE id = 1 AND active_profile IS NULL""")
            if self.settings()["legacy_migrated"]:
                return
            self._migrate_feedback()
            self.db.execute("UPDATE memory_settings SET legacy_migrated = 1 WHERE id = 1")

    def settings(self):
        return dict(self.db.execute("SELECT * FROM memory_settings WHERE id = 1").fetchone())

    def configure(self, **values):
        bounds = {"example_limit": (0, 12), "item_budget": (0, 4000), "batch_budget": (0, 12000),
                  "feedback_threshold": (1, 1000)}
        if any(key not in bounds or not bounds[key][0] <= value <= bounds[key][1] for key, value in values.items()):
            raise ScoutError("Use 0–12 examples, 0–4000 item budget, 0–12000 batch budget, or 1–1000 feedback entries.")
        with self.db:
            for key, value in values.items():
                self.db.execute(f"UPDATE memory_settings SET {key} = ? WHERE id = 1", (value,))

    def status(self):
        settings = self.settings()
        counts = self.db.execute("""SELECT
            (SELECT count(*) FROM memory_x_posts) AS posts,
            (SELECT count(*) FROM memory_examples WHERE origin = 'published') AS published_examples,
            (SELECT count(*) FROM memory_examples WHERE label = 'approve') AS approved_examples,
            (SELECT count(*) FROM memory_examples WHERE label IN ('reject','already_known','not_interesting','misleading')) AS negative_examples,
            (SELECT count(*) FROM memory_feedback WHERE id > ?) AS new_feedback,
            (SELECT max(id) FROM memory_proposals WHERE state = 'pending') AS pending_proposal""", (settings["proposal_cursor"],))
        return {**settings, **dict(counts.fetchone()), "fts5": self.fts_available()}

    def fts_available(self):
        try:
            self.db.execute("SELECT rowid FROM memory_fts LIMIT 0")
            return True
        except sqlite3.OperationalError as error:
            if "no such table: memory_fts" in str(error) or "no such module: fts5" in str(error):
                return False
            raise

    def import_x(self, payload):
        rows = read_import(payload)
        added, snapshots, updates = 0, 0, 0
        with transaction(self.db):
            for item in rows:
                identifier, text, url, published, conversation, reply, links, categories, benefits, entities, stamp, metrics = item
                row = self.db.execute("SELECT * FROM memory_x_posts WHERE post_id = ?", (identifier,)).fetchone()
                if row is None:
                    self.db.execute("""INSERT INTO memory_x_posts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?, 'owner_supplied_x_json')""",
                                    (identifier, text, url, published, conversation, reply, json_text(links), json_text(categories),
                                     json_text(benefits), json_text(entities), stamp, time.time(), ACCOUNT))
                    added += 1
                else:
                    if row["text"] != text or row["published_at"] != published or any(
                        old and new and old != new for old, new in ((row["reply_to_id"], reply), (row["conversation_id"], conversation))
                    ):
                        raise ScoutError(f"Archive contains conflicting original data for post {identifier}.")
                    merged = [json_text(list(dict.fromkeys([*json.loads(row[key]), *items])))
                              for key, items in zip(("links", "categories", "benefits", "entities"), (links, categories, benefits, entities))]
                    changed = (row["conversation_id"] or conversation, row["reply_to_id"] or reply, *merged,
                               max(filter(None, (stamp, row["collected_at"])), default=None))
                    if changed != tuple(row[key] for key in ("conversation_id", "reply_to_id", "links", "categories", "benefits", "entities", "collected_at")):
                        self.db.execute("""UPDATE memory_x_posts SET conversation_id=?, reply_to_id=?, links=?,
                            categories=?, benefits=?, entities=?, collected_at=? WHERE post_id=?""", (*changed, identifier))
                        updates += 1
                if metrics:
                    self.db.execute("""INSERT INTO memory_x_metrics VALUES (?,?,?)
                        ON CONFLICT(post_id,collected_at) DO UPDATE SET data=excluded.data WHERE data!=excluded.data""",
                                    (identifier, stamp, json_text(dict(sorted(metrics.items())))))
                    snapshots += self.db.execute("SELECT changes()").fetchone()[0]
            if added or updates:
                self._index_threads()
        return {"new_posts": added, "updated_posts": updates, "metric_changes": snapshots,
                "published_examples": self.status()["published_examples"]}

    def _index_threads(self):
        posts = {row["post_id"]: row for row in self.db.execute("SELECT * FROM memory_x_posts ORDER BY published_at, length(post_id), post_id")}
        groups = defaultdict(list)
        roots = {}
        for post_id in posts:
            node = post_id
            seen = set()
            while node in posts and node not in roots:
                if node in seen:
                    raise ScoutError("An imported thread has a reply cycle.")
                seen.add(node)
                current = posts[node]
                if current["conversation_id"] or not current["reply_to_id"]:
                    roots[node] = current["conversation_id"] or node
                    break
                node = current["reply_to_id"]
            root = roots.get(node, node)
            roots.update(dict.fromkeys(seen, root))
            groups[root].append(posts[post_id])
        kept = set()
        for root, rows in groups.items():
            if root not in posts:
                continue
            root_post = posts[root]
            ordered = [root_post, *(row for row in rows if row["post_id"] != root)]
            substantive = [row for row in ordered if keywords(remove_links(row["text"]))]
            if not substantive:
                continue
            body = "\n".join(row["text"][:1200] for row in substantive[:16])
            declared, entities, links, benefits = [], [], [], []
            for row in ordered:
                declared.extend(json.loads(row["categories"]))
                entities.extend(json.loads(row["entities"]))
                benefits.extend(json.loads(row["benefits"]))
                links.extend([row["url"], *json.loads(row["links"]), *LINK.findall(row["text"])])
            if benefits:
                body += "\n" + " ".join(dict.fromkeys(benefits))[:1800]
            title = " ".join(remove_links(substantive[0]["text"]).split())[:100]
            features = feature_data(body, title, declared, entities, links)
            features["digests"] = list(dict.fromkeys(filter(None, (text_digest(row["text"]) for row in substantive))))
            example_id = self._index("published", root, "published", title, body, features)
            self.db.execute("DELETE FROM memory_example_posts WHERE example_id = ?", (example_id,))
            self.db.executemany("INSERT INTO memory_example_posts VALUES (?,?)",
                                ((example_id, row["post_id"]) for row in ordered))
            kept.add(root)
        for row in self.db.execute("SELECT id, ref FROM memory_examples WHERE origin = 'published'").fetchall():
            if row["ref"] not in kept:
                if self.fts_available():
                    self.db.execute("DELETE FROM memory_fts WHERE rowid = ?", (row["id"],))
                self.db.execute("DELETE FROM memory_examples WHERE id = ?", (row["id"],))

    def _index(self, origin, ref, label, title, body, features):
        packed = json_text(features)
        existing = self.db.execute(
            "SELECT id,label,title,body,features FROM memory_examples WHERE origin=? AND ref=?", (origin, ref)
        ).fetchone()
        if existing and tuple(existing)[1:] == (label, title, body, packed):
            return existing["id"]
        example_id = self.db.execute("""INSERT INTO memory_examples(origin,ref,label,title,body,features) VALUES (?,?,?,?,?,?)
            ON CONFLICT(origin,ref) DO UPDATE SET label=excluded.label,title=excluded.title,body=excluded.body,features=excluded.features
            RETURNING id""", (origin, ref, label, title, body, packed)).fetchone()[0]
        if self.fts_available():
            self._write_fts(example_id, features)
        keys = (("url", features["links"]), ("entity", features["entities"]), ("category", features["categories"]),
                ("digest", [features["digest"], *features.get("digests", [])]))
        self.db.execute("DELETE FROM memory_keys WHERE example_id = ?", (example_id,))
        self.db.executemany("INSERT OR IGNORE INTO memory_keys VALUES (?,?,?)",
                            ((example_id, kind, value) for kind, values in keys for value in values if value))
        return example_id

    def _write_fts(self, example_id, features):
        self.db.execute("DELETE FROM memory_fts WHERE rowid = ?", (example_id,))
        self.db.execute("INSERT INTO memory_fts(rowid,terms) VALUES (?,?)",
                        (example_id, " ".join([*features["terms"], *features["entities"]])))

    def _feedback_source(self, origin, target_id):
        if origin == "candidate":
            row = self.db.execute("""SELECT i.id, i.name, i.text, r.evaluation FROM editorial_jobs j
                JOIN editorial_inputs i ON i.id = j.input_id AND i.provenance='independent_fixture'
                LEFT JOIN editorial_results r ON r.job_id=j.id WHERE j.id=?""", (target_id,)).fetchone()
            if row:
                value = json.loads(row["evaluation"]) if row["evaluation"] else {}
                return f"input:{row['id']}", row["name"], row["text"], value.get("category")
        elif origin == "investigation":
            row = self.db.execute("""SELECT j.editorial_id, j.name, j.candidate, j.digest FROM investigation_jobs j
                JOIN investigation_reports r ON r.job_id=j.id
                WHERE j.id=? AND j.provenance='independent_fixture'""", (target_id,)).fetchone()
            if row:
                if row["editorial_id"]:
                    return self._feedback_source("candidate", row["editorial_id"])
                return f"investigation:{row['digest']}", row["name"], row["candidate"], None
        raise ScoutError("Choose an eligible independent candidate or completed investigation.")

    def record_feedback(self, origin, target_id, user_id, action, feedback=None):
        if not 0 < user_id < 2**63 or action not in FEEDBACK_LABELS or (
            feedback is not None and not valid_string(feedback, 500, blank=True)
        ):
            raise ScoutError("Choose an available decision and optional feedback up to 500 characters.")
        with transaction(self.db):
            source = self._feedback_source(origin, target_id)
            previous = self.db.execute("""SELECT action,feedback,user_id FROM memory_feedback WHERE subject=?
                ORDER BY id DESC LIMIT 1""", (source[0],)).fetchone()
            # A button press when the same decision is current must not erase the written explanation.
            if (previous and previous["user_id"] == user_id and previous["action"] == action
                    and (feedback is None or previous["feedback"] == feedback)):
                return
            self._save_feedback(origin, target_id, user_id, action, feedback, time.time(), source)

    def _save_feedback(self, origin, target_id, user_id, action, feedback, decided_at, source, legacy_id=None):
        subject, name, text, category = source
        self.db.execute("""INSERT INTO memory_feedback(origin,target_id,subject,user_id,action,feedback,decided_at,legacy_id)
            VALUES(?,?,?,?,?,?,?,?)""", (origin, target_id, subject, user_id, action, feedback, decided_at, legacy_id))
        clean, features = candidate_features(text, name, category)
        # Written feedback stays local. Models see the typed outcome and independently authored example.
        self._index("review", subject, action, name, clean, features)

    def _migrate_feedback(self):
        rows = self.db.execute("""SELECT 'candidate' AS origin, id, job_id,user_id,action,feedback,decided_at FROM candidate_review
            UNION ALL SELECT 'investigation',id,job_id,user_id,action,feedback,decided_at FROM investigation_decisions
            ORDER BY decided_at, origin, id""").fetchall()
        for row in rows:
            try:
                source = self._feedback_source(row["origin"], row["job_id"])
            except ScoutError:
                continue
            self._save_feedback(row["origin"], row["job_id"], row["user_id"], row["action"], row["feedback"],
                                row["decided_at"], source, row["id"])

    def decisions(self, origin, target_id, limit=5):
        subject = self._feedback_source(origin, target_id)[0]
        return [dict(row) for row in self.db.execute("""SELECT action,feedback,decided_at FROM memory_feedback
            WHERE subject=? ORDER BY id DESC LIMIT ?""", (subject, limit))]

    def recent_feedback(self, limit=20):
        return [dict(row) for row in self.db.execute("""SELECT id,origin,target_id,action,feedback,decided_at
            FROM memory_feedback ORDER BY id DESC LIMIT ?""", (limit,))]

    def retrieve(self, text, *, name="", exclude=None, limit, budget):
        if limit < 1 or budget < 1:
            return None
        _, context = candidate_features(text, name)
        seen = self._shortlist(context)
        if not seen:
            return None
        qterms = set(context["terms"])
        ranked = []
        for row in self.db.execute("SELECT * FROM memory_examples WHERE id IN (%s)" % ",".join("?" for _ in seen), tuple(seen)):
            if row["origin"] == "review" and row["ref"] == exclude:
                continue
            features = json.loads(row["features"])
            shared = {key: set(context[key]) & set(features[key]) for key in ("categories", "entities", "links")}
            shared["entities"].update(entity for entity in features["entities"] if entity in qterms)
            exact = bool(context["digest"] and context["digest"] in [features["digest"], *features.get("digests", [])])
            terms = set(features["terms"])
            similarity = len(qterms & terms) / max(1, len(qterms | terms))
            score = (60 * exact + 26 * len(shared["links"]) + 18 * len(shared["entities"])
                     + 4 * len(shared["categories"]) + 20 * similarity + seen[row["id"]])
            ranked.append((score, row, shared, exact, similarity))
        ranked.sort(key=lambda entry: (-entry[0], -entry[1]["id"]))
        return self._pack(ranked, qterms, limit, budget)

    def _shortlist(self, context):
        weights = {}
        for kind, values in (("digest", [context["digest"]]), ("url", context["links"]),
                             ("entity", [*context["entities"], *context["terms"]]), ("category", context["categories"])):
            for value in list(filter(None, values))[:12]:
                for row in self.db.execute("""SELECT example_id FROM memory_keys WHERE kind=? AND value=?
                    ORDER BY example_id DESC LIMIT 16""", (kind, value)):
                    weights.setdefault(row[0], 0)
        if context["terms"] and self.fts_available():
            query = " OR ".join(f'"{word}"' for word in context["terms"][:24])
            for i, row in enumerate(self.db.execute(
                "SELECT rowid FROM memory_fts WHERE terms MATCH ? ORDER BY rank LIMIT 48", (query,)
            )):
                weights[row[0]] = 4 * (1 - i / 48)
        return weights

    def _pack(self, ranked, qterms, limit, budget):
        result = {}
        for _, row, shared, exact, similarity in ranked:
            if row["origin"] != "published" or not (exact or shared["links"] or shared["entities"] or similarity >= 0.45):
                continue
            signal = novelty_signal(qterms, shared, exact, similarity)
            proposed = {"prior_coverage": {"match": signal, "example_id": row["id"]}}
            if context_cost(proposed) <= budget:
                result.update(proposed)
            break
        options = [item[1] for item in ranked]
        # Reserve the strongest candidate of each polarity before filling by relevance.
        positive = next((row for row in options if row["label"] in ("published", "approve")), None)
        negative = next((row for row in options if row["label"] in NEGATIVE), None)
        used = set()
        if positive is not None and negative is not None and limit >= 2:
            for base in (result, {}) if result else (result,):
                pair = self._fit_examples(base, (positive, negative), budget)
                if pair is not None:
                    result = pair
                    used.update((positive["id"], negative["id"]))
                    break
        for row in (positive, negative, *options):
            if not row or row["id"] in used or len(used) >= limit:
                continue
            proposed = self._fit_examples(result, (row,), budget)
            if proposed is None:
                continue
            result = proposed
            used.add(row["id"])
        return result or None

    def _fit_examples(self, context, rows, budget):
        previous = context.get("examples", [])
        for width in (130, 90, 55, 30, 15):
            proposed = {**context, "examples": [*previous, *(self._excerpt(row, width) for row in rows)]}
            if context_cost(proposed) <= budget:
                return proposed
        return None

    @staticmethod
    def _excerpt(row, width):
        example = {"id": row["id"], "kind": row["label"],
                   "excerpt": " ".join(remove_links(row["body"]).split())[:width]}
        if width >= 90:
            example["categories"] = json.loads(row["features"])["categories"][:3]
        return example


def novelty_signal(terms, shared, exact, similarity):
    if exact:
        return "exact_text"
    if terms & {"updated", "deadline", "expires", "today", "release", "منقضی", "تمدید", "امروز", "بروزرسانی"}:
        return "possible_update"
    if terms & {"feature", "features", "supports", "قابلیت", "ویژگی"}:
        return "possible_new_feature"
    if terms & {"workflow", "technique", "method", "rerank", "روش", "گردش", "تکنیک"}:
        return "possible_new_technique"
    if shared["links"]:
        return "same_source_url"
    if shared["entities"]:
        return "previously_covered_entity"
    return "similar_text"
