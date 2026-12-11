# Scout roadmap

| Phase | Deliverable | Completion criteria |
| --- | --- | --- |
| 0. Project setup and evaluation | Python scaffold, product and architecture documents, Telegram comparison | Complete. The operator approved Telethon. |
| 1. Telegram collection proof of concept | Read-only Telethon collector, bounded history, and restartable SQLite checkpoints | Complete. The live run verified Telegram authorization, history, live updates, deduplication, and restart recovery. |
| 2. Telegram bot control | Private control menus, source management, durable backfill jobs, collector health, and opt-in alerts | Complete. The controlled-channel test verified a private bot reply, a two-post backfill, and delivery of one metadata-only alert. |
| 3. AI provider and editorial filtering | Codex CLI and mock providers, versioned rules, fixture-only processing, and bot controls | Synthetic Codex execution and offline reliability verified. Target VPS operation remains unverified. |
| 3.1. AI efficiency and reliability | Batching, preprocessing, usage controls and Codex isolation | Benchmarked sizes 1–20, verified selective retry and restart, and exercised real private Bot API responses and edits with synthetic callbacks. |
| 4. AI-assisted investigation | Claim verification and evidence capture for eligible sources | Each enabled source has a documented basis for AI processing, and outputs retain evidence and attribution. |
| 5. More sources and editorial features | X, YouTube, other eligible collectors, source discovery, and drafting | Each addition has a documented access method, terms, budget, and recovery behavior. |

The [collector and bot results](docs/telegram-collection.md#live-test-results) and [editorial test procedure](docs/editorial-provider.md) record the verified scenarios.
