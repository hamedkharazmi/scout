"""Optional, free-tier-only Tavily discovery and credit ledger."""

import hashlib
import json
import os
import re
import ssl
import stat
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

from .control import transaction
from .local import ScoutError
from .public_research import _PinnedHTTPSConnection
from .research import ResearchFailure, public_url
from .research_transport import public_request

HOST = "api.tavily.com"
QUERY = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}")
DAY_LIMIT, MONTH_LIMIT = 10, 200
TAVILY_SCHEMA = """
CREATE TABLE IF NOT EXISTS tavily_searches (
    id INTEGER PRIMARY KEY,
    job_id INTEGER REFERENCES investigation_jobs(id),
    started_at REAL NOT NULL,
    reported_credits INTEGER,
    error TEXT
);
CREATE INDEX IF NOT EXISTS tavily_search_date ON tavily_searches (started_at);
CREATE TABLE IF NOT EXISTS tavily_cache (
    query_hash TEXT PRIMARY KEY,
    urls TEXT NOT NULL,
    expires_at REAL NOT NULL
);
"""


class TavilyError(ScoutError):
    messages = {
        "authentication": "Tavily is missing a usable API key or rejected authentication.",
        "allowance": "Tavily's free allowance is exhausted.",
        "plan": "Scout could not confirm an active no-overage Tavily Researcher plan.",
        "rate": "Tavily rate limited the request.",
        "unavailable": "The Tavily request did not yield a usable search response.",
        "budget": "Scout's daily or monthly Tavily budget is exhausted.",
    }

    def __init__(self, code, retry_at=None):
        super().__init__(self.messages[code])
        self.code, self.retry_at = code, retry_at


def read_key():
    path = Path(os.environ.get("SCOUT_TAVILY_KEY_FILE") or Path.home() / ".config/scout/tavily.key").expanduser().absolute()
    try:
        resolved = path.resolve()
        for candidate in (Path(__file__).resolve().parents[1], Path.cwd()):
            if (candidate / ".git").exists() and resolved.is_relative_to(candidate.resolve()):
                raise TavilyError("authentication")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as handle:
            mode = os.fstat(handle.fileno())
            if not stat.S_ISREG(mode.st_mode) or mode.st_nlink != 1 or (
                os.name != "nt" and (mode.st_uid != os.getuid() or mode.st_mode & 0o077)
            ):
                raise TavilyError("authentication")
            secret = handle.read(256).decode("ascii").strip()
    except (UnicodeError, OSError, RuntimeError):
        raise TavilyError("authentication") from None
    if not re.fullmatch(r"tvly-[A-Za-z0-9_-]{12,160}", secret):
        raise TavilyError("authentication")
    return secret


def tavily_http(value, fetcher):
    """Child-only transport. A credential goes to one pinned host, with no redirects."""
    secret, query = value
    data = None if query is None else json.dumps({
        "query": query, "search_depth": "basic", "max_results": 3, "auto_parameters": False,
        "include_answer": False, "include_raw_content": False, "include_images": False, "include_usage": True,
    }).encode()
    if query is not None and not QUERY.fullmatch(query):
        return {"tavily_error": "unavailable"}
    try:
        address = fetcher._addresses(HOST)[0]
        connection = _PinnedHTTPSConnection(HOST, address, fetcher.timeout, ssl.create_default_context())
        try:
            connection.request("GET" if data is None else "POST", "/usage" if data is None else "/search", data, {
                "Authorization": "Bearer " + secret, "Accept": "application/json", "Accept-Encoding": "identity",
                "Content-Type": "application/json", "User-Agent": "ScoutPublicResearch/1.0", "Connection": "close",
            })
            res = connection.getresponse()
            code = {401: "authentication", 403: "authentication", 429: "rate", 432: "allowance", 433: "plan"}.get(res.status)
            if code:
                value = res.getheader("Retry-After") or ""
                retry = None
                try:
                    if value:
                        retry = time.time() + int(value) if value.isdecimal() and len(value) <= 8 else parsedate_to_datetime(value).timestamp()
                except (ValueError, TypeError, OverflowError):
                    pass
                return {"tavily_error": code, "retry_at": retry}
            if res.status != 200 or (res.getheader("Content-Type") or "").split(";", 1)[0].strip() != "application/json":
                return {"tavily_error": "unavailable"}
            body = res.read(128_001)
            if len(body) > 128_000:
                return {"tavily_error": "unavailable"}
        finally:
            connection.close()
        result = json.loads(body)
        if data is None:
            account, key = result["account"], result["key"]
            return {"account": {name: account.get(name) for name in ("current_plan", "plan_usage", "plan_limit", "paygo_usage", "paygo_limit")},
                    "key": {name: key.get(name) for name in ("usage", "limit")}}
        results = result["results"]
        if not isinstance(results, list):
            raise ValueError
        links = [item.get("url") for item in results[:3] if isinstance(item, dict)]
        usage = result.get("usage") or {}
        return {"urls": links, "credits": usage.get("credits")}
    except Exception:
        return {"tavily_error": "unavailable"}


class TavilySearch:
    name = "tavily"

    def __init__(self, db, day_limit=DAY_LIMIT, month_limit=MONTH_LIMIT, ttl=86400):
        if not 0 <= day_limit <= 1000 or not 0 <= month_limit <= 1000:
            raise ScoutError("Set Tavily limits between 0 and 1000 credits. Zero disables network search.")
        self.db, self.day_limit, self.month_limit, self.ttl = db, day_limit, month_limit, ttl

    def usage(self, *, job_id=None):
        current = datetime.fromtimestamp(time.time(), UTC)
        midnight = current.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        month = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
        result = {"daily_limit": self.day_limit, "monthly_limit": self.month_limit}
        for period, cutoff in (("daily", midnight), ("monthly", month), ("job", 0)):
            if period == "job" and job_id is None:
                continue
            params = (cutoff, job_id) if period == "job" else (cutoff,)
            condition = " AND job_id = ?" if period == "job" else ""
            result[period] = dict(self.db.execute("""SELECT count(*) AS requests,
                coalesce(sum(reported_credits), 0) AS reported_credits,
                coalesce(sum(coalesce(reported_credits, 1)), 0) AS reserved_credits
                FROM tavily_searches WHERE started_at >= ?""" + condition, params).fetchone())
        return result

    async def _request(self, key, query):
        try:
            value = await public_request((key, query), [HOST], "tavily")
        except ResearchFailure:
            raise TavilyError("unavailable") from None
        if "tavily_error" in value:
            raise TavilyError(value["tavily_error"], value.get("retry_at"))
        return value

    async def _verify_free(self, key):
        plan = await self._request(key, None)
        account, key_status = plan.get("account"), plan.get("key")
        if not isinstance(account, dict) or not isinstance(key_status, dict):
            raise TavilyError("plan")
        name = account.get("current_plan")
        cap, used = account.get("plan_limit"), account.get("plan_usage")
        if (not isinstance(name, str) or name.casefold() not in {"researcher", "free"}
                or type(cap) is not int or not 1 <= cap <= 1000 or type(used) is not int or used < 0
                or account.get("paygo_limit") != 0 or account.get("paygo_usage") != 0):
            raise TavilyError("plan")
        key_limit, key_used = key_status.get("limit"), key_status.get("usage")
        if used >= cap or type(key_limit) is int and key_limit > 0 and type(key_used) is int and key_used >= key_limit:
            raise TavilyError("allowance")

    async def search(self, terms, *, job_id=None, fresh=False):
        if not isinstance(terms, str) or not QUERY.fullmatch(terms):
            raise TavilyError("unavailable")
        digest = hashlib.sha256(" ".join(terms.casefold().split()).encode()).hexdigest()
        now = time.time()
        cached = self.db.execute("SELECT urls FROM tavily_cache WHERE query_hash = ? AND expires_at > ?", (digest, now)).fetchone()
        if cached and not fresh:
            return json.loads(cached[0])
        def check_local_budget():
            usage = self.usage()
            if usage["daily"]["reserved_credits"] >= self.day_limit or usage["monthly"]["reserved_credits"] >= self.month_limit:
                raise TavilyError("budget")
        check_local_budget()
        key = read_key()
        await self._verify_free(key)
        with transaction(self.db):
            check_local_budget()
            reservation = self.db.execute("INSERT INTO tavily_searches (job_id, started_at) VALUES (?, ?)", (job_id, time.time())).lastrowid
        try:
            result = await self._request(key, terms)
        except TavilyError as error:
            with self.db:
                self.db.execute("UPDATE tavily_searches SET error = ?, reported_credits = ? WHERE id = ?",
                                (error.code, 0 if error.code in {"authentication", "rate", "allowance", "plan"} else None, reservation))
            raise
        urls = []
        items = result.get("urls")
        for url in items[:3] if isinstance(items, list) else []:
            try:
                urls.append(public_url(url))
            except ScoutError:
                continue
        credits = result.get("credits")
        credits = credits if type(credits) is int and 0 <= credits <= 1000 else None
        with self.db:
            self.db.execute("UPDATE tavily_searches SET reported_credits = ? WHERE id = ?", (credits, reservation))
        if credits is not None and credits > 1:
            with self.db:
                self.db.execute("UPDATE tavily_searches SET error = 'plan' WHERE id = ?", (reservation,))
            raise TavilyError("plan")
        with self.db:
            self.db.execute("DELETE FROM tavily_cache WHERE expires_at <= ?", (now,))
            self.db.execute("""INSERT INTO tavily_cache VALUES (?, ?, ?) ON CONFLICT (query_hash) DO UPDATE
                SET urls = excluded.urls, expires_at = excluded.expires_at""", (digest, json.dumps(urls), time.time() + self.ttl))
        return urls
