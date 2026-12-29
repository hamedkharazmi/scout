"""Drix10 item expansion for the bounded Scout pilot."""
import asyncio
import hashlib
import json
import re
import unicodedata
from dataclasses import replace
from urllib.parse import urlencode, urlsplit

from .control import transaction
from .feed_format import FeedEntry, plain
from .feed_store import FeedStore
from .local import ScoutError
from .public_research import FetchError, PublicFetcher
from .research import MAX_DEPTH
from .research_progress import reviewable_url

FEED = "https://blogs.drix10.com/rss.xml"
HOST = "blogs.drix10.com"
PATH = re.compile(r"/articles/([a-z0-9-]+/[a-z0-9-]+)")
HEADING = re.compile(r"^### (.+)$",re.M)
POST = re.compile(
    r"\[Original post\]\(https://(?:www\.)?(?:x\.com|twitter\.com)/"
    r"[A-Za-z0-9_]+/status/(\d+)(?:[?#][^)]*)?\)", re.I,
)
LINK = re.compile(r"(?<!!)\[[^\]\n]+\]\((https://[^\s<>()]+)\)", re.I)
SOCIAL_HOSTS = {"x.com", "twitter.com", "www.x.com", "www.twitter.com"}
MAX_DIGESTS = 12
MAX_ITEMS_PER_DIGEST = 16


def digest_slug(url):
    parsed = urlsplit(url)
    match = PATH.fullmatch(parsed.path)
    if match and (parsed.scheme, parsed.netloc, parsed.query, parsed.fragment) == ("https", HOST, "", ""):
        return match[1]
    return None


def item_links(section):
    links = []
    for candidate in LINK.findall(section):
        try:
            url = reviewable_url(candidate)
        except ScoutError:
            continue
        if urlsplit(url).hostname != HOST:
            links.append(url)
    links = list(dict.fromkeys(links))
    links.sort(key=lambda url: urlsplit(url).hostname in SOCIAL_HOSTS)
    return tuple(links[:MAX_DEPTH - 1])


def expand_digest(record, digest):
    url = record["url"]
    slug = digest_slug(url)
    if not slug or digest.get("url") != url or digest.get("slug") != slug:
        raise ValueError("Drix10 digest identity mismatch")
    titles = digest["headlines"]
    chunks = HEADING.split(digest["content"])
    if not 1 <= len(titles) <= MAX_ITEMS_PER_DIGEST or len(chunks) != 2 * len(titles) + 1:
        raise ValueError("Drix10 digest structure changed")
    items = []
    for title, heading, section in zip(titles, chunks[1::2], chunks[2::2]):
        if not heading.endswith(title):
            raise ValueError("Drix10 digest headline mismatch")
        raw = re.split(r"\n(?:Key Points:|🔗 Resources:|---)", section, 1)[0]
        text = "\n".join(line for line in raw.splitlines() if not line.lstrip().startswith(">"))
        body = plain(re.sub(r"!?\[([^\]]*)\]\([^)]+\)", r"\1", text), 700)
        name = plain(title, 180)
        if not name or not body:
            continue
        source = POST.search(section)
        anchor = "post:" + source[1] if source else "title:" + unicodedata.normalize("NFKC", name).casefold()
        identity = hashlib.sha256(f"{url}\n{anchor}".encode()).hexdigest()
        items.append(FeedEntry("drix-item:" + identity, url, name, body, record.get("published_at"), item_links(section)))
    return items


def get_digest(url):
    slug = digest_slug(url)
    if slug is None:
        raise ValueError("Unexpected Drix10 origin")
    client = PublicFetcher([HOST], timeout=6, max_bytes=180_000, max_redirects=0)
    code, _, body, media = client._request(HOST, "/api/articles?" + urlencode({"slug": slug}))
    if code != 200 or not media or media.split(";")[0].strip().lower() != "application/json":
        raise ValueError("Unexpected Drix10 API response")
    rows = json.loads(body)["items"]
    if len(rows) != 1:
        raise ValueError("Expected exactly one Drix10 digest")
    return rows[0]


class ItemFeedStore(FeedStore):
    def __init__(self, db):
        super().__init__(db)
        with transaction(db):
            db.execute("""CREATE TABLE IF NOT EXISTS drix_item_links (
                occurrence_id INTEGER PRIMARY KEY REFERENCES feed_occurrences(id) ON DELETE CASCADE,
                urls TEXT NOT NULL
            )""")

    def candidate_payload(self, item):
        payload = super().candidate_payload(item)
        if not item["entry_key"].startswith("drix-item:"):
            return payload
        row = self.db.execute("SELECT urls FROM drix_item_links WHERE occurrence_id=?", (item["id"],)).fetchone()
        links = json.loads(row["urls"]) if row else []
        # The digest is discovery provenance. Only item links enter the evidence plan.
        payload["name"] = payload["name"][:120]
        payload["discovery_url"] = item["url"]
        payload["sources"] = [{"url": url, "kind": "public"} for url in links]
        return payload

    def _record(self, entry, source, selected, now):
        if source["url"] != FEED or not entry.key.startswith("drix-item:"):
            return super()._record(entry, source, selected, now)
        if self.db.execute("""SELECT 1 FROM feed_occurrences WHERE source_id=? AND
            (entry_key=? OR (url=? AND title=? AND entry_key NOT LIKE 'drix-item:%'))""",
            (source["id"], entry.key, entry.url, entry.title)).fetchone():
            return
        identity = self.db.execute("SELECT item_id FROM feed_identities WHERE kind='drix-item' AND identity=?",
                                   (entry.key,)).fetchone()
        if identity is None:
            item_id = self.db.execute("INSERT INTO feed_items DEFAULT VALUES").lastrowid
            self.db.execute("INSERT INTO feed_identities VALUES ('drix-item',?,?)", (entry.key, item_id))
        else:
            item_id = identity[0]
        grant = source["grant_id"] if source["ai"] and selected else None
        occurrence = self.db.execute("""INSERT INTO feed_occurrences
            (item_id,source_id,entry_key,url,title,summary,published_at,collected_at,eligible_grant)
            VALUES (?,?,?,?,?,?,?,?,?)""", (item_id, source["id"], entry.key, entry.url, entry.title, entry.summary,
                                         entry.published_at, now, grant)).lastrowid
        if grant is not None and entry.source_urls:
            self.db.execute("INSERT INTO drix_item_links VALUES (?,?)", (occurrence, json.dumps(entry.source_urls)))

    def seed_review_items(self, source_id, entries, now):
        with transaction(self.db):
            source = self.source(source_id)
            if not (source["ai"] and source["enabled"] and source["basis"] and source["expires_at"] > now):
                raise RuntimeError("Drix10 grant is inactive")
            for entry in entries:
                self._record(entry, source, True, now)


def needs_detail(entry):
    return not any(urlsplit(url).hostname not in SOCIAL_HOSTS for url in entry.source_urls)


def expand_record(record, fetch_detail):
    # The ordinary XML response has no item sections. If a richer response already
    # supplies them, only fill missing links from matching detail sections.
    if not record.get("headlines") or not record.get("content"):
        return expand_digest(record, fetch_detail(record["url"]))
    entries = expand_digest(record, record)
    if all(not needs_detail(entry) for entry in entries):
        return entries
    detail = {entry.key: entry for entry in expand_digest(record, fetch_detail(record["url"]))}
    return [replace(entry, source_urls=detail[entry.key].source_urls)
            if needs_detail(entry) and entry.key in detail and not needs_detail(detail[entry.key]) else entry
            for entry in entries]


async def expand_recent(records, selected, *, fetch_detail=get_digest):
    semaphore = asyncio.Semaphore(3)

    async def one(record):
        async with semaphore:
            try:
                return record["key"], await asyncio.to_thread(expand_record, record, fetch_detail), None
            except (FetchError,ValueError,KeyError,TypeError,TimeoutError,OSError) as error:
                return record["key"], [], getattr(error, "code", "invalid_digest")

    candidates = [row for row in records if row["key"] in selected and digest_slug(row["url"])][:MAX_DIGESTS]
    return await asyncio.gather(*(one(r) for r in candidates))
