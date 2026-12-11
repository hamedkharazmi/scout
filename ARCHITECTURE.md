# Scout architecture

## Telegram proof of concept

Telethon is the approved collector. `scout.telegram` manages interactive authorization, joined-channel discovery, Telegram history, and new-post events. `scout.collection` schedules reconciliation and reconnects. `scout.store` owns SQLite and post identity. The CLI is in `scout.cli`. The collector is independent of editorial, AI, and delivery code. [Telegram evaluation](docs/telegram-collection.md)

One collector process manages the Telethon session at a time. The account session and message database are separate files. CLI source selection uses Telegram's positive numeric channel IDs and stores the latest visible message ID as the initial recovery baseline. Bot selection uses the most recent joined-channel snapshot and requires a connected collector and a fresh catalog. A dedicated backfill record stores its date range, remaining limit, and descending ID offset.

Recovery scans visible history in ascending ID order between the committed checkpoint and a snapshot of the channel head. Each bounded SQLite transaction writes both a batch of posts and the covered checkpoint. Live events use the same composite primary key and leave the history checkpoint alone. Telegram flood waits are persisted in SQLite. A connected monitor pauses history reads during a flood wait and continues accepting live updates. Network failures trigger a reconnect with bounded exponential delay and immediate reconciliation. Authentication failures exit with a reauthorization status.

The proof of concept handles new posts and still-visible history. It excludes protected or ephemeral content, stores media metadata without downloading attachments, and leaves post edits, deletions, and production retention for later work.

## Bot control and shared storage

The optional aiogram process uses a Bot API token and an explicit user ID allowlist. It accepts commands and inline callbacks only from users in their own private chats. The bot writes control state and reads results through `scout.control`. The separately supervised Telethon collector remains responsible for channel membership, live events, and history. Each process has its own `asyncio` loop and SQLite connection. Both use the same local SQLite database in WAL mode, with short writer transactions for operations that check shared state and then mutate it. The processes use separate lock files for their respective roles.

| SQLite data | Purpose |
| --- | --- |
| Sources and joined catalog | Stable channel IDs, enabled and archived states, per-source alerts, and cached membership |
| Posts | Normalized items with a unique key on source and external post ID |
| Source progress | Durable history cursor per source, separate from the newest live item |
| Backfill jobs | One active job per channel and a request ID table for replay protection |
| Bot settings and collector health | Pause and alert settings, heartbeat, channel catalog refresh time, and recent safe errors |
| Notification outbox | One delivery per operator and post, with durable delivery state |

The single collector claims backfill jobs and resumes any prior running job at its committed cursor. Posts, progress, and completion commit together. Backfills yield between bounded batches and use the same connection as live events. A pause, disabled source, or canceled job is checked before durable writes. The monitor reconciles eligible history on resume and leaves live checkpoint updates to the history scan.

A newly inserted live post and any opted-in notification rows commit together. The bot checks the current allowlist and preferences, reserves a delivery before sending, and retries only an explicit Telegram rate limit. The Bot API offers no send idempotency key. A crash after reserving a delivery or an ambiguous network result leaves it unconfirmed and prevents automatic resending. This favors avoiding duplicates over guaranteed delivery. Unconfirmed counts are shown in Health. [Telegram Bot API](https://core.telegram.org/bots/api#sendmessage)

## Editorial worker

A separately locked `scout ai worker` process handles editorial jobs. The worker and bot are SQLite clients. The worker depends on the provider protocol in `scout.providers`. The mock returns deterministic heuristic results. The Codex adapter runs the verified CLI release with saved ChatGPT authentication and a restrictive tool profile. Model recommendations are stored as data for operator review.

Only local independently authored inputs can be admitted. A local candidate draft contains a description and explicitly permitted source URLs. The private bot submits a draft by numeric ID using the existing editorial queue. It records the submitting user and keeps review feedback in separate tables. The editorial process has no data path from collected posts or Telegram message text. The bot also changes operational settings, displays evaluations, and edits rules through predefined criteria. [Eligibility and provider verification](docs/editorial-provider.md), [Manual intake](docs/phase42-pilot.md)

The queue records an immutable rule version and enforces one job and one stored result per fixture and version. An exact text digest deduplicates admissions. Before dispatch the worker checks configured literal exclusions and assembles a same-version batch, bounded by item count, UTF-8 size and fill time. It records one call reservation plus one attempt per item. SQLite writer transactions protect claims, budgets, results, call metrics and retry state. Incomplete batches preserve valid results and retry only unresolved items. A restart closes abandoned attempts and requeues work within its retry budget. A crash after remote execution but before commit can consume provider usage again. The subprocess guard keeps the worker lock while it closes local children.

The Codex subprocess runs under bubblewrap with a filesystem separate from Scout, an empty inherited environment, read-only mounts of the pinned CLI, its packaged Code Mode host and the exact Codex sign-in cache, and temporary input and output paths. Editorial and evidence analysis disable web search and reject tool events. All profiles disable shell, MCP and unrelated tools and keep command networking off. Codex itself uses host network access for authentication, inference and explicitly enabled hosted discovery. The bot and collector credentials and production database stay outside this mount namespace.

Disabling AI processing stops new claims. An already submitted request may finish.

## Editorial memory and profiles

The operator imports independently owned X posts from normalized local JSON. SQLite stores original posts and provenance separately from grouped thread examples and timestamped engagement. Feedback from candidate and investigation review shares one append-only history keyed to the underlying candidate. Written notes stay local. Typed dispositions can retrieve contrasting examples without entering the evidence store. Existing review tables migrate once to the unified history.

Before each existing editorial call, Scout builds a small per-candidate memory packet using normalized Persian and English terms, FTS5, and URL and entity keys. Exact content, specific resources, distinctive terms and corroborating task or constraint matches must clear a relevance threshold before an excerpt is included. Broad categories and FTS rank order eligible examples. A verified identity match can provide a prior-coverage signal by itself. The model evaluates any claimed change on its merits. Budgeted excerpts and coverage signals travel as untrusted data inside the existing prompt. The worker keeps its original call, concurrency, and token gates.

Editorial rule rows are immutable profile versions. A separate active pointer is used only for future admissions. Deterministic proposals summarize a feedback window and capture their base profile. Explicit approval activates a new version. Rollback changes the active pointer while preserving the history and assignments of existing jobs. Engagement is excluded from learning. [Editorial memory](docs/editorial-memory.md)

## Investigation worker

`scout research worker` holds its own process lock and shares Scout's SQLite database. It admits independently authored candidates directly or by completed editorial ID. An optional auto-admission pass applies score thresholds to `investigate` results and to `review` results with explicit claims to check. It records which results it considered and tolerates editorial jobs finishing out of order. A candidate opens the corresponding evidence review even when Scout reused an investigation. Evidence status and hands-on decisions remain separate from editorial scores. Investigation has separate enable, depth, retry, usage and provider-hold controls.

The queue deduplicates normalized claims and source plans, persists claims and observations with timestamps, and records completed research independently of subsequent operator decisions. Rate limits, request budgets, and transient failures retain pending work. Per-job observations survive budget windows and restarts, including permanent lookup misses. A separate expiring cache shares successful document retrieval across jobs. The bot stores review decisions and optional feedback without changing editorial rules.

The default provider uses curated discovery, allowlisted public documents and documented GitHub metadata. Its subprocess receives only a URL or bounded GitHub search terms and a hostname policy. Production retrieval refuses redirects, pins a verified public destination using TLS, enforces a response bound, and has a killable deadline. Each reserved request authorizes a single GET. Reviewed source and claim rules are configured separately from candidate and page data. [Evidence and benchmarking](docs/investigation.md)

The opt-in intelligent worker retrieves eligible candidate URLs first. When it needs general discovery and budget allows, it sends a bounded public topic to the native Codex search profile. Scout records completed search events and keeps their URLs as leads. An exact reviewed destination or scoped GitHub repository metadata can be retrieved separately using the existing public HTTPS adapter and address protections. Other leads await operator approval. One structured tool-free call plans and analyzes retrieved evidence. GitHub remains an explicit scoped discovery option and Tavily remains disabled by default. [Native search profiles and evidence controls](docs/native-codex-search.md)

An investigation stores progress and provider reservations separately from editorial jobs, including discovered URLs, analyzed evidence identifiers with packet digests, accepted findings, and meter readings. The phase deadline survives restart. The worker validates evidence and passage IDs against the exact input set, applies source classification and freshness, and leaves unresolved claims in the report. Bounded extra rounds can follow approved evidence and search results. The body is retained in the existing expiring document cache and while the job is pending. Review links and fingerprints survive cache expiry. [Research budgets, security and measurements](docs/intelligent-research.md)

## Data and credentials

Use configured source IDs as an allowlist and collect only the fields needed for the task. Keep session files and bot credentials separate from the content database, with restricted filesystem permissions or Windows ACLs. The VPS service should run under a dedicated OS user. Exclude credentials, raw messages, and private URLs from routine logging. The bot uses plain text, suppresses link previews, and restricts post display to authorized private chats. Text alerts require opt-in. Fetching external links and downloading media are outside this milestone.
