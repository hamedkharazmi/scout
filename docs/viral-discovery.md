# Popular-post discovery

Scout's discovery screen is independent of the followed-source collectors. Each
platform retains its own discovery method, engagement observations and access
status. Popularity is a lead signal. The existing editorial and claim-evidence
requirements still apply to recommendations.

## X

The existing scheduled Free `twitter-search` request rotates through practical
AI workflows, open/local tools and useful free access. One page of 20 recent
results, at most once per UTC day, uses the same reservation ledger as existing
timeline polling. The timeline, external, retry and history reserves retain
priority. Scout locally filters practical topics and prefers high engagement
within the returned sample (50 likes, 10 reposts or 20 replies). These initial
thresholds are editorial discovery heuristics, not a platform-wide trend chart.

The private Trending view shows the original link, observed like/repost/reply
counts when supplied, project URL and Investigate action. Missing metrics are
unknown. A result without an official project link can use the existing
quota-controlled lead review. Search pointers and these numerical observations
expire with the existing one-day lead window and are excluded from SQLite
snapshots. Raw search text is not persisted or sent to an AI provider.

## YouTube

The optional scheduled adapter uses [YouTube Data API search.list](https://developers.google.com/youtube/data/reference/rest/v3/search/list)
with `order=viewCount`, `type=video`, a rotating practical AI search and a
48-hour publication window. It requests at most 10 results and makes one
`videos.list` batch call for their individual native statistics. It preserves the
search order, stores titles/channel names, video IDs, timestamps and reported
view/like/comment counts for up to 24 hours, and shows the original video link.
No calculated YouTube popularity or velocity metric, video downloads, transcripts,
or AI inputs are constructed. The storage and display scope follows the
[YouTube developer policies](https://developers.google.com/youtube/terms/developer-policies).
The scheduled snapshot excludes these temporary item records.

Activation requires a Google Cloud project with YouTube Data API v3 enabled, a
restricted API key, and operator confirmation that the project supports the
intended public metadata retrieval using its included quota. One search and
one statistics request per UTC day are allowed; no automatic retry after
reservation. The key stays in a protected systemd credential named
`youtube.discovery` for scout-drix10-daily.service. Configure the daily runner
with this object after supplying the credential and confirming the scope:

```json
{
  "youtube_discovery": {
    "enabled": true,
    "free_confirmed": true,
    "basis": "Reviewed public metadata discovery and included project quota"
  }
}
```

Do not enable a billing plan or send the key in chat. The next scheduled tick
will attempt the native search; the Trending > YouTube screen shows the returned
metadata or connection instructions. Verify the run record, result count,
native ordering, replay and expiry. Setting enabled=false clears retained
YouTube results on the next tick. The adapter is locally fixture-tested until
a connected project is available for a bounded integration check.

## Reddit

Reddit's [Responsible Builder Policy](https://support.reddithelp.com/hc/en-us/articles/42728983564564-Responsible-Builder-Policy)
requires explicit approval for programmatic access. An external gateway's
marketing or availability of a Reddit search tool does not establish that
permission for Scout. The existing X Free credential has not been verified
for this use. Obtain approved access covering Scout's private editorial
discovery, approved subreddits, free usage, and retention/deletion obligations.
Either the approved official API or a gateway with documented authorization
can then use native recent top/hot listings, showing individual Reddit-provided
scores and comment counts. The private Trending screen presently provides
native subreddit top-list links for operator browsing. No Reddit API request
or automatic collection is enabled.

## Editorial handoff

X search leads already use the existing project link and documentation checks.
YouTube and Reddit popularity metadata are discovery records for private review.
A project must supply independently authorized first-party documentation
before the normal editorial evidence workflow can recommend it. Scope and
rank controls for each platform remain separate. Shared included Codex and
Free X quotas and manual public publishing remain in effect.

## Monid / Free Social API preflight (2026-12-21)

Both HTTP and HTTPS requests to `freeapi.so` reached Monid's
[Free Social API page](https://monid.ai/lp/free-social-api). The
[public registry](https://api.monid.ai/public/v1/endpoints?provider=sft&limit=50)
returned these exact, currently zero-priced per-call endpoints under the
`sft` provider:

| Route | Intended discovery |
| --- | --- |
| `/free/youtube/search` | Keyword search, up to ten videos with per-video view and like statistics. |
| `/free/reddit/search` | Keyword search, up to ten posts. |
| `/free/reddit/subreddit-posts` | Native hot/new/top community listings, up to 25 posts. |
| `/free/tiktok/search` | Keyword and publication-window search with native sort, up to 20 videos. |

The registry describes a workspace-wide allowance of 50 calls/hour and 200/day
shared across its free social tools, and 300/day across all SFT tools; the
landing page gives a midnight UTC reset. This is the vendor's published
allowance, not measured account balance. Monid's
[run API](https://monid.ai/docs/api-reference/runs/start-an-endpoint-run.md)
explicitly supports `maxCost: 0`; a future adapter should also pin provider
`sft` and the exact reviewed free paths, check the current zero per-call price
and free tag before execution, apply a small shared local daily reservation
(three searches for a first bounded batch), and stop on quota, access errors
or nonzero price. No paid fallback or new payment method. Use the documented
idempotency key per platform/day to avoid duplicate executions.

### Activation conditions

No Monid connection is configured in the EC2 daily runner, and the public
registry does not provide an authenticated input/output contract for these
tools. A protected Monid workspace key from
[API keys](https://app.monid.ai/access/api-keys) is needed for authenticated
schema inspection and any approved live request.

Monid's [service terms](https://monid.ai/legal/terms) §§4.2 and 7.1–7.2
make results use and retention conditional on underlying rights and provider
terms. Its [Reddit comparison](https://monid.ai/compare/monid-vs-reddit-api)
expressly distinguishes its third-party access from the licensed official API
and states that its calls do not grant rights to Reddit content. Reddit's
[Responsible Builder Policy](https://support.reddithelp.com/hc/en-us/articles/42728983564564-Responsible-Builder-Policy)
requires approval for programmatic access; the
[YouTube developer policies](https://developers.google.com/youtube/terms/developer-policies)
restrict acquiring scraped YouTube data; [TikTok's terms](https://t.tiktok.com/legal/page/us/terms-of-service/en)
restrict automated extraction without approval. No evidence of an applicable
licensed upstream route for these specific free endpoints was found in the
public catalog. The absence of that evidence does not establish that Monid has
no such agreements.

The precise provider question to resolve is whether the listed SFT routes
obtain public metadata under permissions that cover recurring server-side
discovery, temporary 24-hour retention of post/video IDs, titles or captions,
canonical links, publication timestamps and native engagement metrics, and
display to Miss AI's authorized private reviewers. Ask for the applicable
data-source terms and deletion/withdrawal procedure. The initial use is
private lead discovery; Scout will independently verify facts from official
project documentation and keep platform post text and transcripts outside
Codex unless separately permitted.

This preflight accessed only public documentation and the catalog. No Monid
social-data request, account creation, payment, configuration change or
deployment took place.

## Monid activation (2026-12-21)

The operator confirmed the reviewed upstream permission scope and installed
`/etc/scout/credentials/monid.discovery` securely. Authenticated inspection
returned the exact schemas and zero per-call prices. The protected systemd
credential is loaded as `monid.discovery`; the daily runner configuration
records the operator confirmation, Free scope, private reviewers and 24-hour
Scout metadata retention. The connector uses one search per platform per UTC
day (three total), with no fallback to paid routes. It applies an exact
`sft` route allowlist, authenticated free-price/schema check, hard
`maxCost:0`, per-day reservation and idempotency key. Reddit uses weekly
`top`; TikTok uses weekly `most-liked`; YouTube's endpoint supplies
relevance-ordered matches, which Scout displays with recent matches first and
reported views. Older items are visibly marked.

The first three approved live searches used the topic `AI free tools` and
returned ten results each. Each provider receipt confirmed USD 0. The deployed
parser imported the existing results by run ID (no additional search), stored
30 distinct items and verified replay skips all three. Recent within seven days:
YouTube 1, Reddit 10, TikTok 10. One literal GitHub project URL from TikTok
entered the existing documentation backlog; no Monid-derived raw post body
was sent to Codex. Popularity alone cannot qualify a recommendation. Monid
retains run outputs on its own service; Scout saves only bounded metadata and
project pointers and excludes those items from its backups.

The bilingual bot's Viral discovery pages expose the original links,
publication times, native statistics and Investigate controls. A reviewer
may attach an official GitHub repository if a result has no direct link.
Automatic project documentation and the existing evidence gate follow
normally under the existing shared limits. Public publishing remains manual.

Release qualification: 304 automated tests passed, 216 views on a disposable
copy of the live database passed, installed receipt import and replay passed,
and the next service run reported all three searches already attempted.
Rollback restores the reviewed baseline code, daily configuration and systemd
drop-in after stopping bot, scheduled review and backup timer. It purges the
temporary Monid items before restoring the baseline snapshot implementation.
Operational receipts remain in SQLite to prevent repeating searches. The
rollback artifact is `/opt/scout/rollback/monid-dydxivms/restore.py`.

## Expanded daily limits (2026-12-21)

The operator requested more discovery capacity. Monid now defaults to four
configured daily search rounds across the three platforms, for a maximum of
12 Free search calls per UTC day. The first round uses the original daily
idempotency key and ten results per platform. Later slots use a stable
slot-specific key, a different practical AI topic, and up to ten YouTube,
25 Reddit and 20 TikTok results, as allowed by the authenticated schemas.
Each slot is bounded and only attempted once. The first round preserves the
legacy receipt table; additional round receipts have a separate durable table
so application rollback cannot repeat a first-round search. The same exact
free-price check, zero maximum cost and provider holds apply to every round.

The bot's Daily limits screen allows one to eight searches per platform per
day (three to 24 total), within the published Free quota. The Trending views
show distinct retained items and paginated results. Live activity aggregates
both receipt ledgers, distinguishing saved observations from distinct items.
The configured documentation limit increased from 48 to 96 daily checks.
The existing three-document-per-tick deadline, source scopes and rate-limit
behavior are preserved. The widened setting accepts up to 144 checks per day
via the bot. Rollback restores the previous documentation setting and Monid
round limit while retaining all receipts; an unresolved additional-round
provider/cost hold pauses Monid during rollback.

The current configured Codex call limit was already 200/day, research
attempts 50/day and writing batches eight/day. Actual provider admission was
blocked by HTTP 401; the protected ChatGPT access token expired on December 21
at 14:16 UTC. The pinned CLI's account refresh is now attempted only through a
trusted account RPC in the dedicated credential directory, with durable hashed
same-account identity verification. Normal inference retains a read-only auth
mount and the existing included-allowance gate. The initial live refresh did
not advance the token expiry, so the operator needs a new official device
sign-in. Model calls remain paused until the included-allowance probe succeeds.

All 309 tests passed, 54 owner/admin views were verified against a disposable
production database, and the previous documentation limit was rehearsed on
the widened schema. Deployed rollback:
`/opt/scout/rollback/limits-n0z6x1b9/restore.py`. Resolve a pending account
refresh identity marker before restoring old authentication code.

The first expanded run returned 55 additional Monid results (10 YouTube,
25 Reddit and 20 TikTok) at USD 0. Six total Free searches had returned 85
observations that day; 84 distinct items were retained, with one overlapping result deduplicated. Documentation checks resumed (51/96 used);
one eligible project entered editorial intake. The Codex allowance probe
remained unavailable after the refresh attempt. The operator received the
official device-sign-in command; no inference was dispatched during the
expanded run.
