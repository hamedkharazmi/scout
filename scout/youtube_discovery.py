"""Native YouTube search ordered by views, with short-lived public metadata only."""

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .control import transaction
from .operations import utc_start

DAY = 86400
LIMIT = 10
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
TOPICS = ("AI free tools", "AI practical workflows tutorial", "AI local open source tools")
SCHEMA = """
CREATE TABLE IF NOT EXISTS youtube_discovery_runs (
    day INTEGER PRIMARY KEY, started REAL NOT NULL, finished REAL,
    topic TEXT NOT NULL, state TEXT NOT NULL, results INTEGER NOT NULL DEFAULT 0
)
"""
ITEMS = """
CREATE TABLE IF NOT EXISTS youtube_discovery_items (
    video_id TEXT PRIMARY KEY, title TEXT NOT NULL, channel TEXT NOT NULL,
    published REAL NOT NULL, observed REAL NOT NULL, position INTEGER NOT NULL,
    views INTEGER, likes INTEGER, comments INTEGER
)
"""


class YouTubeUnavailable(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise YouTubeUnavailable("unexpected_redirect")


class YouTubeAPI:
    def __init__(self, key):
        self.key = key

    def request(self, endpoint, params):
        if endpoint not in {"search", "videos"}:
            raise ValueError("Unsupported YouTube endpoint.")
        url = "https://www.googleapis.com/youtube/v3/" + endpoint + "?" + urlencode(params)
        request = Request(url, headers={"Accept": "application/json", "X-Goog-Api-Key": self.key})
        try:
            with build_opener(NoRedirect()).open(request, timeout=12) as response:
                body = response.read(256_001)
            if len(body) > 256_000:
                raise YouTubeUnavailable("response_too_large")
            data = json.loads(body)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise YouTubeUnavailable("invalid_response")
            return data["items"]
        except HTTPError as error:
            error.close()
            raise YouTubeUnavailable(f"http_{error.code}") from None
        except (URLError, TimeoutError, OSError):
            raise YouTubeUnavailable("network_error") from None
        except (ValueError, RecursionError):
            raise YouTubeUnavailable("invalid_response") from None


def count(stats, key):
    value = stats.get(key)
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 16:
        return int(value)
    return None


def metadata(api, topic, now):
    lower = now - 2 * DAY
    items = api.request("search", {"part": "snippet", "type": "video", "q": topic,
        "publishedAfter": datetime.fromtimestamp(lower, UTC).isoformat(),
        "order": "viewCount", "maxResults": LIMIT, "safeSearch": "moderate",
        "fields": "items(id/videoId,snippet(title,channelTitle,publishedAt))"})
    if len(items) > LIMIT:
        raise YouTubeUnavailable("invalid_response")
    ordered = {}
    for item in items:
        try:
            identifier = item["id"]["videoId"]
            snippet = item["snippet"]
            title, channel = snippet["title"], snippet["channelTitle"]
            date = datetime.fromisoformat(snippet["publishedAt"].replace("Z", "+00:00"))
            published = date.timestamp()
            if not VIDEO_ID.fullmatch(identifier) or date.tzinfo is None or not lower <= published <= now:
                continue
            if not isinstance(title,str) or not isinstance(channel,str) or not title or not channel:
                continue
            ordered.setdefault(identifier,(title[:250],channel[:120],published))
        except (KeyError,TypeError,ValueError,AttributeError,OverflowError):
            continue
    if not ordered:
        return []
    details = api.request("videos", {"part":"statistics", "id":",".join(ordered),
        "fields":"items(id,statistics(viewCount,likeCount,commentCount))"})
    if len(details) > len(ordered):
        raise YouTubeUnavailable("invalid_response")
    metrics = {item["id"]:item["statistics"] for item in details if isinstance(item,dict)
               and isinstance(item.get("id"),str) and isinstance(item.get("statistics"),dict)}
    rows = []
    for position, (identifier, (title,channel,published)) in enumerate(ordered.items(),1):
        if identifier not in metrics:
            continue
        stats=metrics[identifier]
        rows.append((identifier,title,channel,published,now,position,
                     count(stats,"viewCount"),count(stats,"likeCount"),count(stats,"commentCount")))
    return rows


class YouTubeDiscovery:
    def __init__(self, db):
        self.db = db
        self.db.execute(SCHEMA)
        self.db.execute(ITEMS)
        self.db.execute("""CREATE TABLE IF NOT EXISTS youtube_discovery_status (
            id INTEGER PRIMARY KEY CHECK(id=1), checked REAL NOT NULL, state TEXT NOT NULL)""")

    def status(self):
        return self.db.execute("SELECT state,checked FROM youtube_discovery_status WHERE id=1").fetchone()

    def _status(self, state, now):
        with self.db:
            self.db.execute("""INSERT INTO youtube_discovery_status VALUES (1,?,?)
                ON CONFLICT(id) DO UPDATE SET checked=excluded.checked,state=excluded.state""",(now,state))
        return state

    def expire(self, now):
        self.db.execute("DELETE FROM youtube_discovery_items WHERE observed<=?", (now-DAY,))
        self.db.execute("DELETE FROM youtube_discovery_runs WHERE started<?", (now-7*DAY,))

    def recent(self, now=None):
        now = time.time() if now is None else now
        return self.db.execute("""SELECT * FROM youtube_discovery_items WHERE observed>?
            ORDER BY observed DESC,position LIMIT ?""", (now-DAY,LIMIT)).fetchall()

    def last_run(self):
        return self.db.execute("SELECT * FROM youtube_discovery_runs ORDER BY day DESC LIMIT 1").fetchone()

    def run(self, config, credentials: Path, *, now=None, provider=None):
        now = time.time() if now is None else now
        with transaction(self.db):
            self.expire(now)
        # Activation is a recorded operator decision covering a Free API project.
        if not isinstance(config,dict) or config.get("enabled") is not True or config.get("free_confirmed") is not True or not (
                isinstance(config.get("basis"),str) and config["basis"].strip()):
            with self.db:
                self.db.execute("DELETE FROM youtube_discovery_items")
            return self._status("not_configured",now)
        try:
            with (credentials/"youtube.discovery").open() as stream:
                key = stream.read(129).strip()
        except (OSError, UnicodeError):
            return self._status("credential_missing",now)
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,128}",key):
            return self._status("credential_missing",now)
        day = utc_start(now)
        topic = TOPICS[(day//DAY)%len(TOPICS)]
        with transaction(self.db):
            reserved = self.db.execute("""INSERT OR IGNORE INTO youtube_discovery_runs(day,started,topic,state)
                VALUES (?,?,?,'reserved')""", (day,now,topic)).rowcount
        if not reserved:
            return self._status("already_attempted",now)
        try:
            rows = metadata(provider or YouTubeAPI(key),topic,now)
        except YouTubeUnavailable as error:
            outcome,rows = str(error),[]
        else:
            outcome = "ok"
        with transaction(self.db):
            if outcome == "ok":
                self.db.execute("DELETE FROM youtube_discovery_items")
                self.db.executemany("INSERT INTO youtube_discovery_items VALUES (?,?,?,?,?,?,?,?,?)",rows)
            self.db.execute("""UPDATE youtube_discovery_runs SET state=?,finished=?,results=? WHERE day=?""",
                            (outcome,time.time(),len(rows),day))
        return self._status(outcome,time.time())
