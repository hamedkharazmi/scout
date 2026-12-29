"""Shared authorization predicates for editorials, investigations and delivery."""

ACTIVE_FEED_GRANT = "s.enabled=1 AND s.basis IS NOT NULL AND (s.expires_at IS NULL OR s.expires_at>CAST(strftime('%s','now') AS INTEGER))"
ACTIVE_TELEGRAM_GRANT = "s.enabled=1 AND s.removed=0 AND g.revoked=0 AND julianday(g.expires_at,'unixepoch')>julianday('now')"

ACTIVE_X_GRANT = """g.revoked=0 AND g.expires_at>unixepoch('now') AND s.removed=0
    AND s.monitoring_requested=1 AND c.authorized=1 AND p.posted_at>=g.since_at
    AND p.posted_at<g.until_at AND p.posted_at+86400>unixepoch('now')
    AND q.plan='free' AND q.approved=1"""
X_POST_SCOPE = """x_timeline_posts p JOIN x_sources s ON s.id=p.source_id
    JOIN x_collection_state c ON c.source_id=s.id JOIN x_source_allocations a ON a.source_id=s.id
    JOIN x_provider_accounts q ON q.label=a.account"""
ELIGIBLE_X_INPUT = f"""EXISTS (
    SELECT 1 FROM {X_POST_SCOPE} JOIN x_ai_grants g ON p.source_id=g.source_id
    JOIN x_ai_inputs b ON b.grant_id=g.id AND p.post_id=b.post_id
    WHERE b.input_id=i.id AND {ACTIVE_X_GRANT})"""

ELIGIBLE_TELEGRAM_INPUT = f"""EXISTS (
    SELECT 1 FROM telegram_ai_posts t JOIN telegram_ai_grants g ON g.id=t.grant_id
    JOIN telegram_sources s ON s.channel_id=t.channel_id
    WHERE t.input_id=i.id AND {ACTIVE_TELEGRAM_GRANT})"""

ELIGIBLE_INPUT = f"""(i.provenance='independent_fixture'
    OR (i.provenance='authorized_feed' AND EXISTS (
        SELECT 1 FROM feed_inputs f JOIN feed_occurrences o ON o.id=f.occurrence_id
        JOIN feed_sources s ON s.id=o.source_id
        WHERE f.input_id=i.id AND {ACTIVE_FEED_GRANT} AND s.ai=1 AND s.grant_id=f.grant_id))
    OR (i.provenance='authorized_telegram' AND {ELIGIBLE_TELEGRAM_INPUT})
    OR (i.provenance='authorized_x' AND {ELIGIBLE_X_INPUT}))"""

ELIGIBLE_INVESTIGATION = f"""(j.provenance='independent_fixture'
    OR (j.provenance IN ('authorized_feed','authorized_telegram','authorized_x') AND EXISTS (
        SELECT 1 FROM editorial_jobs e JOIN editorial_inputs i ON i.id=e.input_id
        WHERE e.id=j.editorial_id AND {ELIGIBLE_INPUT})))"""
