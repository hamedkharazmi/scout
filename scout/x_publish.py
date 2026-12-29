"""Explicitly approved, text-only publishing to the official X API."""

import asyncio
import http.client
import json
import os
import re
import time
from pathlib import Path

from .control import transaction
from .local import ScoutError, private_file
from . import publication_history

HANDLE = "The_MissAI"
X_ID = re.compile(r"[1-9][0-9]{0,19}")
PUBLISH_SCHEMA = """
CREATE TABLE IF NOT EXISTS x_publish_drafts (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    text TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'draft',
    post_id TEXT
)
"""


class XAPI:
    def __init__(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_.~+/=-]{1,4096}", token):
            raise ScoutError("Invalid X connection credential.")
        self.token = token

    def request(self, method, path, payload=None):
        connection = http.client.HTTPSConnection("api.x.com", timeout=10)
        try:
            connection.request(method, path, json.dumps(payload) if payload is not None else None,
                               {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
            with connection.getresponse() as response:
                if response.status != (201 if method == "POST" else 200):
                    raise ScoutError(f"X API returned HTTP {response.status}.")
                value = json.loads(response.read(65_537))["data"]
                if not X_ID.fullmatch(value["id"]):
                    raise ValueError
                return value
        except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
            raise ScoutError("X API did not return a verifiable response.") from None
        finally:
            connection.close()

    def identity(self):
        result = self.request("GET", "/2/users/me")
        if str(result.get("username", "")).casefold() != HANDLE.casefold():
            raise ScoutError("The connected X account is not @The_MissAI.")
        return result["id"]

    def publish(self, text):
        return self.request("POST", "/2/posts", {"text": text})["id"]


def connection(user_id, *, delegated_owners=frozenset()):
    configured = os.environ.get("SCOUT_X_PUBLISH_CONNECTION")
    if not configured or not Path(configured).is_file():
        raise ScoutError("X publishing needs a write-enabled connection for @The_MissAI.")
    path = Path(configured)
    private_file(path)
    try:
        with path.open() as stream:
            config = json.loads(stream.read(16_385))
        if config["reviewer_id"] != user_id and config["reviewer_id"] not in delegated_owners:
            raise ScoutError("X publishing is restricted to the connected reviewer.")
        if config["billing_approved"] is not True:
            raise ScoutError("X API billing approval is required.")
        if config["expires_at"] <= time.time() + 30:
            raise ScoutError("The X connection expired. Reauthorize @The_MissAI.")
        if not X_ID.fullmatch(config["account_id"]):
            raise ValueError
        return XAPI(config["access_token"]), config["account_id"]
    except (OSError, ValueError, KeyError, TypeError):
        raise ScoutError("The protected X publishing connection is invalid.") from None


def validate_text(text):
    # Conservative bound for ordinary posts, including wide Unicode characters.
    if not text.strip() or sum(1 if ord(char) < 0x1100 else 2 for char in text) > 280:
        raise ScoutError("Enter a nonempty draft within the 280-character X limit.")
    if any(ord(char) < 32 and char not in "\n\t" for char in text):
        raise ScoutError("The draft contains an unsupported control character.")


class Drafts:
    def __init__(self, db):
        self.db = db
        db.execute(PUBLISH_SCHEMA)

    def save(self, user_id, text, draft_id=None):
        validate_text(text)
        with transaction(self.db):
            if draft_id is None:
                draft_id = self.db.execute(
                    "INSERT INTO x_publish_drafts (user_id,text) VALUES (?,?)", (user_id, text)
                ).lastrowid
            elif not self.db.execute("""
                UPDATE x_publish_drafts SET text=?,version=version+1 WHERE id=? AND user_id=? AND state='draft'
            """, (text, draft_id, user_id)).rowcount:
                raise ScoutError("This X draft cannot be edited.")
        return self.get(user_id, draft_id)

    def get(self, user_id, draft_id):
        row = self.db.execute("SELECT * FROM x_publish_drafts WHERE id=? AND user_id=?", (draft_id, user_id)).fetchone()
        if row is None:
            raise ScoutError("This X draft is unavailable.")
        return row

    async def approve(self, user_id, draft_id, version, connect=connection, *, authorize=lambda: True):
        publication_history.initialize(self.db)
        with transaction(self.db):
            if not authorize():
                raise ScoutError("This action requires owner or admin access.")
            row = self.get(user_id, draft_id)
            if row["version"] != version:
                raise ScoutError("This preview is outdated. Open the current draft before approving.")
            if row["state"] == "published":
                return post_url(row["post_id"])
            if row["state"] != "draft":
                raise ScoutError("A publish was already attempted. Check X before creating a replacement.")
            from .inbox import check_x_preview, linked_publication_attempt
            check_x_preview(self.db, user_id, draft_id)
            if linked_publication_attempt(self.db, draft_id):
                raise ScoutError("A publish was already attempted. Check X before creating a replacement.")
            api, account_id = connect(user_id)
            self.db.execute("UPDATE x_publish_drafts SET state='checking' WHERE id=?", (draft_id,))
        try:
            if await asyncio.to_thread(api.identity) != account_id:
                raise ScoutError("The connected X account ID changed. Reauthorize @The_MissAI.")
            with transaction(self.db):
                if not authorize():
                    raise ScoutError("This action requires owner or admin access.")
                check_x_preview(self.db, user_id, draft_id)
                self.db.execute("UPDATE x_publish_drafts SET state='sending' WHERE id=?", (draft_id,))
        except Exception:
            with self.db:
                self.db.execute("UPDATE x_publish_drafts SET state='draft' WHERE id=?", (draft_id,))
            raise
        try:
            post_id = await asyncio.to_thread(api.publish, row["text"])
        except ScoutError:
            raise ScoutError("X publication could not be confirmed. Check the account before creating a replacement.") from None
        with transaction(self.db):
            self.db.execute("UPDATE x_publish_drafts SET state='published',post_id=? WHERE id=?", (post_id, draft_id))
            publication_history.x_confirmed(self.db, draft_id)
        return post_url(post_id)


def post_url(post_id):
    return f"https://x.com/{HANDLE}/status/{post_id}"
