"""Owner-only source drilldown. Resolve project mentions from retained links on demand."""
import json

from .project_discovery import LINK, METADATA_FEEDS, repository_url
from .investigation_store import InvestigationStore
from .operations import Operations
from .source_permissions import ACTIVE_FEED_GRANT, ACTIVE_TELEGRAM_GRANT, ACTIVE_X_GRANT, ELIGIBLE_INPUT


QUERIES = {
    "tg": """SELECT p.message_id,p.posted_at,p.links_json,a.input_id,s.username
        FROM telegram_posts p JOIN telegram_sources s USING(channel_id)
        LEFT JOIN telegram_ai_posts a USING(channel_id,message_id)
        WHERE p.channel_id=? AND s.removed=0 ORDER BY p.posted_at DESC,p.message_id DESC""",
    "x": """SELECT p.post_id,datetime(p.posted_at,'unixepoch'),p.text,a.input_id,s.handle
        FROM x_timeline_posts p JOIN x_sources s ON s.id=p.source_id
        LEFT JOIN x_ai_inputs a ON a.post_id=p.post_id AND EXISTS
            (SELECT 1 FROM x_ai_grants g WHERE g.id=a.grant_id AND g.source_id=p.source_id)
        WHERE p.source_id=? AND s.removed=0 AND p.posted_at>unixepoch()-86400 ORDER BY p.posted_at DESC""",
    "web": """SELECT o.id,datetime(o.collected_at,'unixepoch'),o.url,f.input_id,NULL
        FROM feed_occurrences o LEFT JOIN feed_inputs f ON f.occurrence_id=o.id
        WHERE o.source_id=? ORDER BY o.collected_at DESC,o.id DESC""",
}


def repository_links(kind, raw):
    if kind == "tg":
        links = json.loads(raw)
    elif kind == "x":
        links = [link.rstrip(".,);]!?") for link in LINK.findall(raw)]
    else:
        links = [raw]
    return {repo for link in links if isinstance(link,str) and (repo := repository_url(link))}


def shared_project_source(db,kind,source):
    if kind == "tg":
        return db.execute("""SELECT 1 FROM telegram_sources WHERE channel_id=? AND removed=0
            AND username IS NOT NULL AND username<>''""", (source,)).fetchone() is not None
    if kind == "web":
        row = db.execute(f"""SELECT s.url FROM feed_sources s
            WHERE s.id=? AND {ACTIVE_FEED_GRANT} AND s.ai=0""",(source,)).fetchone()
        return row is not None and row[0] in METADATA_FEEDS
    return db.execute("SELECT 1 FROM x_sources WHERE id=? AND removed=0",(source,)).fetchone() is not None


def project_repositories(db, kind, source):
    # Local matching only: neither original titles nor social text leave SQLite.
    # Match already recorded public repository leads and retain the X age cutoff.
    return {repo for row in db.execute(QUERIES[kind] + " LIMIT 500", (source,))
            for repo in repository_links(kind,row[2])}


def related(db, kind, source, page, *, size=6):
    query = QUERIES[kind]
    total = db.execute(f"SELECT count(*) FROM ({query})", (source,)).fetchone()[0]
    rows = db.execute(query + " LIMIT ? OFFSET ?", (source, size, page * size))
    projects = {}
    if db.execute("SELECT 1 FROM sqlite_schema WHERE name='social_project_leads'").fetchone():
        projects = dict(db.execute("SELECT repository,input_id FROM social_project_leads WHERE input_id IS NOT NULL"))
    items = []
    for identifier, date, raw, direct, handle in rows:
        inputs = {projects.get(repo) for repo in repository_links(kind,raw)}
        inputs.add(direct)
        matches = []
        for key in sorted(inputs - {None})[:4]:
            item = db.execute(f"""SELECT e.id,i.name,e.state,j.id AS report_id,
                    coalesce(json_extract(r.evaluation,'$.next_action'),e.state) AS action
                FROM editorial_inputs i JOIN editorial_jobs e ON e.input_id=i.id
                LEFT JOIN editorial_results r ON r.job_id=e.id
                LEFT JOIN investigation_jobs j ON j.editorial_id=e.id
                WHERE i.id=? AND {ELIGIBLE_INPUT} ORDER BY e.id DESC,j.id DESC LIMIT 1""", (key,)).fetchone()
            if item:
                matches.append((key == direct, item))
        link = raw if kind == "web" else ""
        if handle and handle.replace("_", "").isalnum():
            if kind == "tg":
                link = f"https://t.me/{handle}/{identifier}"
            elif kind == "x":
                link = f"https://x.com/{handle}/status/{identifier}"
        items.append((identifier, date, matches, link))
    return total, items


# Keep feed occurrences assigned to the source that admitted them. A shared feed
# identity can appear in several feeds without creating another editorial input.
SOURCE_ITEMS = {
    "web": f"""SELECT f.input_id, o.collected_at AS timestamp,
                     f.input_id IS NULL AND EXISTS(
                         SELECT 1 FROM feed_inputs other WHERE other.item_id=o.item_id
                     ) AS shared,
                     ({ACTIVE_FEED_GRANT} AND s.ai=1 AND o.eligible_grant=s.grant_id) AS covered
        FROM feed_occurrences o LEFT JOIN feed_inputs f ON f.occurrence_id=o.id
        JOIN feed_sources s ON s.id=o.source_id
        WHERE o.source_id=:source""",
    "tg": f"""SELECT a.input_id, unixepoch(p.posted_at) AS timestamp, 0 AS shared,
                    ({ACTIVE_TELEGRAM_GRANT}) AS covered
        FROM telegram_posts p JOIN telegram_sources s USING(channel_id)
        LEFT JOIN telegram_ai_posts a USING(channel_id,message_id)
        LEFT JOIN telegram_ai_grants g ON g.id=a.grant_id
        WHERE p.channel_id=:source AND s.removed=0""",
    "x": f"""SELECT CASE WHEN pinned.source_id=p.source_id THEN entry.input_id END AS input_id,
                    p.posted_at AS timestamp,
                    entry.input_id IS NOT NULL AND pinned.source_id<>p.source_id AS shared,
                    ({ACTIVE_X_GRANT} AND length(trim(p.text))>0) AS covered
        FROM x_timeline_posts p JOIN x_sources s ON s.id=p.source_id
        LEFT JOIN x_collection_state c ON c.source_id=s.id
        LEFT JOIN x_source_allocations a ON a.source_id=s.id
        LEFT JOIN x_provider_accounts q ON q.label=a.account
        LEFT JOIN x_ai_grants g ON g.source_id=s.id AND g.revoked=0
        LEFT JOIN x_ai_inputs entry ON entry.post_id=p.post_id
        LEFT JOIN x_ai_grants pinned ON pinned.id=entry.grant_id
        WHERE p.source_id=:source AND s.removed=0 AND p.posted_at>unixepoch()-86400""",
}

SOURCE_GRANTS = {
    "web": f"""SELECT {ACTIVE_FEED_GRANT} AND s.ai=1,s.url
        FROM feed_sources s WHERE s.id=?""",
    "tg": f"""SELECT EXISTS(SELECT 1 FROM telegram_ai_grants g
        WHERE g.channel_id=s.channel_id AND {ACTIVE_TELEGRAM_GRANT}),s.title
        FROM telegram_sources s WHERE s.channel_id=? AND s.removed=0""",
    "x": """SELECT EXISTS(SELECT 1 FROM x_ai_grants g
        JOIN x_collection_state c ON c.source_id=g.source_id
        JOIN x_source_allocations a ON a.source_id=g.source_id
        JOIN x_provider_accounts q ON q.label=a.account
        WHERE g.source_id=s.id AND g.revoked=0 AND g.expires_at>unixepoch()
          AND s.monitoring_requested=1 AND c.authorized=1 AND q.plan='free' AND q.approved=1),'@'||s.handle
        FROM x_sources s WHERE s.id=? AND s.removed=0""",
}


def status(db, kind, source, reviewer):
    grant = db.execute(SOURCE_GRANTS[kind], (source,)).fetchone()
    if grant is None:
        return None
    scope = SOURCE_ITEMS[kind]
    params = {"source": source, "reviewer": reviewer}
    retained, last, linked, shared, waiting = db.execute(f"""SELECT count(*),max(timestamp),
        count(input_id),coalesce(sum(shared),0),
        count(*) FILTER (WHERE input_id IS NULL AND NOT shared AND covered)
        FROM ({scope})""", params).fetchone()
    result = dict(grant=bool(grant[0]), label=grant[1], retained=retained, last=last, linked=linked, shared=shared,
                  unlinked=retained-linked-shared, waiting=waiting, editorial_pending=0, screened=0, discarded=0,
                  research_pending=0, reports=0, supported=0, sent=0, blocked=0, failed=0,
                  sampled=0, project_matches=0)
    rows = db.execute(f"""WITH source_items AS ({scope}),
            inputs AS (SELECT DISTINCT input_id FROM source_items WHERE input_id IS NOT NULL)
        SELECT {ELIGIBLE_INPUT} AS eligible, e.state AS editorial_state,
               json_extract(r.evaluation,'$.next_action') AS decision,
               j.id AS research_id,j.state AS research_state,p.report,
               EXISTS(SELECT 1 FROM recommendation_outbox o WHERE o.input_id=i.id
                   AND o.status='sent' AND o.user_id=:reviewer) AS sent
        FROM inputs JOIN editorial_inputs i ON i.id=inputs.input_id
        LEFT JOIN editorial_jobs e ON e.id=(
            SELECT max(m.id) FROM editorial_jobs m WHERE m.input_id=i.id)
        LEFT JOIN editorial_results r ON r.job_id=e.id
        LEFT JOIN investigation_jobs j ON j.id=(
            SELECT max(t.id) FROM investigation_jobs t JOIN editorial_jobs m ON m.id=t.editorial_id
            WHERE m.input_id=i.id)
        LEFT JOIN investigation_reports p ON p.job_id=j.id""", params)
    research = InvestigationStore(db)
    for row in rows:
        eligible = bool(row["eligible"])
        result["editorial_pending"] += eligible and row["editorial_state"] in ("queued", "running")
        result["screened"] += row["decision"] is not None
        result["discarded"] += row["decision"] == "discard"
        result["research_pending"] += eligible and row["research_state"] in ("queued", "running")
        result["reports"] += row["report"] is not None
        result["sent"] += row["sent"]
        result["blocked"] += not eligible
        result["failed"] += "failed" in (row["editorial_state"], row["research_state"])
        if row["report"]:
            claims = json.loads(row["report"])["claims"]
            result["supported"] += any(
                c["status"] == "supported" and research._has_validated_support(row["research_id"], c) for c in claims)
    if kind in ("tg", "x") and retained:
        _, sample = related(db, kind, source, 0, size=25)
        result["sampled"] = len(sample)
        result["project_matches"] = sum(any(not direct for direct, _ in matches) for _, _, matches, _ in sample)
    return result


def metrics(db):
    ops = Operations(db)
    return db.execute("""SELECT
        (SELECT count(*) FROM telegram_sources WHERE removed=0),
        (SELECT count(*) FROM telegram_posts),
        (SELECT count(*) FROM x_sources WHERE removed=0),
        (SELECT count(*) FROM x_timeline_posts WHERE posted_at>unixepoch()-86400),
        (SELECT count(*) FROM feed_sources),
        (SELECT count(*) FROM feed_occurrences),
        ?,?,
        (SELECT count(*) FROM bot_rewrites),
        (SELECT count(*) FROM channel_posts WHERE message IS NOT NULL)""",
        (ops.queue_count("editorial"), ops.queue_count("research"))).fetchone()
