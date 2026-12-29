"""Channel-scoped consent and durable admission of collected Telegram text."""

import hashlib
import json
import re
import time
from datetime import UTC

from .control import transaction
from .local import ScoutError
from .operations import Operations, QueueFull
from .source_permissions import ACTIVE_TELEGRAM_GRANT


TELEGRAM_AI_SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_ai_grants (
    id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL REFERENCES telegram_sources(channel_id),
    basis TEXT NOT NULL,
    recorded_at REAL NOT NULL,
    since_at TEXT NOT NULL,
    until_at TEXT NOT NULL,
    expires_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0,
    UNIQUE (channel_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS telegram_current_ai_grant
    ON telegram_ai_grants(channel_id) WHERE revoked=0;
CREATE TRIGGER IF NOT EXISTS revoke_removed_telegram_source
AFTER UPDATE OF removed ON telegram_sources WHEN NEW.removed=1 AND OLD.removed=0 BEGIN
    UPDATE telegram_ai_grants SET revoked=1 WHERE channel_id=NEW.channel_id AND revoked=0;
END;
CREATE TABLE IF NOT EXISTS telegram_ai_posts (
    channel_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    grant_id INTEGER NOT NULL,
    input_id INTEGER UNIQUE REFERENCES editorial_inputs(id),
    PRIMARY KEY (channel_id, message_id),
    FOREIGN KEY (channel_id, message_id) REFERENCES telegram_posts(channel_id, message_id),
    FOREIGN KEY (channel_id, grant_id) REFERENCES telegram_ai_grants(channel_id, id)
);
CREATE INDEX IF NOT EXISTS telegram_ai_pending_posts ON telegram_ai_posts(grant_id, channel_id, message_id)
    WHERE input_id IS NULL;
"""

URL = re.compile(r"(?:https?://|tg://|www\.|(?:t|telegram)\.me/)\S+", re.I)


def editorial_text(text):
    return " ".join(URL.sub("", text.replace("\x00", "")).split())


class TelegramIntake:
    def __init__(self, db):
        self.db = db

    def authorize(self, channel_id, basis, since, until, expires):
        basis = basis.strip()
        if (not basis or len(basis) > 1000 or "\x00" in basis or since >= until
                or expires.timestamp() <= time.time() or until > expires):
            raise ScoutError("Record a permission reference, an ordered message window and a future expiry at or after its end.")
        with transaction(self.db):
            if not self.db.execute("SELECT 1 FROM telegram_sources WHERE channel_id=? AND removed=0", (channel_id,)).fetchone():
                raise ScoutError("Choose an existing Telegram source by numeric channel ID.")
            self._revoke(channel_id)
            return self.db.execute("""INSERT INTO telegram_ai_grants(channel_id,basis,recorded_at,since_at,until_at,expires_at)
                VALUES (?,?,?,?,?,?)""", (channel_id, basis, time.time(), since.astimezone(UTC).isoformat(),
                until.astimezone(UTC).isoformat(), expires.timestamp())).lastrowid

    def _revoke(self, channel_id):
        return bool(self.db.execute("UPDATE telegram_ai_grants SET revoked=1 WHERE channel_id=? AND revoked=0",
                                    (channel_id,)).rowcount)

    def revoke(self, channel_id):
        with transaction(self.db):
            return self._revoke(channel_id)

    def status(self):
        return [dict(row) for row in self.db.execute(f"""SELECT g.id AS grant_id,g.channel_id,g.since_at,g.until_at,
            g.expires_at,g.revoked,({ACTIVE_TELEGRAM_GRANT}) AS active,
            (SELECT count(*) FROM telegram_ai_posts t WHERE t.grant_id=g.id AND t.input_id IS NULL) AS unadmitted,
            (SELECT count(*) FROM telegram_ai_posts t WHERE t.grant_id=g.id AND t.input_id IS NOT NULL) AS admitted
            FROM telegram_ai_grants g JOIN telegram_sources s USING(channel_id) ORDER BY g.id""")]

    def observe(self, channel_id, message_id, text, *, backfill):
        # Called in the same transaction as the persisted post and its collector cursor.
        if not editorial_text(text):
            return
        self.db.execute(f"""INSERT INTO telegram_ai_posts(channel_id,message_id,grant_id)
            SELECT p.channel_id,p.message_id,g.id
            FROM telegram_posts p JOIN telegram_sources s USING(channel_id)
            JOIN telegram_ai_grants g USING(channel_id)
            WHERE p.channel_id=? AND p.message_id=? AND p.text=? AND {ACTIVE_TELEGRAM_GRANT}
              AND julianday(p.posted_at)>=julianday(g.since_at) AND julianday(p.posted_at)<julianday(g.until_at)
              AND (? OR julianday(p.posted_at)>=julianday(g.recorded_at,'unixepoch'))
            ON CONFLICT(channel_id,message_id) DO UPDATE SET grant_id=excluded.grant_id
            WHERE telegram_ai_posts.input_id IS NULL""", (channel_id, message_id, text, backfill))

    def admit(self, editorial, limit=10):
        # Avoid taking a SQLite writer lock on idle ticks. Recheck all gates inside the transaction.
        if not self.db.execute(f"""SELECT 1 FROM telegram_ai_grants g JOIN telegram_sources s USING(channel_id)
            JOIN telegram_ai_posts t ON t.grant_id=g.id
            WHERE {ACTIVE_TELEGRAM_GRANT} AND t.input_id IS NULL LIMIT 1""").fetchone():
            return 0
        with transaction(self.db):
            if not self.db.execute("SELECT enabled FROM editorial_settings").fetchone()[0] or Operations(self.db).expired():
                return 0
            rows = self.db.execute(f"""SELECT p.*,t.grant_id FROM telegram_ai_posts t
                JOIN telegram_posts p USING(channel_id,message_id) JOIN telegram_sources s USING(channel_id)
                JOIN telegram_ai_grants g ON g.id=t.grant_id
                WHERE t.input_id IS NULL AND {ACTIVE_TELEGRAM_GRANT}
                ORDER BY g.expires_at,t.grant_id,t.channel_id,t.message_id LIMIT ?""", (limit,)).fetchall()
            admitted = 0
            for row in rows:
                text = editorial_text(row["text"])
                name = ("[Telegram] " + text)[:120]
                payload = {"name": name, "summary": text[:1600], "sources": [],
                           "telegram_post": {"posted_at": row["posted_at"]}}
                identity = hashlib.sha256(f"authorized-telegram:{row['channel_id']}:{row['message_id']}".encode()).hexdigest()
                self.db.execute("SAVEPOINT telegram_admission")
                try:
                    job, created = editorial._admit_fixture(name, json.dumps(payload, ensure_ascii=False), identity, "authorized_telegram")
                    self.db.execute("""UPDATE telegram_ai_posts SET input_id=(SELECT input_id FROM editorial_jobs WHERE id=?)
                        WHERE channel_id=? AND message_id=?""", (job, row["channel_id"], row["message_id"]))
                except QueueFull:
                    self.db.execute("ROLLBACK TO telegram_admission")
                    break
                finally:
                    self.db.execute("RELEASE telegram_admission")
                admitted += int(created)
            return admitted
