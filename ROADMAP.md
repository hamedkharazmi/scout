# Scout roadmap

| Phase | Deliverable | Completion criteria |
| --- | --- | --- |
| 0. Project setup and evaluation | Python scaffold, product and architecture documents, Telegram comparison | Complete. The operator approved Telethon. |
| 1. Telegram collection proof of concept | Read-only Telethon collector, bounded history, and restartable SQLite checkpoints | Complete. The live run verified Telegram authorization, history, live updates, deduplication, and restart recovery. |
| 2. Continuous Telegram collection | Persistent job queue, per-source history progress, scheduled reconciliation, and Linux service operation | A small set of permitted sources survive process and network interruptions. Recovery, resource use, and credential handling are exercised on the target VPS. |
| 3. Editorial workflow and delivery | Configurable rules and Telegram bot management, feedback, and delivery | The operator can configure sources and schedules and receive traceable opportunities. |
| 4. AI-assisted investigation | Provider interface, claim verification, and evidence capture for eligible sources | Each enabled source has a documented basis for AI processing, and outputs retain evidence and attribution. |
| 5. More sources and editorial features | X, YouTube, other eligible collectors, source discovery, and drafting | Each addition has a documented access method, terms, budget, and recovery behavior. |

The [live test results](docs/telegram-collection.md#live-test-results) record what was exercised in milestone 1.
