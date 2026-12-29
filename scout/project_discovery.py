"""Local project-link discovery, with separate reviewed documentation for AI."""

import json
import re
import time
from dataclasses import asdict, dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .control import transaction
from .feed_store import digest
from .investigation_cli import read_json
from .local import ScoutError
from .operations import Operations, QueueFull, utc_start
from .public_research import DEFAULT_ALLOWED_HOSTS
from .research import Candidate, ResearchFailure, read_candidate
from .research_progress import reviewable_url
from .research_transport import public_request
from .source_permissions import ACTIVE_FEED_GRANT

_NON_TOOL_OFFICIAL_HOSTS = frozenset({
    "github.com", "api.github.com", "raw.githubusercontent.com", "docs.github.com",
    "docs.python.org", "www.python.org", "www.gnu.org", "opensource.org",
    "aifree.dev", "simonwillison.net", "arxiv.org",
    "www.testingcatalog.com", "testingcatalog.com", "the-decoder.com", "techcrunch.com",
})
_TCO_LINK = re.compile(r"https://t\.co/[A-Za-z0-9]{1,32}")
_SHORT_LINK_SCHEMA = """CREATE TABLE IF NOT EXISTS x_short_link_cache (
    short_url TEXT PRIMARY KEY,
    destination TEXT,
    resolved_at REAL NOT NULL
)"""
_HUB_HOSTS_REQUIRE_PATH = frozenset({
    "huggingface.co", "ollama.com", "openai.com", "anthropic.com", "www.anthropic.com",
    "blog.google", "deepmind.google", "ai.google.dev", "modelscope.cn", "modelscope.ai",
    "blog.cloudflare.com", "developers.cloudflare.com", "cloudflare.com", "aws.amazon.com",
    "research.nvidia.com", "www.iplaysoft.com", "www.ahhhhfs.com", "github.blog", "blog.github.com",
})
_SKIP_OFFICIAL_SEGMENTS = frozenset({
    "login", "signin", "signup", "register", "terms", "privacy", "about",
    "contact", "careers", "legal", "cookie", "cookies", "auth", "referral", "form",
})
_TRACKING_PARAMS = frozenset({"ref", "s", "t", "fbclid", "gclid", "mc_cid", "mc_eid"})

METADATA_FEEDS = frozenset({
    "https://simonwillison.net/atom/entries/",
    "https://hnrss.org/show",
    "https://podcast.latent.space/misc.xml",
    "https://zenn.dev/topics/ai/feed",
    "https://qiita.com/tags/ai/feed",
    "https://www.v2ex.com/feed/tab/tech.xml",
    "https://mshibanami.github.io/GitHubTrendingRSS/daily/all.xml",
})
REPOSITORY_PATH = re.compile(r"/[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}/?")
LINK = re.compile(r"""https://[^\s<>"']+""")
AI_TOPIC = re.compile(
    r"\b(?:ai|llms?|mcp|rag|agents?|ollama|llama|whisper|comfyui|diffusion|"
    r"speech.to.text|text.to.speech|transcrib\w*|subtitles?|image generation|"
    r"language models?|voice cloning)\b|هوش مصنوعی|مدل زبانی|大模型|人工智能|字幕|音声認識", re.I)
PRACTICAL_TOPIC = re.compile(
    r"\b(?:local|offline|workflow|tools?|free|open.source|edit\w*|generat\w*|"
    r"automat\w*|search\w*|caption\w*|transcrib\w*|subtitles?|summari\w*|"
    r"speech|video|audio|image|coding)\b|آفلاین|محلی|زیرنویس|رایگان|ローカル|本地", re.I)
SCHEMA = """
CREATE TABLE IF NOT EXISTS social_project_leads (
    repository TEXT PRIMARY KEY,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    seen_x INTEGER NOT NULL,
    seen_telegram INTEGER NOT NULL,
    input_id INTEGER UNIQUE REFERENCES editorial_inputs(id)
)
"""


# Repository URLs are existing discovery records, independent of expiring raw posts.
# Keep priority and operator requests inside the same seven-day retention window.
LEAD_LIFETIME = 7 * 86400
DEFAULT_DOCUMENT_CHECKS = 24
MAX_DOCUMENT_CHECKS = 200
DOCUMENT_SCHEMA = """CREATE TABLE IF NOT EXISTS project_document_checks (
    repository TEXT PRIMARY KEY, attempted_at REAL NOT NULL, status TEXT NOT NULL,
    retry_at REAL, revision TEXT, copyright TEXT, excerpt TEXT
)"""
QUEUE_SCHEMA = """CREATE TABLE IF NOT EXISTS project_review_queue (
    repository TEXT PRIMARY KEY REFERENCES social_project_leads(repository) ON DELETE CASCADE,
    priority INTEGER NOT NULL DEFAULT 0, seen_web INTEGER NOT NULL DEFAULT 0,
    requested_at REAL, requested_by INTEGER, individual INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0
)"""
LIMIT_SCHEMA = f"""CREATE TABLE IF NOT EXISTS project_review_settings (
    id INTEGER PRIMARY KEY CHECK(id=1), daily_checks INTEGER NOT NULL CHECK(daily_checks BETWEEN 1 AND {MAX_DOCUMENT_CHECKS})
)"""


def upgrade_document_limit(db):
    schema = db.execute("SELECT sql FROM sqlite_schema WHERE name='project_review_settings'").fetchone()
    if schema and f"BETWEEN 1 AND {MAX_DOCUMENT_CHECKS}" not in schema[0].upper():
        # The prior release's CHECK constraint must be widened before accepting a higher limit.
        db.execute("ALTER TABLE project_review_settings RENAME TO project_review_settings_previous")
        db.execute(LIMIT_SCHEMA)
        db.execute("INSERT INTO project_review_settings SELECT * FROM project_review_settings_previous")
        db.execute("DROP TABLE project_review_settings_previous")


def repository_url(value):
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.netloc.casefold() != "github.com" or parts.query
            or parts.fragment or not REPOSITORY_PATH.fullmatch(parts.path)):
        return None
    path = parts.path.rstrip("/").removesuffix(".git")
    if path.rsplit("/", 1)[-1] in {"", ".", ".."}:
        return None
    return "https://github.com" + path.lower()


@dataclass(frozen=True)
class Project:
    candidate: Candidate
    license_url: str
    permission_basis: str


def project_signals(repository, title=""):
    # Repository slugs and permitted titles are discovery signals. They never
    # become claims, model input, or evidence of a product capability.
    text = repository.rsplit("/", 1)[-1].replace("-", " ").replace("_", " ") + " " + title
    return bool(AI_TOPIC.search(text)), bool(PRACTICAL_TOPIC.search(text))


class ProjectBacklog:
    def __init__(self, db):
        self.db = db
        in_transaction = db.in_transaction
        for statement in (SCHEMA, DOCUMENT_SCHEMA, QUEUE_SCHEMA, LIMIT_SCHEMA):
            self.db.execute(statement)
        limit_schema=db.execute("SELECT sql FROM sqlite_schema WHERE name='project_review_settings'").fetchone()
        if limit_schema and f"BETWEEN 1 AND {MAX_DOCUMENT_CHECKS}" not in limit_schema[0].upper():
            if in_transaction:
                upgrade_document_limit(db)
            else:
                with transaction(db):
                    upgrade_document_limit(db)
        if not db.execute("SELECT 1 FROM project_review_settings WHERE id=1").fetchone():
            self.db.execute("INSERT OR IGNORE INTO project_review_settings VALUES (1,?)", (DEFAULT_DOCUMENT_CHECKS,))
        if not in_transaction:
            db.commit()

    def limit(self):
        return self.db.execute("SELECT daily_checks FROM project_review_settings").fetchone()[0]

    def configure(self, value):
        if type(value) is not int or not 1 <= value <= MAX_DOCUMENT_CHECKS:
            raise ValueError(f"Documentation checks must be between 1 and {MAX_DOCUMENT_CHECKS}.")
        in_transaction = self.db.in_transaction
        self.db.execute("UPDATE project_review_settings SET daily_checks=? WHERE id=1", (value,))
        if not in_transaction:
            self.db.commit()

    def usage(self, now=None):
        now = time.time() if now is None else now
        return self.db.execute("SELECT count(*) FROM project_document_checks WHERE attempted_at>=? AND attempted_at<?",
                               (utc_start(now), utc_start(now) + 86400)).fetchone()[0]

    def rows(self, now=None):
        now = time.time() if now is None else now
        rows = []
        for row in self.db.execute("""SELECT l.*,coalesce(q.priority,0) AS priority,
            coalesce(q.skipped,0) AS skipped,coalesce(q.seen_web,0) AS seen_web,
            q.requested_at,coalesce(q.individual,0) AS individual,c.status AS check_status,c.retry_at,c.attempted_at,
            (SELECT max(e.id) FROM editorial_jobs e WHERE e.input_id=l.input_id) AS editorial_id
            FROM social_project_leads l LEFT JOIN project_review_queue q USING(repository)
            LEFT JOIN project_document_checks c USING(repository)
            WHERE l.last_seen>=? ORDER BY l.first_seen,l.repository""", (now - LEAD_LIFETIME,)):
            item = dict(row)
            ai, practical = project_signals(item["repository"])
            if not item["priority"]:
                if item["seen_x"] or item["seen_telegram"]:
                    item["priority"] = 60 + 10 * ai + 5 * practical
                elif ai:
                    item["priority"] = 35 + 10 * practical
            item["key"] = digest(item["repository"])[:32]
            item["can_request"] = item["input_id"] is None and (
                item["check_status"] in (None,"eligible") or item["retry_at"] is not None)
            item["ready"] = item["can_request"] and not item["skipped"] and (
                item["check_status"] is None or (
                    item["retry_at"] is not None and item["retry_at"] <= now
                    and item["attempted_at"] < utc_start(now)))
            rows.append(item)
        return rows

    def queue(self, actor, key=None, *, repositories=None):
        now = time.time()
        with transaction(self.db):
            rows = [r for r in self.rows(now) if r["can_request"] and repository_url(r["repository"]) == r["repository"]
                    and (key is None or r["key"] == key)
                    and (repositories is None or r["repository"] in repositories)]
            if key is not None and len(rows) != 1:
                return 0
            if key is None:
                rows = [r for r in rows if not r["skipped"] and r["requested_at"] is None
                        and r["check_status"] != "eligible"]
            self.db.executemany("""INSERT INTO project_review_queue(repository,requested_at,requested_by,individual)
                VALUES (?,?,?,?) ON CONFLICT(repository) DO UPDATE SET
                requested_at=excluded.requested_at,requested_by=excluded.requested_by,individual=excluded.individual,skipped=0""",
                ((r["repository"], now, actor, int(key is not None)) for r in rows))
            return len(rows)

    def skip(self, actor, key):
        with transaction(self.db):
            rows = [r for r in self.rows() if r["key"] == key and r["can_request"]]
            if len(rows) != 1:
                return False
            self.db.execute("""INSERT INTO project_review_queue(repository,skipped,requested_by)
                VALUES (?,1,?) ON CONFLICT(repository) DO UPDATE SET
                skipped=1,requested_at=NULL,individual=0,requested_by=excluded.requested_by""",
                (rows[0]["repository"], actor))
            return True


def load_catalog(path):
    rows = read_json(path, 64_000)
    if not isinstance(rows, list) or len(rows) > 50:
        raise ValueError("Expected a bounded project documentation catalog.")
    catalog = {}
    for row in rows:
        repository = repository_url(row["repository"])
        if repository is None or repository in catalog or repository != row["repository"]:
            raise ValueError("Expected a unique canonical project repository.")
        candidate = read_candidate(row)
        prefix = urlsplit(repository).path.lower() + "/"

        def project_document(url):
            parts = urlsplit(reviewable_url(url))
            return parts.netloc == "raw.githubusercontent.com" and parts.path.lower().startswith(prefix)

        basis = row["permission_basis"]
        license_url = row["license_url"]
        if (not isinstance(basis, str) or not basis.strip() or not project_document(license_url)
                or not candidate.name.startswith(("[X] ", "[Telegram] ", "[Both] "))
                or not candidate.claims or not candidate.sources
                or any(s.kind != "official" or not project_document(s.url) for s in candidate.sources)):
            raise ValueError("Projects need a labeled candidate and exact reviewed documentation and license URLs.")
        catalog[repository] = Project(candidate, license_url, basis.strip())
    return catalog


def official_ai_url(value):
    """Return a normalized allowlisted non-GitHub official AI tool/model URL, or None."""
    if not isinstance(value, str):
        return None
    raw = value.strip().rstrip(".,);]!?")
    if not raw or repository_url(raw):
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.netloc:
        return None
    query_pairs = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    cleaned = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_pairs), ""))
    try:
        clean = reviewable_url(cleaned)
    except (ScoutError, ValueError):
        return None
    parts = urlsplit(clean)
    host = (parts.hostname or "").lower()
    if host not in DEFAULT_ALLOWED_HOSTS or host in _NON_TOOL_OFFICIAL_HOSTS:
        return None
    path = parts.path.rstrip("/")
    if not path and host in _HUB_HOSTS_REQUIRE_PATH:
        return None
    if path:
        first = path.lstrip("/").split("/", 1)[0].lower()
        if first in _SKIP_OFFICIAL_SEGMENTS:
            return None
    return clean


class ProjectDiscovery:
    def __init__(self, db, catalog, *, telegram, x):
        self.db = db
        self.catalog = catalog
        self.telegram = telegram
        self.x = x
        self.priorities = {}
        self.backlog = ProjectBacklog(db)

    def _source_links(self, *, telegram_window=1209600):
        has_cache = bool(self.db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='x_short_link_cache'"
        ).fetchone())
        for handle in self.telegram:
            rows = self.db.execute("""SELECT p.links_json FROM telegram_posts p
                JOIN telegram_sources s USING(channel_id)
                WHERE lower(s.username)=? AND s.enabled=1 AND s.removed=0
                  AND unixepoch(p.posted_at)>=unixepoch('now')-?
                ORDER BY p.posted_at DESC,p.message_id DESC LIMIT 250""", (handle, telegram_window))
            for row in rows:
                for url in json.loads(row[0]):
                    if isinstance(url, str):
                        yield ("telegram", url)
        for handle in self.x:
            rows = self.db.execute("""SELECT p.text FROM x_timeline_posts p
                JOIN x_sources s ON s.id=p.source_id JOIN x_collection_state c ON c.source_id=s.id
                JOIN x_source_allocations a ON a.source_id=s.id
                JOIN x_provider_accounts q ON q.label=a.account
                WHERE s.handle=? AND s.monitoring_requested=1 AND s.removed=0 AND c.authorized=1
                  AND q.plan='free' AND q.approved=1 AND p.posted_at>unixepoch('now')-259200
                ORDER BY p.posted_at DESC,p.post_id DESC LIMIT 250""", (handle,))
            for row in rows:
                for match in LINK.finditer(row[0]):
                    raw = match.group().rstrip(".,);]!?")
                    if has_cache and _TCO_LINK.fullmatch(raw):
                        cached = self.db.execute(
                            "SELECT destination FROM x_short_link_cache WHERE short_url=?", (raw,)
                        ).fetchone()
                        if cached and cached[0]:
                            yield ("x", cached[0])
                        continue
                    yield ("x", raw)

    async def expand_x_short_links(self, *, fetch=None, limit=40, now=None):
        """Resolve X t.co short links via 1-hop Location header only (never fetches destination pages)."""
        now = time.time() if now is None else now
        self.db.execute(_SHORT_LINK_SCHEMA)
        shorts = []
        seen = set()
        for handle in self.x:
            rows = self.db.execute("""SELECT p.text FROM x_timeline_posts p
                JOIN x_sources s ON s.id=p.source_id JOIN x_collection_state c ON c.source_id=s.id
                JOIN x_source_allocations a ON a.source_id=s.id
                JOIN x_provider_accounts q ON q.label=a.account
                WHERE s.handle=? AND s.monitoring_requested=1 AND s.removed=0 AND c.authorized=1
                  AND q.plan='free' AND q.approved=1 AND p.posted_at>unixepoch('now')-259200
                ORDER BY p.posted_at DESC,p.post_id DESC LIMIT 250""", (handle,))
            for row in rows:
                for match in _TCO_LINK.finditer(row[0] or ""):
                    short = match.group()
                    if short not in seen:
                        seen.add(short)
                        shorts.append(short)
        fetcher = fetch or public_request
        resolved = 0
        checked = 0
        for short in shorts:
            if checked >= limit:
                break
            if self.db.execute("SELECT 1 FROM x_short_link_cache WHERE short_url=?", (short,)).fetchone():
                continue
            checked += 1
            dest = None
            try:
                data = await fetcher(short, ["t.co"], "x_short_link")
                if isinstance(data, dict) and isinstance(data.get("destination"), str):
                    dest = data["destination"]
            except (ResearchFailure, ScoutError, OSError, ValueError):
                dest = None
            with transaction(self.db):
                self.db.execute(
                    "INSERT OR IGNORE INTO x_short_link_cache(short_url,destination,resolved_at) VALUES (?,?,?)",
                    (short, dest, now),
                )
            if dest:
                resolved += 1
        return resolved

    def discover(self):
        links = list(self._source_links())
        for _, url in links:
            if repo := repository_url(url):
                ai, practical = project_signals(repo)
                self._prioritize(repo, 60 + 10 * ai + 5 * practical)
        return self._remember(links)

    def _prioritize(self, repo, score):
        self.priorities[repo] = max(score, self.priorities.get(repo, 0))

    def discover_x_leads(self):
        # Pasted and ranked search links are discovery leads. No new timeline
        # read or social text is needed to check their own documentation.
        if not self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='x_discovery_leads'").fetchone():
            return (0, 0)
        links = []
        for url,picked,rank in self.db.execute("""SELECT project_url,picked,rank FROM x_discovery_leads
                WHERE expires_at>unixepoch() AND state<>'expired'
                  AND project_url IS NOT NULL ORDER BY picked DESC,rank DESC LIMIT 25"""):
            if repo := repository_url(url):
                self._prioritize(repo, 100 if picked else 50 + min(15, max(0,rank)))
                links.append(("x", repo))
        return self._remember(links)

    def discover_monid_leads(self):
        if not self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='monid_discovery_items'").fetchone():
            return (0,0)
        links = []
        for url, in self.db.execute("""SELECT DISTINCT project_url FROM monid_discovery_items
                WHERE observed>unixepoch()-86400 AND project_url IS NOT NULL"""):
            if repo := repository_url(url):
                self._prioritize(repo,75)
                links.append(("web",repo))
        return self._remember(links)

    def discover_web(self, metadata_feeds):
        """Read only the saved links from bounded, currently authorized feed scopes."""
        web = set()
        for url, source, grant in metadata_feeds:
            rows = self.db.execute(f"""SELECT o.url,o.title FROM feed_occurrences o
                JOIN feed_sources s ON s.id=o.source_id
                WHERE {ACTIVE_FEED_GRANT} AND s.id=? AND s.url=? AND s.grant_id=? AND s.ai=0
                  AND o.collected_at>=unixepoch('now')-86400
                ORDER BY o.collected_at DESC,o.id DESC LIMIT 250""", (source, url, grant))
            for link, title in rows:
                if repo := repository_url(link):
                    ai, practical = project_signals(repo, title)
                    focused = urlsplit(url).hostname in ("zenn.dev", "qiita.com")
                    # Retain link discovery and dedup for all items, but only
                    # prioritize AI-related projects or explicitly AI-focused feeds.
                    web.add(repo)
                    if repo in self.catalog or ai or focused:
                        self._prioritize(repo, 20 + 15 * ai + 10 * practical + 5 * focused)
        return self._remember(("web", project) for project in web)

    def _remember(self, links):
        found = {}
        for platform, url in links:
            if project := repository_url(url):
                found.setdefault(project, set()).add(platform)
        now = time.time()
        with transaction(self.db):
            self.db.execute("DELETE FROM social_project_leads WHERE input_id IS NULL AND last_seen<?",
                            (now - LEAD_LIFETIME,))
            self.db.executemany("""INSERT INTO social_project_leads (repository,first_seen,last_seen,seen_x,seen_telegram)
                VALUES (?,?,?,?,?) ON CONFLICT(repository) DO UPDATE SET last_seen=excluded.last_seen,
                seen_x=max(seen_x,excluded.seen_x),seen_telegram=max(seen_telegram,excluded.seen_telegram)""",
                ((url, now, now, int("x" in seen), int("telegram" in seen)) for url, seen in found.items()))
            self.db.executemany("""INSERT INTO project_review_queue(repository,priority,seen_web)
                VALUES (?,?,?) ON CONFLICT(repository) DO UPDATE SET priority=max(priority,excluded.priority),
                seen_web=max(seen_web,excluded.seen_web)""",
                ((url, self.priorities.get(url,0), int("web" in seen)) for url,seen in found.items()))
        return len(found), sum(url in self.catalog for url in found)

    def admit(self, editorial):
        admitted = 0
        if not editorial.status()["enabled"] or Operations(self.db).expired():
            return admitted
        for repository, project in self.catalog.items():
            try:
                with transaction(self.db):
                    if not self.db.execute("""SELECT 1 FROM social_project_leads l
                        LEFT JOIN project_review_queue q USING(repository)
                        WHERE l.repository=? AND l.input_id IS NULL AND l.last_seen>=?
                          AND coalesce(q.skipped,0)=0""", (repository,time.time()-LEAD_LIFETIME)).fetchone():
                        continue
                    payload = asdict(project.candidate)
                    payload["attribution"] = {"repository": repository, "license": project.license_url,
                                              "permission_basis": project.permission_basis}
                    job, created = editorial._admit_fixture(project.candidate.name,
                        json.dumps(payload, ensure_ascii=False), digest("reviewed-project:" + repository))
                    self.db.execute("""UPDATE social_project_leads SET input_id=(
                        SELECT input_id FROM editorial_jobs WHERE id=?) WHERE repository=?""", (job, repository))
                    admitted += int(created)
            except QueueFull:
                break
        return admitted

    def official_links(self):
        """Extract distinct allowlisted non-GitHub official AI URLs from recent X & Telegram links only."""
        found = {}
        # Keep Telegram official news/tool lookback tight (4 days) so old news never re-enters.
        for platform, raw in self._source_links(telegram_window=4 * 86400):
            if url := official_ai_url(raw):
                found.setdefault(url, platform)
        if self.db.execute("SELECT 1 FROM sqlite_schema WHERE name='x_discovery_leads'").fetchone():
            for (raw,) in self.db.execute("""SELECT project_url FROM x_discovery_leads
                    WHERE expires_at>unixepoch() AND state<>'expired'
                      AND project_url IS NOT NULL ORDER BY picked DESC,rank DESC LIMIT 25"""):
                if url := official_ai_url(raw):
                    found.setdefault(url, "x")
        return [(platform, url) for url, platform in found.items()]

    async def admit_official_links(self, editorial, reviewer_id=0, *, fetch=None, limit=10, now=None):
        """Fetch only the public official destination page and stage it for editorial review (no social text enters AI)."""
        now = time.time() if now is None else now
        self.db.execute("""CREATE TABLE IF NOT EXISTS social_official_leads (
            url TEXT PRIMARY KEY,
            platform TEXT NOT NULL,
            discovered_at REAL NOT NULL,
            status TEXT NOT NULL,
            job_id INTEGER
        )""")
        if not editorial.status()["enabled"] or Operations(self.db).expired():
            return 0
        fetcher = fetch or public_request
        admitted = 0
        checked = 0
        for platform, url in self.official_links():
            if admitted >= limit or checked >= limit * 2:
                break
            if self.db.execute("SELECT 1 FROM social_official_leads WHERE url=?", (url,)).fetchone():
                continue
            checked += 1
            host = (urlsplit(url).hostname or "").lower()
            try:
                data = await fetcher(url, [host], "document")
            except (ResearchFailure, ScoutError, OSError, ValueError):
                data = None
            text = (data.get("text") or "").strip() if isinstance(data, dict) and "error" not in data else ""
            if not text:
                with transaction(self.db):
                    self.db.execute(
                        "INSERT OR IGNORE INTO social_official_leads(url,platform,discovered_at,status,job_id) VALUES (?,?,?,?,NULL)",
                        (url, platform, now, "fetch_failed"),
                    )
                continue
            title = re.sub(r"\s+", " ", (data.get("title") or f"{host}{urlsplit(url).path}")).strip()[:110]
            excerpt = re.sub(r"\s+", " ", text)[:520]
            payload = {
                "name": f"[Both] {title}",
                "summary": f"{title}\n{excerpt}\nOfficial link: {url}",
                "sources": [{"url": url, "kind": "official"}],
                "claims": [],
            }
            try:
                draft_id = editorial.stage_candidate(payload)
                job_id, created = editorial.submit_candidate(draft_id, reviewer_id)
                with transaction(self.db):
                    self.db.execute(
                        "INSERT OR IGNORE INTO social_official_leads(url,platform,discovered_at,status,job_id) VALUES (?,?,?,?,?)",
                        (url, platform, now, "admitted", job_id),
                    )
                admitted += int(bool(created))
            except (QueueFull, ScoutError):
                break
        return admitted
