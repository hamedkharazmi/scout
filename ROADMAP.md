# Scout roadmap

| Phase | Deliverable | Completion criteria |
| --- | --- | --- |
| 0. Project setup and evaluation | Python scaffold, product and architecture documents, Telegram comparison | Complete. The operator approved Telethon. |
| 1. Telegram collection proof of concept | Read-only Telethon collector, bounded history, and restartable SQLite checkpoints | Complete. The live run verified Telegram authorization, history, live updates, deduplication, and restart recovery. |
| 2. Telegram bot control | Private control menus, source management, durable backfill jobs, collector health, and opt-in alerts | Complete. The controlled-channel test verified a private bot reply, a two-post backfill, and delivery of one metadata-only alert. |
| 3. Editorial workflow and delivery | Configurable rules, scheduling, feedback, delivery, and VPS operation | The operator can schedule sources and receive traceable opportunities. Recovery and resource use are measured on the target VPS. |
| 4. AI-assisted investigation | Provider interface, claim verification, and evidence capture for eligible sources | Each enabled source has a documented basis for AI processing, and outputs retain evidence and attribution. |
| 5. More sources and editorial features | X, YouTube, other eligible collectors, source discovery, and drafting | Each addition has a documented access method, terms, budget, and recovery behavior. |

The [live test results](docs/telegram-collection.md#live-test-results) record what was exercised in milestone 1.
