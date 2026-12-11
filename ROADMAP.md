# Scout roadmap

| Phase | Deliverable | Completion criteria |
| --- | --- | --- |
| 0. Project setup and evaluation | Python scaffold, product and architecture documents, Telegram comparison | Complete. The operator approved Telethon. |
| 1. Telegram collection proof of concept | Read-only Telethon collector, bounded history, and restartable SQLite checkpoints | Complete. The live run verified Telegram authorization, history, live updates, deduplication, and restart recovery. |
| 2. Telegram bot control | Private control menus, source management, durable backfill jobs, collector health, and opt-in alerts | Complete. The controlled-channel test verified a private bot reply, a two-post backfill, and delivery of one metadata-only alert. |
| 3. AI provider and editorial filtering | Codex CLI and mock providers, versioned rules, fixture-only processing, and bot controls | Synthetic Codex execution and offline reliability verified. Target VPS operation remains unverified. |
| 3.1. AI efficiency and reliability | Batching, preprocessing, usage controls and Codex isolation | Benchmarked sizes 1–20, verified selective retry and restart, and exercised real private Bot API responses and edits with synthetic callbacks. |
| 4. Investigation and verification | Independent queue, public research, claim evidence, budgets, and operator review | Verified against synthetic fixtures and public Python and GitHub sources. Codex web search remains unavailable in the isolated probe. |
| 4.1. Intelligent research | URL-first planning and evidence analysis, scoped discovery, iterative budgets, and reviewed source follow-ups | Validated with independently authored claims, public repositories, controlled injection fixtures, and the private review interface. General-purpose search remains a separate deployment decision. |
| 4.2. Search integration and pilot | Authorized candidate intake, 20-case pilot, and operator review | Initial results are in the [pilot report](docs/phase42-pilot.md). Human reference labels remain open. Tavily stays optional and disabled. |
| 4.3. Native Codex search | Isolated cached and live discovery, separately validated citations, and partial pilot recovery | Native search is primary for general discovery. [Benchmarks and pilot follow-up](docs/native-codex-search.md) |
| 5. Editorial memory and continuous learning | Owner-supplied X JSON, bilingual retrieval, feedback, and approval-gated profiles | The owner's archive was imported and profile v2 was approved and activated. Profile v1 remains available for rollback. [Editorial memory](docs/editorial-memory.md) |
| 5.2. Retrieval refinement and operational readiness | Relevance-gated memory, automatic claim routing, and a limited authorized-source pilot | Offline retrieval regression and automatic routing are validated. The live pilot awaits approved inputs, available provider capacity, and a target-host check. [Pilot procedure](docs/limited-pilot.md) |
| Later sources and editorial features | Other eligible collectors, source discovery, and drafting | Each addition requires a documented access method, terms, budget, and recovery behavior. |

The [collector and bot results](docs/telegram-collection.md#live-test-results), [editorial tests](docs/editorial-provider.md), [investigation benchmarks](docs/investigation.md), and [intelligent research tests](docs/intelligent-research.md) record the verified scenarios.
