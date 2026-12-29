"""Grant-scoped intake for X posts that are still inside collector retention."""

import hashlib
import json
import time

from .control import transaction
from .local import ScoutError
from .operations import Operations, QueueFull
from .source_permissions import ACTIVE_X_GRANT, X_POST_SCOPE

X_AI_SCHEMA = """
CREATE TABLE IF NOT EXISTS x_ai_grants (
    id INTEGER PRIMARY KEY,
    source_id INTEGER NOT NULL REFERENCES x_sources(id),
    basis TEXT NOT NULL,
    since_at INTEGER NOT NULL,
    until_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS x_ai_current_grant ON x_ai_grants(source_id) WHERE revoked=0;
CREATE TABLE IF NOT EXISTS x_ai_inputs (
    post_id TEXT PRIMARY KEY,
    grant_id INTEGER NOT NULL REFERENCES x_ai_grants(id),
    input_id INTEGER NOT NULL UNIQUE REFERENCES editorial_inputs(id)
);
CREATE TRIGGER IF NOT EXISTS revoke_lost_x_collection
AFTER UPDATE OF authorized ON x_collection_state WHEN OLD.authorized=1 AND NEW.authorized=0 BEGIN
    UPDATE x_ai_grants SET revoked=1 WHERE source_id=NEW.source_id AND revoked=0;
END;
"""


def record_grant(db, source_id, basis, since, until, expires):
    if not basis.strip() or len(basis) > 1000 or not since < until <= expires or expires <= time.time():
        raise ScoutError("Record a permission reference, bounded post window and future expiry.")
    with transaction(db):
        if not db.execute("SELECT 1 FROM x_sources WHERE id=? AND removed=0", (source_id,)).fetchone():
            raise ScoutError("Choose an existing X source.")
        db.execute("UPDATE x_ai_grants SET revoked=1 WHERE source_id=? AND revoked=0", (source_id,))
        return db.execute("""INSERT INTO x_ai_grants (source_id,basis,since_at,until_at,expires_at)
            VALUES (?,?,?,?,?)""", (source_id, basis.strip(), since, until, expires)).lastrowid


def revoke_x_grant(db, source_id):
    with transaction(db):
        return db.execute("UPDATE x_ai_grants SET revoked=1 WHERE source_id=? AND revoked=0",
                          (source_id,)).rowcount


def admit_x(db, editorial, limit=12):
    with transaction(db):
        if not db.execute("SELECT enabled FROM editorial_settings").fetchone()[0] or Operations(db).expired():
            return 0
        posts = db.execute(f"""SELECT p.post_id,s.handle,g.id AS grant_id,
              min(g.expires_at,p.posted_at+86400) AS expires
            FROM {X_POST_SCOPE}
            JOIN x_ai_grants g ON g.source_id=s.id
            WHERE {ACTIVE_X_GRANT} AND length(trim(p.text))>0
              AND NOT EXISTS (SELECT 1 FROM x_ai_inputs b WHERE b.post_id=p.post_id)
            ORDER BY expires,p.post_id,g.id
            LIMIT ?""", (limit,)).fetchall()
        count = 0
        for post in posts:
            if db.execute("SELECT 1 FROM x_ai_inputs WHERE post_id=?", (post["post_id"],)).fetchone():
                continue
            name = f"[Both] @{post['handle']} · X post {post['post_id']}"
            link = f"https://x.com/{post['handle']}/status/{post['post_id']}"
            pointer = json.dumps({"name": name, "summary": "X discovery lead", "sources": [],
                                  "discovery_url": link, "channel": "Both"})
            digest = hashlib.sha256(f"authorized-x:{post['post_id']}".encode()).hexdigest()
            db.execute("SAVEPOINT x_admission")
            try:
                job, created = editorial._admit_fixture(name, pointer, digest, "authorized_x")
                db.execute("""INSERT INTO x_ai_inputs SELECT ?,?,input_id FROM editorial_jobs WHERE id=?""",
                           (post["post_id"], post["grant_id"], job))
            except QueueFull:
                db.execute("ROLLBACK TO x_admission")
                break
            finally:
                db.execute("RELEASE x_admission")
            count += int(created)
        return count


X_EDITORIAL_TEXT = f"""CASE WHEN i.provenance='authorized_x' THEN (
    SELECT substr(p.text,1,1600) FROM {X_POST_SCOPE}
    JOIN x_ai_grants g ON g.source_id=s.id JOIN x_ai_inputs b ON b.grant_id=g.id AND b.post_id=p.post_id
    WHERE b.input_id=i.id AND {ACTIVE_X_GRANT}) ELSE i.text END"""
X_EXPIRY = f"""(SELECT min(g.expires_at,p.posted_at+86400)
    FROM {X_POST_SCOPE} JOIN x_ai_grants g ON g.source_id=s.id
    JOIN x_ai_inputs b ON b.grant_id=g.id AND b.post_id=p.post_id
    WHERE b.input_id=i.id AND {ACTIVE_X_GRANT})"""
