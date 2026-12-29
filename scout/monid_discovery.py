"""Bounded, zero-price social search and metadata-only discovery through Monid."""

import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, parse_qs
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .control import transaction
from .local import ScoutError
from .operations import utc_start
from .project_discovery import LINK, repository_url
from .public_research import DEFAULT_ALLOWED_HOSTS
from .research_progress import reviewable_url

DAY = 86400
RECENT = 7 * DAY
LIMIT = 10
MAX_ROUNDS = 8
MIN_REDDIT_LIKES = 50
MIN_VIDEO_VIEWS = 5000
MIN_VIDEO_LIKES = 500
QUESTION_NOISE = re.compile(
    r"^(?:how do you|what(?:'s|s| is) the best|does anyone|is anyone|anyone using|can anyone|"
    r"help me|looking for|should i|is open[- ]source|is ai\b|why is\b|which ai\b|is everyone)",
    re.I,
)
_EXCLUDED_OFFICIAL_HOSTS = frozenset({"aifree.dev", "www.aifree.dev", "github.com", "api.github.com"})
PLATFORMS = ("youtube", "reddit", "tiktok")
TOPICS = (
    "free unlimited AI video image generator no credit card",
    "free AI Pro credits API method no card",
    "uncensored local AI model ollama huggingface",
)
EXTRA_TOPICS = (
    "free LLM API credits OpenRouter Gemini Claude",
    "free AI tools replace paid subscriptions",
    "best open source AI tools github release",
    "free cloud GPU VPS AI hosting no card",
    "viral AI workflow prompts automation free",
)
PLATFORM_LIMITS = {"youtube":10,"reddit":25,"tiktok":20}
ROUTES = {platform: f"/free/{platform}/search" for platform in PLATFORMS}
RUN_ID = re.compile(r"[A-Z0-9]{26}\Z")
SCHEMA = """
CREATE TABLE IF NOT EXISTS monid_discovery_runs (
    day INTEGER NOT NULL, platform TEXT NOT NULL, topic TEXT NOT NULL,
    started REAL NOT NULL, finished REAL, state TEXT NOT NULL, run_id TEXT,
    returned INTEGER NOT NULL DEFAULT 0, saved INTEGER NOT NULL DEFAULT 0,
    cost_zero INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day,platform)
)
"""
ROUND_SCHEMA = """
CREATE TABLE IF NOT EXISTS monid_discovery_rounds (
    day INTEGER NOT NULL, platform TEXT NOT NULL, topic TEXT NOT NULL,
    started REAL NOT NULL, finished REAL, state TEXT NOT NULL, run_id TEXT,
    returned INTEGER NOT NULL DEFAULT 0, saved INTEGER NOT NULL DEFAULT 0,
    cost_zero INTEGER NOT NULL DEFAULT 0, slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 7),
    PRIMARY KEY(day,platform,slot)
)
"""
RUNS = """SELECT day,platform,topic,started,finished,state,run_id,returned,saved,cost_zero,0 AS slot
    FROM monid_discovery_runs UNION ALL
    SELECT day,platform,topic,started,finished,state,run_id,returned,saved,cost_zero,slot
    FROM monid_discovery_rounds"""
ITEMS = """
CREATE TABLE IF NOT EXISTS monid_discovery_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT, platform TEXT NOT NULL, external_id TEXT NOT NULL,
    url TEXT NOT NULL, title TEXT NOT NULL, published REAL, observed REAL NOT NULL,
    likes INTEGER, comments INTEGER, shares INTEGER, views INTEGER,
    project_url TEXT, UNIQUE(platform,external_id)
)
"""


class MonidFailure(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise MonidFailure("unexpected_redirect")


def free_price(price):
    return isinstance(price,dict) and price.get("type") == "PER_CALL" and price.get("amount") == {
        "value":0,"currency":"USD"} and not any(price.get(k) for k in (
        "flatFee","variants","selectors","tiers","default","per","period","unit"))


def topic_for(day,slot=0):
    if slot<3:
        return TOPICS[(day//DAY+slot)%len(TOPICS)]
    return EXTRA_TOPICS[slot-3]


def input_for(platform, topic,slot=0):
    body = {"query":topic,"limit":PLATFORM_LIMITS[platform] if slot else LIMIT}
    if platform == "reddit":
        body.update(sort="top",postedWithin="this-week")
    elif platform == "tiktok":
        body.update(sortBy="most-liked",postedWithin="this-week")
    return {"body":body}


def valid_input(detail, payload):
    spec=detail.get("input",{})
    if detail.get("method")!="POST" or spec.get("bodyType")!="json" or any(
            spec.get(k,{}).get("required") for k in ("queryParams","pathParams")):
        return False
    schema = spec.get("body",{})
    properties = schema.get("properties",{})
    body = payload["body"]
    if not isinstance(properties,dict) or not set(body) <= properties.keys() or not set(schema.get("required",[])) <= body.keys():
        return False
    for key,value in body.items():
        prop = properties[key]
        if isinstance(value,int):
            if prop.get("type")!="integer" or not prop.get("minimum",value)<=value<=prop.get("maximum",value):
                return False
        elif prop.get("type")!="string" or not prop.get("minLength",0)<=len(value)<=prop.get("maxLength",len(value)):
            return False
        if "enum" in prop and value not in prop["enum"]:
            return False
    return True


class MonidAPI:
    def __init__(self,key,deadline=None):
        self.key=key
        self.deadline=deadline

    def _request(self,path,body=None,idempotency=None):
        headers={"Authorization":"Bearer "+self.key,"Accept":"application/json"}
        if body is not None:
            headers["Content-Type"]="application/json"
        if idempotency:
            headers["Idempotency-Key"]=idempotency
        req=Request("https://api.monid.ai"+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
        remaining=15 if self.deadline is None else self.deadline-time.monotonic()
        if remaining<=0:
            raise MonidFailure("time_budget")
        try:
            with build_opener(NoRedirect()).open(req,timeout=min(15,remaining)) as response:
                raw=response.read(750001)
            if len(raw)>750000:
                raise MonidFailure("response_too_large")
            result=json.loads(raw)
            if not isinstance(result,dict):
                raise MonidFailure("invalid_response")
            return result
        except HTTPError as error:
            error.close()
            raise MonidFailure(f"http_{error.code}") from None
        except (URLError,OSError,TimeoutError):
            raise MonidFailure("network_error") from None
        except (ValueError,RecursionError):
            raise MonidFailure("invalid_response") from None

    def search(self,platform,day,topic,slot=0):
        endpoint=ROUTES[platform]
        detail=self._request("/v1/inspect",{"provider":"sft","endpoint":endpoint})
        if detail.get("provider")!="sft" or detail.get("endpoint")!=endpoint or "free" not in detail.get("tags",[]) or not free_price(detail.get("price")):
            raise MonidFailure("free_price_unconfirmed")
        payload=input_for(platform,topic,slot)
        if not valid_input(detail,payload):
            raise MonidFailure("schema_changed")
        token=f"scout-monid-v1:{datetime.fromtimestamp(day,UTC).date().isoformat()}:{platform}"
        if slot:
            token+=f":{slot}"
        return self._request("/v1/run",{"provider":"sft","endpoint":endpoint,"input":payload,
                    "maxCost":0,"tag":"scout-trending"},token)

    def result(self,run_id):
        if not isinstance(run_id,str) or not RUN_ID.fullmatch(run_id):
            raise MonidFailure("invalid_run_id")
        return self._request("/v1/runs/"+run_id)


def approved(config):
    return isinstance(config,dict) and config.get("enabled") is True and config.get("free_confirmed") is True and (
        isinstance(config.get("basis"),str) and bool(config["basis"].strip()))


def credential(directory):
    try:
        with (Path(directory)/"monid.discovery").open() as stream:
            key=stream.read(257).strip()
    except (OSError,UnicodeError):
        return None
    return key if re.fullmatch(r"[A-Za-z0-9_-]{20,256}",key) else None


def count(value):
    return value if type(value) is int and 0<=value<=2**53-1 else None


def timestamp(value):
    if not isinstance(value,str):
        return None
    try:
        parsed=datetime.fromisoformat(value.replace("Z","+00:00"))
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError,OverflowError,OSError):
        return None


def canonical_url(platform,identifier,url):
    if not isinstance(identifier,str) or not isinstance(url,str) or len(url)>1024:
        return None
    try:
        parts=urlsplit(url)
    except ValueError:
        return None
    if parts.scheme!="https":
        return None
    if platform=="youtube" and re.fullmatch(r"[A-Za-z0-9_-]{11}",identifier):
        if parts.netloc in ("www.youtube.com","youtube.com") and (
            parts.path=="/watch" and parse_qs(parts.query).get("v")==[identifier] or
            parts.path=="/shorts/"+identifier):
            return "https://www.youtube.com/watch?v="+identifier
        if parts.netloc=="youtu.be" and parts.path=="/"+identifier:
            return "https://www.youtube.com/watch?v="+identifier
    if platform=="reddit" and re.fullmatch(r"[a-z0-9]{1,16}",identifier) and parts.netloc in ("www.reddit.com","reddit.com","old.reddit.com"):
        if re.fullmatch(r"/(?:r/[A-Za-z0-9_]{1,32}/)?comments/"+re.escape(identifier)+r"(?:/[^/]*)*/?",parts.path):
            return "https://www.reddit.com/comments/"+identifier+"/"
    if platform=="tiktok" and re.fullmatch(r"[0-9]{10,24}",identifier) and parts.netloc in ("www.tiktok.com","tiktok.com"):
        if re.fullmatch(r"/@[A-Za-z0-9_.]{1,32}/video/"+re.escape(identifier)+r"/?",parts.path):
            return "https://www.tiktok.com"+parts.path.rstrip("/")
    return None


def _has_traction(platform, likes, views):
    if platform == "reddit":
        return (likes or 0) >= MIN_REDDIT_LIKES
    return (views or 0) >= MIN_VIDEO_VIEWS or (likes or 0) >= MIN_VIDEO_LIKES


def _official_url(text):
    if not isinstance(text, str):
        return None
    repos = {
        r for match in LINK.finditer(text[:16000])
        if (r := repository_url(match.group().rstrip(".,);]!?")))
    }
    if len(repos) == 1:
        return next(iter(repos))
    if len(repos) > 1:
        return None
    official = set()
    for match in LINK.finditer(text[:16000]):
        raw = match.group().rstrip(".,);]!?")
        try:
            clean = reviewable_url(raw)
        except ScoutError:
            continue
        parts = urlsplit(clean)
        if (parts.hostname in DEFAULT_ALLOWED_HOSTS
                and parts.hostname not in _EXCLUDED_OFFICIAL_HOSTS
                and parts.path not in ("", "/")):
            official.add(clean)
    return next(iter(official)) if len(official) == 1 else None


def metadata(platform,result,observed,limit=LIMIT):
    rows=result.get("posts" if platform=="reddit" else "videos")
    if not isinstance(rows,list) or len(rows)>limit:
        raise MonidFailure("invalid_results")
    distinct={}
    for item in rows:
        if not isinstance(item,dict):
            continue
        identifier=item.get("id")
        url=canonical_url(platform,identifier,item.get("url"))
        title=item.get("title") if platform!="tiktok" else item.get("text")
        published=timestamp(item.get("postedAt"))
        if not url or not isinstance(title,str) or not title.strip() or published is not None and published>observed+300:
            continue
        likes = count(item.get("likes"))
        views = count(item.get("views"))
        if not _has_traction(platform, likes, views):
            continue
        clean_title = title.strip()[:250]
        # Extract only literal repository or allowlisted official tool links; no post bodies enter AI.
        extracted = _official_url(item.get("text")) if published is not None and published >= observed - RECENT else None
        if extracted is None and (clean_title.endswith("?") or QUESTION_NOISE.match(clean_title)):
            continue
        distinct.setdefault(identifier,(platform,identifier,url,clean_title,published,observed,
            likes,count(item.get("comments")),count(item.get("shares")),views,extracted))
    return len(rows),list(distinct.values())


class MonidDiscovery:
    def __init__(self,db):
        self.db=db
        self.db.execute(SCHEMA)
        self.db.execute(ROUND_SCHEMA)
        self.db.execute(ITEMS)
        self.db.execute("""CREATE TABLE IF NOT EXISTS monid_discovery_settings (
            id INTEGER PRIMARY KEY CHECK(id=1), rounds INTEGER NOT NULL CHECK(rounds BETWEEN 1 AND 8))""")
        if not self.db.execute("SELECT 1 FROM monid_discovery_settings WHERE id=1").fetchone():
            in_transaction=self.db.in_transaction
            self.db.execute("INSERT OR IGNORE INTO monid_discovery_settings VALUES (1,1)")
            if not in_transaction:
                self.db.commit()

    def limit(self):
        return self.db.execute("SELECT rounds FROM monid_discovery_settings WHERE id=1").fetchone()[0]

    def configure(self,rounds):
        if type(rounds) is not int or not 1<=rounds<=MAX_ROUNDS:
            raise ValueError("Choose 1 to 8 searches per platform per day.")
        in_transaction=self.db.in_transaction
        self.db.execute("UPDATE monid_discovery_settings SET rounds=? WHERE id=1",(rounds,))
        if not in_transaction:
            self.db.commit()

    def daily(self,day):
        return self.db.execute(f"""SELECT platform,count(*) AS searches,sum(returned) AS returned,
            sum(saved) AS saved,sum(cost_zero) AS free_searches FROM ({RUNS}) WHERE day=? GROUP BY platform""",
            (day,)).fetchall()

    def expire(self,now):
        self.db.execute("DELETE FROM monid_discovery_items WHERE observed<=?",(now-DAY,))
        for table in ("monid_discovery_runs","monid_discovery_rounds"):
            self.db.execute(f"DELETE FROM {table} WHERE started<? AND state<>'cost_unconfirmed'",(now-7*DAY,))

    def retained(self,platform,now=None):
        now=time.time() if now is None else now
        return self.db.execute("SELECT count(*) FROM monid_discovery_items WHERE platform=? AND observed>?",
                               (platform,now-DAY)).fetchone()[0]

    def recent(self,platform,now=None,*,page=0,limit=LIMIT):
        now=time.time() if now is None else now
        return self.db.execute("""SELECT * FROM monid_discovery_items WHERE platform=? AND observed>?
            ORDER BY CASE WHEN published>=? THEN 1 ELSE 0 END DESC,
            CASE WHEN platform='youtube' THEN views ELSE likes END DESC,published DESC,id DESC LIMIT ? OFFSET ?""",
            (platform,now-DAY,now-RECENT,limit,page*LIMIT)).fetchall()

    def admit_official_leads(self, editorial, reviewer_id=0, *, limit=5, now=None):
        """Automatically stage high-traction Monid hits with allowlisted official AI URLs for editorial review."""
        now = time.time() if now is None else now
        self.db.execute("""CREATE TABLE IF NOT EXISTS monid_admitted_leads (
            project_url TEXT PRIMARY KEY, admitted_at REAL NOT NULL, job_id INTEGER NOT NULL
        )""")
        rows = self.db.execute("""SELECT id, platform, title, url, project_url, likes, views
            FROM monid_discovery_items
            WHERE observed>? AND published>=? AND project_url IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM monid_admitted_leads a WHERE a.project_url=monid_discovery_items.project_url)
            ORDER BY CASE WHEN platform='youtube' THEN coalesce(views,0) ELSE coalesce(likes,0) END DESC, id DESC
            LIMIT ?""", (now - DAY, now - RECENT, limit * 2)).fetchall()
        admitted = 0
        for row in rows:
            if admitted >= limit:
                break
            target = row["project_url"]
            if repository_url(target):
                continue
            host = urlsplit(target).hostname
            if host not in DEFAULT_ALLOWED_HOSTS or host in _EXCLUDED_OFFICIAL_HOSTS:
                continue
            if not _has_traction(row["platform"], row["likes"], row["views"]):
                continue
            name = f"[Both] {row['title'][:110]}"
            payload = {
                "name": name,
                "summary": f"{row['title'][:240]}\nOfficial link: {target}",
                "sources": [{"url": target, "kind": "official"}],
                "claims": [],
            }
            try:
                draft_id = editorial.stage_candidate(payload)
                job_id, created = editorial.submit_candidate(draft_id, reviewer_id)
                with transaction(self.db):
                    self.db.execute(
                        "INSERT OR IGNORE INTO monid_admitted_leads(project_url, admitted_at, job_id) VALUES (?,?,?)",
                        (target, now, job_id),
                    )
                admitted += int(bool(created))
            except ScoutError:
                continue
        return admitted

    def last_run(self,platform):
        return self.db.execute(f"SELECT * FROM ({RUNS}) WHERE platform=? ORDER BY day DESC,started DESC,slot DESC LIMIT 1",
                               (platform,)).fetchone()

    def get(self,number,now=None):
        now=time.time() if now is None else now
        row=self.db.execute("SELECT * FROM monid_discovery_items WHERE id=? AND observed>?",(number,now-DAY)).fetchone()
        if not row:
            raise ScoutError("This social lead has expired.")
        return row

    def attach(self,number,url):
        target = repository_url(url)
        if not target:
            try:
                target = reviewable_url(url)
            except ScoutError:
                raise ScoutError("Use a valid HTTPS website or GitHub repository URL.") from None
        with transaction(self.db):
            row=self.get(number)
            self.db.execute("UPDATE monid_discovery_items SET project_url=? WHERE id=?",(target,row["id"]))
        return self.get(number)

    @staticmethod
    def _run_key(day,platform,slot):
        if slot:
            return "monid_discovery_rounds","day=? AND platform=? AND slot=?",(day,platform,slot)
        return "monid_discovery_runs","day=? AND platform=?",(day,platform)

    def _reserve(self,day,platform,topic,now,slot=0):
        with transaction(self.db):
            if self.db.execute(f"SELECT count(*) FROM ({RUNS}) WHERE day=? AND platform=?",(day,platform)).fetchone()[0]>=self.limit():
                return False
            if slot:
                return bool(self.db.execute("""INSERT OR IGNORE INTO monid_discovery_rounds(day,platform,topic,started,state,slot)
                    VALUES (?,?,?,?,'reserved',?)""",(day,platform,topic,now,slot)).rowcount)
            return bool(self.db.execute("""INSERT OR IGNORE INTO monid_discovery_runs(day,platform,topic,started,state)
                VALUES (?,?,?,?,'reserved')""",(day,platform,topic,now)).rowcount)

    def _finish(self,day,platform,topic,result,now,expected_id=None,slot=0):
        table,where,params=self._run_key(day,platform,slot)
        run_id=result.get("runId")
        if not isinstance(run_id,str) or not RUN_ID.fullmatch(run_id) or result.get("provider")!="sft" or result.get("endpoint")!=ROUTES[platform] or expected_id is not None and run_id!=expected_id:
            raise MonidFailure("invalid_receipt")
        # Save run ID before interpreting output, for bounded recovery without a second search.
        with self.db:
            self.db.execute(f"UPDATE {table} SET run_id=? WHERE {where}",(run_id,*params))
        if result.get("status")=="BLOCKED" and free_price(result.get("price")) and result.get("cost") in (None,{"value":0,"currency":"USD"}):
            raise MonidFailure("provider_blocked")
        if not free_price(result.get("price")) or result.get("cost")!={"value":0,"currency":"USD"}:
            raise MonidFailure("cost_unconfirmed")
        with self.db:
            self.db.execute(f"UPDATE {table} SET cost_zero=1 WHERE {where}",params)
        if result.get("status")!="COMPLETED" or result.get("providerResponse",{}).get("httpStatus")!=200:
            raise MonidFailure("provider_failed")
        if result.get("input") is not None and result["input"]!=input_for(platform,topic,slot):
            raise MonidFailure("invalid_receipt")
        output=result.get("output")
        if not isinstance(output,dict) or output.get("query")!=topic:
            raise MonidFailure("invalid_results")
        created=timestamp(result.get("createdAt"))
        observed=timestamp(result.get("completedAt"))
        if created is None or observed is None or utc_start(created)!=day or not created<=observed:
            raise MonidFailure("invalid_receipt")
        returned,rows=metadata(platform,output,observed,PLATFORM_LIMITS[platform] if slot else LIMIT)
        if observed>now+300 or observed<=now-DAY:
            raise MonidFailure("expired_result")
        with transaction(self.db):
            self.db.executemany("""INSERT INTO monid_discovery_items(platform,external_id,url,title,published,observed,
                likes,comments,shares,views,project_url) VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(platform,external_id) DO UPDATE SET url=excluded.url,title=excluded.title,
                published=excluded.published,observed=excluded.observed,likes=excluded.likes,
                comments=excluded.comments,shares=excluded.shares,views=excluded.views,
                project_url=coalesce(monid_discovery_items.project_url,excluded.project_url)
                WHERE excluded.observed>=monid_discovery_items.observed""",rows)
            self.db.execute(f"""UPDATE {table} SET state='ok',started=?,finished=?,returned=?,saved=?
                WHERE {where}""",(created,observed,returned,len(rows),*params))
        return "ok"

    def _failure(self,day,platform,error,slot=0):
        table,where,params=self._run_key(day,platform,slot)
        with self.db:
            self.db.execute(f"UPDATE {table} SET state=?,finished=? WHERE {where}",
                            (str(error),time.time(),*params))
        return str(error)

    def run(self,config,credentials,*,provider=None,now=None,receipts=None):
        now=time.time() if now is None else now
        with transaction(self.db):
            self.expire(now)
        if not approved(config):
            with self.db:
                self.db.execute("DELETE FROM monid_discovery_items")
            return {"status":"not_configured"}
        key=credential(credentials)
        if not key:
            return {"status":"credential_missing"}
        if self.db.execute(f"SELECT 1 FROM ({RUNS}) WHERE state='cost_unconfirmed'").fetchone():
            return {"status":"cost_unconfirmed"}
        deadline=time.monotonic()+40
        api=provider or MonidAPI(key,deadline)
        day=utc_start(now)
        rounds=self.limit()
        current_slot=min(rounds-1,int((now-day)*rounds//DAY))
        if self.db.execute(f"""SELECT 1 FROM ({RUNS}) WHERE day=? AND state IN
            ('provider_blocked','free_price_unconfirmed','http_401','http_402','http_403','http_429')""",(day,)).fetchone():
            return {"status":"daily_provider_hold"}
        outcomes={}
        for platform in PLATFORMS:
            if time.monotonic()+2>=deadline:
                outcomes[platform]="deferred"
                break
            # Always reserve the legacy first run for rollback and idempotency compatibility.
            prior=self.db.execute("SELECT 1 FROM monid_discovery_runs WHERE day=? AND platform=?",(day,platform)).fetchone()
            slot=current_slot if prior and receipts is None else 0
            topic=topic_for(day,slot)
            if not self._reserve(day,platform,topic,now,slot):
                outcomes[platform]="already_attempted"
                continue
            try:
                if receipts is not None:
                    # The approved first batch already ran. Read its exact existing result.
                    result=api.result(receipts[platform])
                else:
                    result=api.search(platform,day,topic,slot=slot) if slot else api.search(platform,day,topic)
                outcomes[platform]=self._finish(day,platform,topic,result,time.time(),
                    expected_id=receipts[platform] if receipts is not None else None,slot=slot)
            except MonidFailure as error:
                outcomes[platform]=self._failure(day,platform,error,slot)
                if str(error) in {"cost_unconfirmed","provider_blocked","free_price_unconfirmed","http_401","http_402","http_403","http_429","time_budget"}:
                    break
            except (ValueError,TypeError,KeyError,AttributeError,OverflowError):
                outcomes[platform]=self._failure(day,platform,MonidFailure("invalid_response"),slot)
        return outcomes
