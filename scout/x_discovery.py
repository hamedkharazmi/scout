"""Public X pointers for private discovery. Raw posts stay inside the adapter."""

import hashlib
import math
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .control import transaction
from .local import ScoutError
from .operations import utc_start
from .project_discovery import LINK, repository_url
from .research_progress import reviewable_url
from .x_collection import XCollection
from .x_provider import POST_ID, ProviderFailure, SuperpowersTimeline, _parse_post, tool_payload
from .x_quota import XQuota

DAY = 86400
PAGE = 20
TOP = 5
POPULAR_LIKES = 50
POPULAR_REPOSTS = 10
POPULAR_REPLIES = 20
THEMES = (
    ("free AI video & image tools", '("free" OR "no credit card" OR "no watermark") ("AI video" OR "image generator" OR "text to video" OR voice)'),
    ("uncensored & local AI models", '(uncensored OR "open weights" OR "runs locally" OR ollama) (LLM OR DeepSeek OR Qwen OR Kimi OR HuggingFace)'),
    ("free AI API & cloud deals", '("free API" OR "free credits" OR "free tier" OR "free VPS" OR "free trial") (AI OR LLM OR GPU OR Claude OR DeepSeek)'),
    ("hot AI releases & open source", '("open source" OR github.com OR huggingface.co) (AI OR agent OR video OR voice OR ComfyUI)'),
    ("AI prompts & practical workflows", '(prompts OR workflow OR "free alternative") (AI OR ChatGPT OR Claude OR Gemini OR video)'),
)
PRACTICAL = re.compile(
    r"\b(?:free tier|free credits|free access|free api|free vps|free trial|no credit card|no watermark|"
    r"uncensored|open weights|workflow|tutorial|prompts?|transcrib\w*|subtitles?|inference|"
    r"open.source|on.device|self.host\w*|runs locally|github|huggingface|deepseek|qwen|kimi|claude|gemini|comfyui|ollama)\b", re.I,
)
POST_PATH = re.compile(r"/(?:[a-zA-Z0-9_]{1,15}|i/web)/status/([1-9][0-9]{0,19})/?")
X_HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
LEAD_SCHEMA = """
CREATE TABLE IF NOT EXISTS x_discovery_leads (
    fingerprint TEXT PRIMARY KEY,
    post_id TEXT,
    project_url TEXT,
    expires_at REAL NOT NULL,
    picked INTEGER NOT NULL,
    rank REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued','project_matched','expired')),
    read_attempted INTEGER NOT NULL DEFAULT 0
)
"""
METRICS_SCHEMA = """
CREATE TABLE IF NOT EXISTS x_discovery_metrics (
    fingerprint TEXT PRIMARY KEY REFERENCES x_discovery_leads(fingerprint) ON DELETE CASCADE,
    observed_at REAL NOT NULL, likes INTEGER, reposts INTEGER, replies INTEGER
)
"""


def post_id(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.netloc.lower() in X_HOSTS:
        match = POST_PATH.fullmatch(parts.path)
        if match:
            return match[1]
    return None


def project_link(value):
    if len(value) > 1024:
        return None
    try:
        url = reviewable_url(value)
    except (ScoutError, ValueError):
        return None
    if urlsplit(url).hostname in X_HOSTS | {"t.co"}:
        return None
    return repository_url(url) or url


def pasted_lead(text):
    if len(text) > 4096 or text.lstrip().startswith("/"):
        return None
    urls = [match.group().rstrip(".,);]!?") for match in LINK.finditer(text)]
    posts = {identifier for url in urls if (identifier := post_id(url))}
    if len(posts) != 1:
        return None
    links = tuple(dict.fromkeys(link for url in urls if (link := project_link(url))))
    return posts.pop(), links


def _links(tweet):
    values = []
    for match in LINK.finditer(tweet["text"]):
        values.append(match.group().rstrip(".,);]!?"))
    entities = tweet.get("entities")
    if isinstance(entities, dict) and isinstance(entities.get("urls"), list):
        for entity in entities["urls"][:20]:
            if isinstance(entity, dict):
                values.extend(entity.get(key) for key in ("expanded_url", "expandedUrl"))
    return tuple(dict.fromkeys(link for value in values if isinstance(value, str) and (link := project_link(value))))


def read_tweet(provider, key, identifier):
    result = tool_payload(provider.tool(key, "twitter-read", {"tweet": identifier}))
    tweet = result.get("tweet", result) if isinstance(result, dict) else None
    if isinstance(result, dict) and isinstance(result.get("tweets"), list) and len(result["tweets"]) == 1:
        tweet = result["tweets"][0]
    if (not isinstance(tweet, dict) or str(tweet.get("id")) != identifier
            or not isinstance(tweet.get("text"), str) or len(tweet["text"]) > 32000):
        raise ProviderFailure("invalid_post")
    return tweet


def _author(tweet):
    author = tweet.get("author")
    if isinstance(author, dict):
        author = author.get("userName", author.get("username", author.get("screen_name")))
    if not isinstance(author, str) or not re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", author):
        raise ValueError
    return author.removeprefix("@").lower()


def _engagement(tweet, key):
    value = tweet.get(key)
    return value if type(value) is int and 0 <= value <= 2**53-1 else None


def popular(metrics):
    return any(value is not None and value >= limit for value,limit in
               zip(metrics, (POPULAR_LIKES,POPULAR_REPOSTS,POPULAR_REPLIES)))


def rank_search(result, now):
    payload = tool_payload(result)
    tweets = payload.get("tweets") if isinstance(payload, dict) else None
    if not isinstance(tweets, list) or len(tweets) > PAGE:
        raise ProviderFailure("invalid_response")
    ranked = []
    for tweet in tweets:
        if not isinstance(tweet, dict):
            continue
        try:
            post, _ = _parse_post(tweet, _author(tweet))
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            continue
        age = now - post.created_at
        signals = len(set(match.group().lower() for match in PRACTICAL.finditer(post.text)))
        if not 0 <= age < DAY or not signals:
            continue
        links = _links(tweet)
        metrics = tuple(_engagement(tweet,key) for key in ("likeCount","retweetCount","replyCount"))
        likes,reposts,replies = (count or 0 for count in metrics)
        engagement = likes + 2 * reposts + replies
        score = 3 * min(signals, 4) + 3 * (1 - age / DAY) + 2 * math.log1p(engagement) + 2 * bool(links)
        ranked.append((popular(metrics), score, post.created_at, post.id, links, metrics))
    distinct = {}
    for _, score, created, identifier, links, metrics in sorted(ranked, key=lambda hit: hit[:4], reverse=True):
        distinct.setdefault(identifier, (identifier, links, score, created + DAY, metrics))
    return len(tweets), list(distinct.values())[:TOP]


class XDiscovery:
    def __init__(self, db):
        self.db = db
        self.db.execute(LEAD_SCHEMA)
        self.db.execute(METRICS_SCHEMA)

    def _expire(self, now):
        self.db.execute("""UPDATE x_discovery_leads SET post_id=NULL,project_url=NULL,rank=0,state='expired'
            WHERE (expires_at<=? AND state<>'expired') OR (state='expired' AND rank<>0)""", (now,))
        self.db.execute("""DELETE FROM x_discovery_metrics WHERE fingerprint IN
            (SELECT fingerprint FROM x_discovery_leads WHERE expires_at<=? OR state='expired')""", (now,))

    def _save(self, identifier, links, expires, *, picked, rank=0, catalog=()):
        if not POST_ID.fullmatch(identifier):
            raise ValueError("Invalid X post ID.")
        fingerprint = hashlib.sha256(identifier.encode("ascii")).hexdigest()
        link = next((url for url in links if url in catalog), None)
        link = link or next((url for url in links if repository_url(url)), None)
        link = link or next(iter(links), None)
        created = self.db.execute("""INSERT OR IGNORE INTO x_discovery_leads
            (fingerprint,post_id,project_url,expires_at,picked,rank,state) VALUES (?,?,?,?,?,?,'queued')""",
            (fingerprint, identifier, link, expires, int(picked), rank)).rowcount
        if picked and not created:
            self.db.execute("""UPDATE x_discovery_leads SET picked=1,
                project_url=coalesce(?,project_url) WHERE fingerprint=? AND state='queued'""",
                (link, fingerprint))
        elif not created:
            self.db.execute("""UPDATE x_discovery_leads SET project_url=coalesce(project_url,?),rank=max(rank,?)
                WHERE fingerprint=? AND expires_at>? AND state IN ('queued','project_matched')""",
                (link, rank, fingerprint,time.time()))
        return bool(created)

    def pick(self, identifier, links):
        now = time.time()
        with transaction(self.db):
            self._expire(now)
            return self._save(identifier, links, now + DAY, picked=True)

    def recent(self):
        return self.db.execute("""SELECT post_id,project_url,picked,state FROM x_discovery_leads
            WHERE expires_at>? ORDER BY picked DESC, rank DESC,expires_at DESC LIMIT 8""",
            (time.time(),)).fetchall()

    def search_leads(self):
        return self.db.execute("""SELECT l.post_id,l.project_url,l.state,l.expires_at,m.observed_at,
            m.likes,m.reposts,m.replies FROM x_discovery_leads l
            LEFT JOIN x_discovery_metrics m USING(fingerprint)
            WHERE l.expires_at>? AND l.state<>'expired' AND l.rank>0
            ORDER BY CASE WHEN m.likes>=? OR m.reposts>=? OR m.replies>=? THEN 1 ELSE 0 END DESC,
                l.rank DESC,l.expires_at DESC LIMIT 8""",
            (time.time(),POPULAR_LIKES,POPULAR_REPOSTS,POPULAR_REPLIES)).fetchall()

    def attach_projects(self, projects, now=None):
        aliases = catalog_aliases(projects.catalog)
        now = time.time() if now is None else now
        matched = 0
        with transaction(self.db):
            self._expire(now)
            rows = self.db.execute("""SELECT fingerprint,project_url FROM x_discovery_leads
                WHERE state='queued' AND project_url IS NOT NULL
                ORDER BY picked DESC,rank DESC""").fetchall()
            for row in rows:
                if repo := aliases.get(row["project_url"]):
                    self.db.execute("""INSERT INTO social_project_leads
                        (repository,first_seen,last_seen,seen_x,seen_telegram) VALUES (?,?,?,1,0)
                        ON CONFLICT(repository) DO UPDATE SET seen_x=1,last_seen=excluded.last_seen""",
                        (repo, now, now))
                    self.db.execute("""UPDATE x_discovery_leads SET state='project_matched',project_url=?
                        WHERE fingerprint=?""", (repo, row[0]))
                    matched += 1
        return matched

    def run(self, account, credentials: Path, *, allow_read, catalog, provider=None):
        provider = provider or SuperpowersTimeline()
        collector = XCollection(self.db, provider, credentials)
        selected = collector._key(account)
        if selected is None:
            return {"search": "credential_missing"}
        slot, key = selected
        outcomes = {"search": self._dispatch(account, slot, key, "search", provider, catalog)}
        if allow_read:
            outcomes["lead_read"] = self._dispatch(account, slot, key, "lead_read", provider, catalog)
        return outcomes

    def _dispatch(self, account, slot, key, kind, provider, catalog):
        now = time.time()
        day = utc_start(now)
        with transaction(self.db):
            self._expire(now)
            lead = None
            if kind == "lead_read":
                lead = self.db.execute("""SELECT * FROM x_discovery_leads WHERE picked=1 AND state='queued'
                    AND project_url IS NULL AND read_attempted=0 ORDER BY expires_at LIMIT 1""").fetchone()
                if lead is None:
                    return "no_pending_pick"
            reason = XQuota(self.db).reserve_discovery(account, kind, slot, now)
            if reason != "reserved":
                return reason
            if lead:
                self.db.execute("UPDATE x_discovery_leads SET read_attempted=1 WHERE fingerprint=?", (lead[0],))
        found, saved = 0, 0
        try:
            if kind == "search":
                theme, query = THEMES[(day // DAY) % len(THEMES)]
                since = datetime.fromtimestamp(now - DAY, UTC).date().isoformat()
                result = provider.tool(key, "twitter-search", {
                    "query": f"{query} since:{since} -filter:retweets", "count": PAGE,
                })
                found, ranked = rank_search(result, now)
                with transaction(self.db):
                    for pid, links, score, expiry, metrics in ranked:
                        saved += self._save(pid, links, expiry, picked=False, rank=score, catalog=catalog)
                        fingerprint = hashlib.sha256(pid.encode("ascii")).hexdigest()
                        if self.db.execute("""SELECT 1 FROM x_discovery_leads WHERE fingerprint=?
                                AND expires_at>? AND state<>'expired'""", (fingerprint, now)).fetchone():
                            # Observations share the existing lead's expiry and never extend it.
                            self.db.execute("""INSERT INTO x_discovery_metrics VALUES (?,?,?,?,?)
                                ON CONFLICT(fingerprint) DO UPDATE SET observed_at=excluded.observed_at,
                                likes=excluded.likes,reposts=excluded.reposts,replies=excluded.replies""",
                                (fingerprint, now, *metrics))
            else:
                tweet = read_tweet(provider, key, lead["post_id"])
                links = _links(tweet)
                found = 1
                with transaction(self.db):
                    saved = int(bool(links) and self.db.execute("""UPDATE x_discovery_leads SET project_url=?
                        WHERE fingerprint=? AND project_url IS NULL AND state='queued' AND expires_at>?""",
                        (next((url for url in links if url in catalog), links[0]),
                         lead[0], time.time())).rowcount)
            outcome = "ok"
        except ProviderFailure as error:
            outcome = error.kind
            if outcome in {"quota_exhausted", "rate_limited"}:
                until = max(now + error.delay, day + DAY if outcome != "rate_limited" else now + 300)
                with self.db:
                    self.db.execute("""INSERT INTO x_provider_holds VALUES (?,?)
                        ON CONFLICT(account) DO UPDATE SET until_at=max(until_at,excluded.until_at)""", (account, until))
        with self.db:
            self.db.execute("""UPDATE x_discovery_dispatches SET outcome=?,results=?,queued=?
                WHERE account=? AND day=? AND kind=?""", (outcome, found, saved, account, day, kind))
        stats = {"status": outcome, "returned": found, "queued": saved}
        if kind == "search":
            stats["theme"] = theme
        return stats


def catalog_aliases(catalog):
    return {url: repo for repo, project in catalog.items()
            for url in (repo, *(source.url for source in project.candidate.sources))}
