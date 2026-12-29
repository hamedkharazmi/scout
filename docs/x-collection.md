# Phase 8 X provider evaluation

Scout's private bot stores X account preferences separately from collected Telegram posts and the owner-supplied X editorial archive. An X preference includes a normalized handle, stable local source ID, desired monitoring state and polling interval. The bot accepts `/source_add x @HANDLE [SECONDS]`, displays account settings under **Sources → X accounts**, and supports `/x_interval SOURCE_ID SECONDS`. The interval defaults to six hours. The source detail shows authorization and collector status, queued backfill pages, and reported coverage gaps.

## Superpowers Social

| Question | Verified result |
| --- | --- |
| Read access and authentication | The vendor documents Streamable HTTP at `https://superpowers.social/mcp`, Google or GitHub login for MCP OAuth, and one revocable account API key as a bearer or `x-api-key` credential. The operator saved a credential on EC2 owned by root with mode 0600. The protected systemd test authenticated and listed tools as the unprivileged `scout` account using MCP 2025-11-25, with no browser or Codex credentials. [Vendor setup](https://github.com/pkobielak/social-superpowers-mcp#setup) |
| Free quota | The operator confirmed 20 credits per day and one remaining after the initial probes. The allowance is per account, shared across connected apps and its key, and resets at midnight UTC. The connected tool schema documents one credit for up to 20 requested posts, and one more for each further 20. The live MCP catalog exposed no quota reporting tool and the successful timeline response exposed no numeric quota headers. [Allowance terms](https://superpowers.social/terms) · [Usage dashboard](https://superpowers.social/account) |
| Timeline, pagination and fields | An unattended two-page `twitter-user-tweets` validation on `@ai_ba_reza` returned five distinct IDs per page, with no overlap. The second request used the first page's cursor and returned a different next cursor. All ten items included timestamps, author, URL and text. No post data or cursor was stored or routed to AI. The oldest accessible date, cursor lifetime, deletion behavior and stable account ID remain open. [Tool contract](https://github.com/pkobielak/social-superpowers-mcp#xtwitter-5) |
| Polling and VPS behavior | No streaming or webhook interface was found. Periodic pulls would use the timeline tool. An earlier unauthenticated initialize from each host returned HTTP 403 while the vendor's README documents HTTP 401. Bearer authentication and a single bounded page worked from EC2. No latency, completeness or availability guarantee is offered. [Terms and availability](https://superpowers.social/terms) |
| Collection and retention | The gateway prohibits bulk datasets of or profiling of identifiable individuals and preserves platform and authors' terms. Its public materials do not establish which authorized upstream X interface and right to pass onward content cover Scout's periodic pulls and local retention. X restricts automated access outside its published interfaces unless expressly allowed and requires updating or removing offline X content when it changes. A 403 or missing result cannot reliably establish that a post was removed. [Gateway terms](https://superpowers.social/terms) · [X terms](https://x.com/en/tos) · [X content compliance](https://docs.x.com/developer-terms/policy#content-compliance) |
| Direct X alternative | X's documented public API charges per resource for reads, and its advertised introductory credit incentive requires an eligible payment card and a first purchase. It is outside this free test. [X pricing](https://docs.x.com/x-api/getting-started/pricing) |

For recurring private collection through the documented public timeline tool, record the operator's approval for the exact public handle, credential allocation, purpose, stored fields, and retention before running `scout x authorize`. Review the applicable published terms for the planned use. Seek separate provider confirmation when the terms require it or the proposed use falls outside the documented tool scope. Honor verified edits, deletions and opt-outs, and keep collected X posts out of AI processing.

The remaining credit was preserved. A transient EC2 timer ran one pagination validation on 2026-12-12 after 00:02 UTC, shortly after reset. It requested two five-item pages with no retries and wrote only status and counts to the root-only `/var/log/scout-phase8-x-pagination.log`. The live response again exposed no quota headers. The dashboard remains the source for the actual account balance.

## Individual timeline collector

`scout x worker` is a separate process. It sends only individual `twitter-user-tweets` requests to the fixed Superpowers endpoint. Each source must have collection and retention permission, monitoring enabled, and an approved account allocation. The worker selects a readable registered slot from that account, preferring `primary`. Quota exhaustion and authentication errors never switch the source to another account. Where the gateway includes a stable author ID, Scout pins it alongside the configured handle.

Each attempt requests at most 20 posts and reserves one credit before dispatch. The account ledger groups polling, history, and retry spending in the account's configured window. Provider holds survive restarts. A response with an exhausted account stops dispatch for the current window. An HTTP rate limit honors the provider's retry delay and holds through the quota window when it gives no delay. Other transient failures use bounded exponential backoff. A gateway tool error without a reliable classification holds the account until reset.

The worker persists independent live and history cursors. It commits posts and progress together and deduplicates by source and post ID. A first poll establishes the current head. Later polls page back to the previous checkpoint and record a potential gap if the available timeline ends or the bounded scan reaches 50 pages before finding it. A backfill starts at the current timeline and continues until the page limit, retention cutoff, or end of available history. The provider does not guarantee full archive coverage or cursor lifetime.

A live re-observation updates a same-ID edit. The timeline does not document deletion events or edit-history IDs, so disappearance cannot establish deletion and an edit with a new ID cannot be linked automatically. Use `scout x mark-deleted SOURCE_ID POST_ID` for a verified removal. It purges the content and keeps the post ID as a tombstone to prevent replay. The worker expires posts on the approved retention schedule. Removing a source or running `scout x revoke SOURCE_ID` withdraws collection authorization and purges its posts from the active store. Account for any existing backups under the approved retention and erasure process before activation. X posts are isolated from editorial and investigation inputs.

## Operator authentication

Open the account dashboard and sign in with the Google or GitHub account previously used for the free service. Confirm the displayed Free tier, configured daily limit and remaining credits. On EC2, run the following in a terminal and enter the key only at the hidden prompt. The command creates a root-only file and skips an existing credential. The account page displays newly generated keys once. A key replacement may disturb an existing key user and does not reset the allowance. Scout's AI worker configuration never gains the MCP connection. [Account and credential terms](https://superpowers.social/terms)

```bash
sudo bash -c '
  cd /etc/scout/credentials || exit 1
  umask 077
  set -o noclobber
  IFS= read -rsp "Superpowers API key " key || exit 1
  printf "\n"
  test -n "$key" && printf "%s\n" "$key" > superpowers-social-key
'
```

Use the documented public timeline tool with the approved Free allocation and Scout's local credit ledger. The signed-in account page remains authoritative for remaining Free credits across all clients.

## Free and delegated paid allocations

The operator reports that Superpowers allows the proposed two-account arrangement with the paid account holder's consent. The operator confirmed that consent. The reported permission is specific to one Free account and one already paid account. The published terms still govern other account and key sharing. Polling and retention authorization, paid billing dates, included credits and overage behavior need separate confirmation before live collection. [Superpowers terms](https://superpowers.social/terms)

Scout stores one account label per plan and can register several named key slots under either label. Each source is assigned to an account, and all slots for that account share its allowance and usage history. SQLite stores the account reference and slot names. Record approval only after confirming that the provider and account owner permit the planned use. The published terms specify one key per account, so confirm any exception with the provider before staging multiple active keys. [Superpowers terms](https://superpowers.social/terms)

```sh
scout x-quota configure personal-free owner free 20 --external-buffer 2 --backfill-reserve 1 --retry-reserve 1
scout x-quota configure delegated-paid delegated-owner paid "${CONFIRMED_CREDITS:?}" \
  --starts-at "${CONFIRMED_START_ISO:?}" --ends-at "${CONFIRMED_END_ISO:?}"
scout x-quota allocate 1 personal-free
scout x-quota status
```

These example commands record settings with approval off on a new database. Use an actual source ID and a confirmed paid billing window with an explicit UTC offset. For a paid account with a confirmed allowance that resets daily at midnight UTC, use `--daily-utc` instead of the two window timestamps. Add `--approved` to a configuration command only to attest to the recorded permission. Use `scout x-quota revoke LABEL` if permission is withdrawn. The private bot displays the assigned label and accepts `/x_allocate SOURCE_ID LABEL` or `/x_allocate SOURCE_ID off`. Removing an X source clears the assignment and preserves its usage history.

The same SQLite transaction checks the source assignment and charges a proposed request against its account. Daily allowances reset at midnight UTC. A fixed paid billing window must be advanced after the old one ends. Scout keeps the configured reset type stable to preserve accounting. Unused backfill and retry reserves are protected from regular polls. The external buffer leaves capacity for other clients. Status counts local reservations and estimates what Scout could reserve. The provider dashboard remains authoritative for usage outside Scout.

### Register and stage key slots

After configuring the account, register each slot using a short lowercase name. You can reuse a slot name under a different account.

```sh
scout x-quota add-key personal-free primary
scout x-quota add-key personal-free secondary
scout x-quota add-key delegated-paid primary
scout x-quota add-key delegated-paid secondary
scout x-quota status
```

On the VPS, stage the secret for each slot in its own root-only file. Repeat with the appropriate account label and slot name. The hidden prompt keeps the value out of shell history, and the command preserves an existing file.

```bash
sudo bash -c '
  directory="/etc/scout/credentials/superpowers-social/$1"
  install -d -m 0700 "$directory" || exit 1
  umask 077
  set -o noclobber
  IFS= read -rsp "Superpowers API key: " key || exit 1
  printf "\n"
  test -n "$key" && printf "%s\n" "$key" > "$directory/$2"
' bash personal-free secondary
```

For an existing key, stage it in the corresponding slot path if needed. Any existing validation unit continues to use the credential path it was configured with. `scout x-quota remove-key personal-free secondary` removes the slot registration. Manage the file on the VPS and revoke the key in the provider dashboard separately if it should no longer be usable.

### Free pilot and recurring collection

After verifying provider permission for the intended test, use the existing Free key and the configured `@ai_ba_reza` source. Confirm the source ID, retention allowance and available credits on the host. Record the Free account approval and source-specific permission before running the test. Keep the delegated paid account approval off.

For systemd, map the existing root-protected Free credential into the worker with a drop-in. Register `primary` under `personal-free` first.

```ini
[Service]
LoadCredential=x.personal-free.primary:/etc/scout/credentials/superpowers-social-key
```

The service is gated by `/etc/scout/allow-x`. Keep it off for the one-request smoke test. Run `scout x test-free SOURCE_ID` under the Scout service identity with the same protected credential mapping, or use `--credentials-dir` with a protected local directory containing `ACCOUNT/SLOT`. The test charges the Free ledger, requests up to five posts and reports only the count and whether another page is available. It stores neither post content nor a cursor.

The EC2 smoke test returned five posts for `@ai_ba_reza` and reported another page available. It recorded one credit reservation in its isolated Free ledger and stored zero posts. The gateway supplied the author handle as a string, so the test could match the configured handle and did not establish a stable numeric author ID. Recurring polling, the delegated paid credential, and AI processing remained off.

The final bounded validation replayed the first five IDs without adding rows. After a worker restart, Scout reused the stored history cursor, kept the live checkpoint, and added five distinct IDs. The gateway appended a statistics line to the paginated JSON. After the adapter fix, an exact two-page replay accepted that response and still left ten unique rows. The isolated ledger recorded eight Free reservations for the validation, diagnoses, and retest. The run redacted all post text before writing its temporary database and removed the temporary IDs and cursors after verification.

After recurring use is authorized, record the approved retention window with `scout x authorize SOURCE_ID --retention-days DAYS`, allocate the Free account and enable monitoring in the private bot. Set the interval with `/x_interval SOURCE_ID SECONDS`. Use `scout x backfill SOURCE_ID --pages N` to queue 1 to 50 historical pages and `scout x status SOURCE_ID` to inspect progress. After an expired or invalid cursor, stop the worker and use `scout x reset-cursors SOURCE_ID` to restart pagination from the head while retaining the last completed checkpoint and the remaining backfill page allowance.

The EC2 unit is installed with the Free credential mapping. Once approval is recorded, the Free balance is confirmed, and the source is configured in the bot, open the service gate and start recurring collection:

```sh
sudo install -m 0600 /dev/null /etc/scout/allow-x
sudo systemctl enable --now scout-x.service
```

## Deployment

Release `phase-8-source-controls-b7b556e28b94` deployed the private source menu to EC2. All rows from the 69 existing SQLite tables matched the pre-upgrade backup. Integrity, foreign keys, profile v2, the 30-admission cap and the 15-call shared Codex cap passed checks. The exact wheel changed the bot, Telegram source controls and additive SQLite schema, and added the X registry. The collector, RSS workers and AI worker modules matched the Phase 7.2 wheel. The `@ai_ba_reza` entry was staged with monitoring off. Only short-lived validation units used the key. The Phase 7.2 application is available in `/opt/scout/rollback/pre-phase8-source-controls`.

## @cocktailpeanut collection approval

On December 17, 2026, the operator approved recurring private collection for source 5, @cocktailpeanut, on EC2. The authorization record is `/etc/scout/source-approvals/x-5.txt`. The source uses `personal-free`, a 24-hour polling interval and one day of retention from posting. Scout stores source and post IDs, timestamps, post text and collector state for private discovery and deduplication. Verified removals use `scout x mark-deleted 5 POST_ID`. Withdrawal uses `scout x revoke 5`. No X editorial intake, notifications or publishing were enabled.

The installed collector requested one page of up to 20 posts and returned 19. Six were within the retention window and were stored. Replaying that page against an in-memory copy added zero rows and consumed no credit. The initial poll used one Free credit. Scheduled Scout backups now exclude X timeline post rows and compact the copy before publishing the snapshot. Collector checkpoints and quota records are preserved.

## Remaining roster sources

The operator approved private collection for @gaoyy9, @jackluos3lpo, @Su6689, @zhuxufng154415, @Eris_Create_Lab and @KanaWorks_AI on December 17, 2026. The EC2 approval record is `/etc/scout/source-approvals/x-roster-remaining-20261217.txt`. All six use the existing Free allocation, 24-hour interval and one-day retention. Scout persisted staggered initial eligibility times from December 18 at 00:00:20 UTC through 00:02:00 UTC because the last confirmed provider balance was already used. The running collector will process the eligible sources under the existing account quota and provider holds. An in-memory copy of the deployed database confirmed zero early calls, six synthetic initial polls and no immediate repeat. No live resolution or storage was observed for the six before the reset.

## Shared editorial intake

The scheduler can admit collected public X posts alongside granted Telegram posts and web feeds. X intake uses a separate bounded downstream grant. The input table stores a stable post ID and source pointer. Scout reads at most 1,600 characters from the current raw row for an eligible editorial batch. It deduplicates globally by X post ID and rechecks the grant, the Free allocation, current source state, and the one-day post cutoff before research and delivery. The collection polling path and credit ledger remain independent.

Once a source's permission record covers model processing, retained derivatives and provider copies, use `scout x authorize-ai SOURCE_ID --basis REFERENCE --since ISO --until ISO --expires ISO`. Use `scout x revoke-ai SOURCE_ID` to stop downstream use. Collection authorization alone leaves this path closed. Revocation or raw expiry blocks further processing and delivery. Existing derived editorial and investigation records may still contain source wording and require their own retention decision. An independently verified exact first-party URL must be reviewed for social evidence retrieval before Scout can qualify the report for delivery.

EC2 installed the dormant bridge in the December 17 shared review rollout. The migration preserved historical reports, profile v2 and the existing reviewer subscription. The eight-call limit is shared across editorial and research, and every call remains subject to the included-allowance check. No live X or Telegram AI grants were created.

## Private X discovery

Paste one public X status URL into Scout's private bot. Optionally include its
first-party project URL on the next line. `/x_leads` shows recent picks and
scheduled search leads and whether the documentation is ready for review.
Alternate X and Twitter URL forms share one post ID. A supplied project URL
skips the single-post read. URL-only picks can use one spare Free read per UTC
day. Repeating a pick does not repeat the lookup.

The daily review runner rotates through free AI access, practical workflows,
and local or open-source tools. It requests one page of up to 20 recent results
and queues up to five using local engagement, recency, and usefulness signals.
Timeline requests due before the next UTC reset and existing backfill, retry and
external reserves take priority. The shared ledger records each search or read
before dispatch. A failed dispatch is not retried that day.

Search and read responses stay in memory. Scout stores only bounded pointers
for up to one day and a hashed post ID for deduplication. Scheduled backups omit
the live pointers. X links can surface an existing reviewed project or wait for
an exact first-party scope to be reviewed. They do not authorize sending X text
for analysis. Scout uses only independently authored candidate material and the
reviewed documentation for verification. Public publishing remains manual.
