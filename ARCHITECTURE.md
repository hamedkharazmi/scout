# Scout architecture

## Telegram proof of concept

Telethon is the approved collector. `scout.telegram` manages interactive authorization, joined-channel discovery, Telegram history, and new-post events. `scout.collection` schedules reconciliation and reconnects. `scout.store` owns SQLite and post identity. The CLI is in `scout.cli`. The collector is independent of editorial, AI, and delivery code. [Telegram evaluation](docs/telegram-collection.md)

One process manages a state directory and Telethon session at a time. The account session and message database are separate files. Source selection uses Telegram's positive numeric channel IDs and stores the latest visible message ID as the initial recovery baseline. A dedicated backfill record stores its date range, remaining limit, and descending ID offset. It survives failure and can be resumed with the same command.

Recovery scans visible history in ascending ID order between the committed checkpoint and a snapshot of the channel head. Each bounded SQLite transaction writes both a batch of posts and the covered checkpoint. Live events use the same composite primary key and leave the history checkpoint alone. Telegram flood waits are persisted in SQLite. A connected monitor pauses history reads during a flood wait and continues accepting live updates. Network failures trigger a reconnect with bounded exponential delay and immediate reconciliation. Authentication failures exit with a reauthorization status.

The proof of concept handles new posts and still-visible history. It excludes protected or ephemeral content, stores media metadata without downloading attachments, and leaves post edits, deletions, and production retention for later work.

## Runtime design

Use one supervised Python process on the VPS, an `asyncio` event loop for network I/O, and Python's `sqlite3` on a local disk. Start with one serialized write path and keep transactions short. Collectors map platform responses to normalized posts and expose bounded history plus new-post delivery. An adapter can use events, polling, or both. The core receives a source ID, external post ID, UTC timestamp, text or caption, and a permalink when available. Cursor values remain owned by the corresponding collector.

| SQLite data | Purpose |
| --- | --- |
| Sources | Platform, stable external source ID, enabled state, and future collection settings |
| Posts | Normalized items with a unique key on source and external post ID |
| Source progress | Durable history cursor per source, separate from the newest live item |
| Jobs | Work type, item or source reference, status, ready time, attempts, and lease expiry |

The current backfill table stores durable progress for one manual backfill per channel. A general job queue is planned for later phases. As downstream stages are added, the core will insert a job for each new post in the same transaction that inserts the post. A worker will claim due jobs atomically, reclaim expired leases after restart, and retry transient failures with delay. Job handlers must tolerate replay.

Later work can add editorial evaluation and verification as job handlers triggered by stored posts. AI providers will sit behind an interface owned by the verification stage. The bot will use application services for source management, scheduling, rules, feedback, and delivery. Each source's permissions determine which downstream processing is available.

## Data and credentials

Use configured source IDs as an allowlist and collect only the fields needed for the task. Keep session files and OAuth credentials separate from the content database, with restricted filesystem permissions or Windows ACLs. The VPS service should run under a dedicated OS user. Exclude credentials, raw messages, and private URLs from routine logging. Treat text and links as data and validate provider responses before storage. Fetching links, downloading media, and sending source data to external services are outside the proof of concept.
