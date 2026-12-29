"""On-demand project identification for X leads, before editorial intake."""

import asyncio
import hashlib
import json
import re
import time
from urllib.parse import urlsplit

from .control import transaction
from .investigation_store import InvestigationStore
from .local import ScoutError
from .operations import utc_start
from .project_discovery import LINK, repository_url
from .research import ResearchFailure
from .research_transport import public_request
from .x_collection import XCollection
from .x_discovery import DAY, XDiscovery, _links, catalog_aliases, project_link, read_tweet
from .x_provider import POST_ID, ProviderFailure, SuperpowersTimeline
from .x_quota import XQuota

SCHEMA = """
CREATE TABLE IF NOT EXISTS x_lead_reviews (
    fingerprint TEXT PRIMARY KEY REFERENCES x_discovery_leads(fingerprint),
    status TEXT NOT NULL,
    choices TEXT NOT NULL DEFAULT '[]'
)
"""
STATUS = {
    "queued": "Project lookup queued",
    "reading": "Reading the public X lead",
    "resolving": "Looking up first-party links",
    "waiting_free": "Waiting for a spare Free X credit",
    "choose": "Choose the matching project",
    "review_source": "Project link saved. Documentation scope awaits review.",
    "matched": "Reviewed documentation attached",
    "no_match": "No project found. Paste the same X URL with the project URL to supply a lead.",
    "read_failed": "The X read failed. Paste the same X URL with the project URL to continue.",
}
SHORT = re.compile(r"https://t\.co/[A-Za-z0-9]{1,32}")
NAME = re.compile(r"(?:^|\n)(?:introducing |try |meet |using )?([A-Z][A-Za-z0-9_.-]+(?: [A-Z][A-Za-z0-9_.-]+)?):")
PROJECT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{1,59}")
SOCIAL = {"youtube.com", "youtu.be", "linkedin.com", "reddit.com", "facebook.com", "instagram.com", "discord.gg"}


def _destination(value):
    if not isinstance(value, str) or len(value) > 1024:
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    host = parts.hostname or ""
    if any(host == site or host.endswith("." + site) for site in SOCIAL):
        return None
    # Shorteners may attach tracking parameters. Only accept the clean public document pointer.
    return project_link(parts._replace(query="", fragment="").geturl())


async def _lookup(link, hosts, operation, request):
    try:
        return await request(link, hosts, operation)
    except ResearchFailure:
        return {}


async def choices_for(tweet, links, aliases, request=public_request):
    if tweet:
        links = (*links, *_links(tweet))
        shorteners = tuple(dict.fromkeys(match.group().rstrip(".,);]!?") for match in LINK.finditer(tweet["text"])))
        shorteners = [link for link in shorteners if SHORT.fullmatch(link)][:3]
        results = await asyncio.gather(*(_lookup(url, ["t.co"], "x_short_link", request) for url in shorteners))
        links = (*links, *(item.get("destination") for item in results))
    options = {}
    for value in links:
        if url := _destination(value):
            options.setdefault(aliases.get(url, url), url)
    if options or not tweet:
        return list(options.values())[:4]
    names = [m.group(1) for m in NAME.finditer(tweet["text"])]
    names.extend(re.findall(r"`([A-Za-z0-9][A-Za-z0-9_.-]{2,39})`", tweet["text"]))
    for name in dict.fromkeys(names):
        if not PROJECT_NAME.fullmatch(name):
            continue
        result = await _lookup(name, ["api.github.com"], "github_search", request)
        for value in result.get("results", [])[:3]:
            if isinstance(value, str) and value.startswith("https://api.github.com/repos/"):
                repo = repository_url(value.replace("https://api.github.com/repos/", "https://github.com/", 1))
                if repo and repo.rsplit("/", 1)[-1].replace("-", "").replace("_", "") == re.sub(
                    r"[-_ ]", "", name.casefold()
                ):
                    options.setdefault(repo, repo)
        break
    return list(options.values())[:4]


class LeadReview:
    def __init__(self, db):
        self.db = db
        self.discovery = XDiscovery(db)
        self.db.execute(SCHEMA)

    def _lead(self, identifier):
        if not POST_ID.fullmatch(identifier):
            raise ScoutError("Invalid X lead.")
        row = self.db.execute("""SELECT l.*,r.status AS review_status,r.choices
            FROM x_discovery_leads l LEFT JOIN x_lead_reviews r USING(fingerprint)
            WHERE l.fingerprint=? AND l.expires_at>?""",
            (hashlib.sha256(identifier.encode("ascii")).hexdigest(), time.time())).fetchone()
        if row is None:
            raise ScoutError("This X lead expired. Live X pointers are kept for one day.")
        return row

    def get(self, identifier):
        row = self._lead(identifier)
        repo = self.db.execute("""SELECT p.repository,json_extract(i.text,'$.sources[0].url') AS evidence_url,
            j.id AS editorial_id,j.state AS editorial_state
            FROM social_project_leads p LEFT JOIN editorial_inputs i ON i.id=p.input_id
            LEFT JOIN editorial_jobs j ON j.input_id=p.input_id AND j.rule_version>=2
            WHERE p.repository=? ORDER BY j.id DESC LIMIT 1""",
            (row["project_url"],)).fetchone() if row["state"] == "project_matched" else None
        if repo:
            repo = dict(repo)
            existing = InvestigationStore(self.db).editorial_job(repo["editorial_id"]) if repo["editorial_id"] else None
            repo.update(investigation_id=existing["id"] if existing else None,
                        investigation_state=existing["state"] if existing else None)
        return row, repo

    def start(self, identifier):
        with transaction(self.db):
            row = self._lead(identifier)
            if row["state"] != "project_matched":
                self.db.execute("INSERT OR IGNORE INTO x_lead_reviews (fingerprint,status) VALUES (?,'queued')",
                                (row["fingerprint"],))
        return self.get(identifier)

    def choose(self, identifier, index):
        with transaction(self.db):
            row = self._lead(identifier)
            choices = json.loads(row["choices"] or "[]")
            if row["review_status"] == "choose":
                if not 1 <= index <= len(choices):
                    raise ScoutError("This project choice is unavailable.")
                self.db.execute("UPDATE x_discovery_leads SET project_url=? WHERE fingerprint=?",
                                (choices[index - 1], row["fingerprint"]))
                self.db.execute("UPDATE x_lead_reviews SET status='review_source',choices='[]' WHERE fingerprint=?",
                                (row["fingerprint"],))
        return self.get(identifier)

    async def run_one(self, account, credentials, catalog, provider=None, request=public_request, *, auto_pick=False):
        provider = provider or SuperpowersTimeline()
        aliases = catalog_aliases(catalog)
        collector = XCollection(self.db, provider, credentials)
        selected = collector._key(account)
        now = time.time()
        day = utc_start(now)
        with transaction(self.db):
            self.discovery._expire(now)
            self.db.execute("""DELETE FROM x_lead_reviews WHERE fingerprint IN (
                SELECT fingerprint FROM x_discovery_leads WHERE state='expired')""")
            # A cancelled lookup can reuse saved pointers, but cannot repeat a charged X read.
            self.db.execute("""UPDATE x_lead_reviews SET status='read_failed' WHERE status IN ('reading','resolving')""")
            row = self.db.execute("""SELECT l.*,r.status FROM x_lead_reviews r JOIN x_discovery_leads l USING(fingerprint)
                WHERE l.state='queued' AND (r.status IN ('queued','waiting_free')
                    OR (l.project_url IS NOT NULL AND r.status IN ('read_failed','no_match')))
                ORDER BY l.project_url IS NULL,l.expires_at LIMIT 1""").fetchone()
            if row is None and auto_pick:
                row = self.db.execute("""SELECT l.* FROM x_discovery_leads l
                    WHERE l.state='queued' AND l.picked=1 AND l.project_url IS NULL AND l.read_attempted=0
                    AND NOT EXISTS (SELECT 1 FROM x_lead_reviews r WHERE r.fingerprint=l.fingerprint)
                    ORDER BY l.expires_at LIMIT 1""").fetchone()
                if row:
                    self.db.execute("INSERT INTO x_lead_reviews (fingerprint,status) VALUES (?,'queued')",
                                    (row["fingerprint"],))
            if row is None:
                return "idle"
            identifier, fingerprint, direct = row["post_id"], row["fingerprint"], row["project_url"]
            saved = None if direct else self.db.execute("""
                SELECT p.text FROM x_timeline_posts p JOIN x_sources s ON s.id=p.source_id
                JOIN x_collection_state c ON c.source_id=s.id JOIN x_source_allocations a ON a.source_id=s.id
                JOIN x_provider_accounts q ON q.label=a.account
                WHERE p.post_id=? AND p.posted_at>? AND s.monitoring_requested=1 AND s.removed=0
                  AND c.authorized=1 AND q.plan='free' AND q.approved=1
                ORDER BY p.last_seen DESC LIMIT 1""", (identifier, now - DAY)).fetchone()
            status = "resolving"
            if not direct and not saved:
                status = "read_failed" if row["read_attempted"] else "waiting_free"
                if selected and not row["read_attempted"]:
                    slot, key = selected
                    if XQuota(self.db).reserve_discovery(account, "lead_read", slot, now) == "reserved":
                        status = "reading"
                        self.db.execute("UPDATE x_discovery_leads SET read_attempted=1 WHERE fingerprint=?", (fingerprint,))
            self.db.execute("UPDATE x_lead_reviews SET status=? WHERE fingerprint=?", (status, fingerprint))
        if status not in {"reading", "resolving"}:
            return status
        tweet = {"text": saved[0]} if saved else None
        if status == "reading":
            try:
                tweet = await asyncio.to_thread(read_tweet, provider, key, identifier)
                outcome = "ok"
            except ProviderFailure as error:
                outcome = error.kind
                if outcome in {"quota_exhausted", "rate_limited"}:
                    until = max(now + error.delay, day + DAY if outcome == "quota_exhausted" else now + 300)
                    with self.db:
                        self.db.execute("""INSERT INTO x_provider_holds VALUES (?,?)
                            ON CONFLICT(account) DO UPDATE SET until_at=max(until_at,excluded.until_at)""",
                            (account, until))
            with self.db:
                self.db.execute("""UPDATE x_discovery_dispatches SET outcome=?,results=?,queued=0
                    WHERE account=? AND day=? AND kind='lead_read'""", (outcome, int(tweet is not None), account, day))
        choices = await choices_for(tweet, (direct,) if direct else (), aliases, request)
        status = "choose" if len(choices) > 1 else "review_source" if choices else "no_match" if tweet else "read_failed"
        with transaction(self.db):
            current = self.db.execute("""SELECT project_url FROM x_discovery_leads
                WHERE fingerprint=? AND state='queued' AND expires_at>?""", (fingerprint, time.time())).fetchone()
            if current is None:
                return "expired"
            # Prefer a project URL the operator added while the network request was running.
            if current[0] and current[0] != direct:
                choices, status = [current[0]], "review_source"
            if len(choices) == 1:
                self.db.execute("UPDATE x_discovery_leads SET project_url=? WHERE fingerprint=?", (choices[0], fingerprint))
            self.db.execute("UPDATE x_lead_reviews SET status=?,choices=? WHERE fingerprint=?",
                            (status, json.dumps(choices if status == "choose" else []), fingerprint))
        return status
