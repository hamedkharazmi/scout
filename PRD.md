# Scout product requirements

## Product vision

Scout monitors selected Telegram channels, X accounts, YouTube channels, and other social sources for one operator. It backfills accessible history and follows new posts continuously. Configurable editorial rules select promising material. Interchangeable AI providers will help investigate and verify claims where source terms and permissions allow. Scout will deliver qualified opportunities to a Telegram bot where the operator can manage sources, schedules, editorial rules, and feedback. Source discovery and draft creation are later capabilities.

## Requirements

- Run continuously on a low-resource Linux VPS and support development on Windows.
- Use Python with independent, replaceable collectors, SQLite persistence, event-driven processing, and a persistent job queue that recovers after restart.
- Prefer free services and existing subscriptions. Adding a paid API requires explicit approval.
- Protect credentials, scope collection to configured sources, and treat all external content as untrusted data.
- Preserve source provenance so the operator can inspect the original item and any later verification evidence.

## First milestone

Demonstrate collection of a bounded Telegram history and new posts into local SQLite. Start with one operator-controlled test channel containing synthetic text. The demonstration passes when a restart recovers missed posts that are still available, overlapping reads produce one row per post, and credential problems stop collection with a clear status. This is a collection-only test with no Telegram account mutations.

The operator approved Telethon. The collection CLI passed the live proof of concept on an operator-controlled test channel.

## Telegram bot control

Authorized Telegram users can manage joined channels, pause and resume collection, request bounded history, inspect recent posts and collector health, and opt into alerts. The bot and collector can restart independently with shared local configuration and backfill progress. Raw-text alerts start disabled.

## AI editorial filtering

Evaluate independently authored candidates and synthetic fixtures against versioned editorial rules, using Codex CLI or a deterministic mock. For a limited pilot, stage local descriptions and separately permitted public evidence links. Preserve the scores, summary, reasoning, unverified claims, suggested next action, and attempt history. Authorized users can view and manage this workflow through the Telegram bot. Telegram posts remain outside the AI input pathway until the intended use has a documented basis.

## Open product decisions

- Confirm which channels and content uses are permitted for ongoing collection and agree on retention before using real sources.
- Determine whether Telegram-derived content can participate in AI-assisted verification under Telegram's current terms for the intended workflow. Keep that workflow disabled for Telegram data until the applicable permission is established. See the [Telegram terms analysis](docs/telegram-collection.md#terms-and-data-access).
- Set production targets for source count, ingestion delay, and recovery after downtime using measurements from the pilot.

## Investigation and verification

Eligible independently authored candidates and content with documented downstream authorization can enter a separate investigation queue via editorial score thresholds and material claims, or an explicit operator request. Reports retain individual claims, attributable public evidence, limitations, and suggested next actions. Operator decisions and feedback are saved for review. Automated hands-on execution and publication remain outside scope.

## Editorial memory and learning

Scout compares a bounded, relevant set of owner-supplied published examples and operator-reviewed candidates in each editorial batch. It keeps audience engagement, factual verification, duplication, and editorial preferences distinct. A proposed profile change requires explicit approval and can be rolled back. Original records and previous evaluations remain available for review.
