# Scout

Scout collects posts from selected Telegram broadcast channels using your Telegram user account. This proof of concept provides bounded history backfills, live collection, and recovery after downtime. Use it with a test channel you control and synthetic posts. Wider use depends on the permitted purpose, sources, and retention under Telegram's API and content terms. [Telegram API terms](https://core.telegram.org/api/terms), [Telegram content terms](https://telegram.org/tos/content-licensing)

## Install and authorize

Use Python 3.12 or newer. Scout has one direct runtime dependency, Telethon. These commands work from the repository root on Linux, WSL, and Windows with uv installed.

```sh
uv venv --python 3.12
uv pip install -e .
```

1. Create your own application API ID and hash using Telegram's API development tools. [Telegram setup](https://core.telegram.org/api/obtaining_api_id)
2. Copy `.env.example` to a local `.env` and enter `SCOUT_TELEGRAM_API_ID` and `SCOUT_TELEGRAM_API_HASH` in your editor. On Linux or WSL, set the file to mode `0600` before entering the values. On Windows use a workspace with a private ACL. You can also supply the environment variables directly from a private service environment.
3. Run the authentication command in your own terminal. Scout prompts for the phone number, Telegram login code, and two-step password when enabled. The prompts hide input and the code and password are used only for sign-in.

```sh
uv run --no-project --env-file .env scout auth
```

Keep the session and content database on a private local disk. The default session lives at `secrets/scout.session` on Linux or WSL and under `%LOCALAPPDATA%\Scout\secrets` on Windows. On POSIX Scout checks directory ownership and private permissions and creates new session files as `0600`. Windows uses the permissions inherited from your profile. If you configure custom paths, use a user-private Windows ACL. Keep `.env`, Telegram sessions, and local databases out of Git, backups shared with others, and chat.

## Collect posts

Use the positive numeric channel ID printed by `channels` and replace `1234567890` with your test channel's ID.

```sh
uv run --no-project --env-file .env scout channels
uv run --no-project --env-file .env scout sources add 1234567890
uv run --no-project --env-file .env scout backfill 1234567890 --limit 20
uv run --no-project --env-file .env scout backfill 1234567890 --limit 100 --since 2026-12-01 --until 2026-12-11
uv run --no-project --env-file .env scout monitor
```

- `channels` lists joined broadcast channels. `sources add` records the newest message ID when you first select a channel. Use `backfill` for posts already present at selection.
- Backfill collects the newest eligible posts within the requested range. `--since` is inclusive, `--until` is exclusive, and dates without an offset use UTC. An interrupted backfill can resume from its stored position when you repeat it with the same arguments.
- `monitor` listens for live posts, reconciles on startup and reconnect, and checks history every five minutes by default. Use `--interval SECONDS` to change that. Stop it with Ctrl+C, or send SIGTERM on Linux. After a Telegram flood wait, Scout saves the retry deadline across restarts. Lost connections trigger automatic retries. Revoked sessions stop collection and require authorization.
- Run `scout sources list` (with the same environment) from another terminal to see stored post counts and checkpoints. Use the bot for source changes and scheduled backfills while monitoring. The separate CLI source changes and manual backfills require the monitor to be stopped. CLI `sources remove CHANNEL_ID` disables the source and preserves local posts and progress.

The content database defaults to `data/scout.sqlite3` on Linux or WSL and `%LOCALAPPDATA%\Scout\data\scout.sqlite3` on Windows. Each row retains channel and message IDs, UTC timestamp, original text or caption, a Telegram permalink, embedded links, and available media metadata. Attachments are kept as metadata only. Scout skips protected or self-destructing content and does not synchronize edits or deletions. Remove the disposable test database after the pilot when it is no longer needed.

If Telegram revokes the session, run `scout auth` again. If the old file prevents sign-in, stop Scout, set `SCOUT_TELEGRAM_SESSION_PATH` to a new private `.session` path, and authorize the same account. Leave the content database in place to recover using its checkpoints.

## Telegram bot controls

Install the optional aiogram dependency with `uv pip install -e '.[bot]'`. Create a dedicated bot with BotFather, then set `SCOUT_BOT_TOKEN` and the comma-separated `SCOUT_BOT_USER_IDS` in the private `.env`. Use numeric Telegram **user** IDs. Every listed user can operate Scout in their own private conversation with the bot. Keep the token local. [Telegram bot setup](https://core.telegram.org/bots/features#botfather)

Run the collector and the bot in separate terminals from the same directory, using the same `SCOUT_DATA_DIR`.

```sh
uv run --no-project --env-file .env scout monitor
uv run --no-project --env-file .env scout bot
```

Open a private chat with the bot and send `/start` or `/menu`. The inline menu links to sources, recent posts, collector health, recent errors, and backfill jobs. **Add source** uses the collector's recent list of joined channels. A newly selected channel starts from the newest ID seen at that refresh. Wait for the collector to refresh after joining a new channel. Disable a source to keep it in the list, or remove it to archive its configuration and cancel its pending work. Stored posts and recovery progress are retained.

Use **Pause collection** to suspend ingestion and queued history work. Resume recovers still-visible posts. A backfill can be queued while paused. The collector processes it in bounded batches while continuing to receive live updates.

```text
/backfill CHANNEL_ID LIMIT [SINCE|-] [UNTIL|-]
/backfill 1234567890 20 2026-12-01 2026-12-11
```

The bot accepts 1–5,000 posts, with an inclusive `SINCE` and exclusive `UNTIL`. Dates without an offset use UTC. Scout saves the job and its progress. Each channel can have one active backfill.

Alerts start off globally and per source. Enable both to receive alerts for newly observed live posts, after opening the bot's private chat. Alerts contain a source label and link by default. **Include text in alerts** opts into excerpts. Opening **Recent posts** explicitly requests stored excerpts. Use those features only for sources you are permitted to display through the bot. History and recovery scans do not generate alerts. A delivery with an uncertain outcome is shown in Health and is not retried, to avoid sending a duplicate.

## AI editorial filtering

AI processing starts disabled. It accepts independent test fixtures and locally authored candidate drafts. For a draft, prepare a JSON description and permitted source URLs outside Telegram and run `scout ai stage-candidate FILE --independent`. In the private bot, send `/submit_candidate DRAFT_ID`. The bot submits the draft by ID. [Candidate format and private review](docs/phase42-pilot.md)

```sh
uv run --no-project scout ai add-fixture fixture.txt --synthetic
uv run --no-project scout ai enable
uv run --no-project scout ai worker --provider mock --once
uv run --no-project scout ai results
uv run --no-project scout ai attempts
```

Use `scout ai status`, `scout ai failed`, and `scout ai retry JOB_ID` to manage the queue. The optional bot's **AI editorial** menu shows results, scores, suggested follow-up, rules, and failed jobs. It can pause intake by the worker and retry a failed job. To edit the priorities from the bot, send a preset list such as `/rules_set priorities tools, workflows, tutorials`. The menu lists the available presets. Use `scout ai set-rule priorities "Your local criteria" --independent` for independently authored local criteria. Each edit creates a version for new jobs.

To use Codex, install the verified Codex CLI 0.177.0 with its packaged `codex-code-mode-host`, and bubblewrap on Linux or WSL. Sign in with your existing ChatGPT account, then run `scout ai worker --provider codex --once`. Omit `--once` for continuous processing. Editorial batching and its strict tool-free profile apply to each call. [Codex setup and limits](docs/editorial-provider.md#codex-cli)

Use `scout ai usage`, `scout ai calls`, or the bot's **AI editorial → Usage** view to inspect provider calls, tokens and duration. Set daily UTC budgets with `scout ai budget --calls 10 --tokens 150000`. Each cap defaults to unlimited and zero removes it. The call cap is checked before a new call. The token threshold uses reported input plus output, so the last call can take usage past it. The worker uses one outstanding call while a token cap is set.

Scout strips surrounding whitespace to deduplicate exact text, rejects empty fixtures, and applies only exclusions you explicitly configure. Use `scout ai exclusions --literal 'example phrase'` to replace the exclusion list or `scout ai exclusions --clear` to clear it. Matches are case-insensitive substrings. Pending fixtures are checked before evaluation.

If Codex reports an account limit, jobs stay queued. Once the allowance resets, release the hold with `scout ai resume-limit` or the confirmation in the bot's Usage view. For expired sign-in, renew the CLI's credential cache outside the sandbox and use **Failed jobs → Retry** or `scout ai retry JOB_ID`. [Authentication recovery](docs/editorial-provider.md#authentication-and-limits)

## Investigation and verification

Investigation has its own worker, enable switch, and budgets. It accepts eligible completed editorial work or a local JSON fixture declared as synthetic. Automatic admission is off by default. When enabled, candidates that meet both score thresholds advance on an `investigate` recommendation or a `review` recommendation with explicit claims to check. The private bot shows evidence review status separately from editorial scores. [Fixture format and benchmark](docs/investigation.md)

```sh
uv run --no-project scout research request EDITORIAL_ID
uv run --no-project scout research enable
uv run --no-project scout research worker --once
uv run --no-project scout research list done
uv run --no-project scout research report INVESTIGATION_ID
```

Omit `--once` to process jobs continuously. Use `scout research status` for queue and usage counts. The private bot's **Investigations** menu shows pending jobs, reports with claim-level evidence, and failed jobs. It also supports decisions, deeper research, and `/investigation_feedback JOB_ID approve|reject|hands_on [TEXT]`. Decisions are recorded for review. Marking a job for hands-on testing does not start a test.

The public provider retrieves allowlisted HTTPS documents and documented GitHub repository metadata. Enable `scout research worker --analysis codex` to plan research and analyze evidence for unfamiliar claims. Add `--search github` to discover repositories through GitHub's public API. In the private bot, **Research details** shows sources, unresolved claims and usage. `/investigation_url JOB_ID public HTTPS_URL` approves a permitted exact destination and queues a follow-up. Source attribution and validated evidence determine the verdict. Telegram posts stay outside the investigation pipeline. [Controls, budgets and benchmarks](docs/intelligent-research.md)

Native Codex search is the default general-purpose provider with `scout research worker --analysis codex`. It runs in cached mode by default. Select `--native-search-mode live` when needed or `--search off` for URL-only work. `scout research native-search-check` verifies that an isolated native call returns actual results. Scout stores search URLs as leads and validates evidence after a separate permitted retrieval. GitHub remains an explicit scoped option. Tavily stays off unless explicitly selected and requires no credentials for normal operation. [Native search and pilot follow-up](docs/native-codex-search.md)

## Editorial memory

Import your own @The_MissAI posts from local JSON with `scout ai memory import-x FILE --owned`. Scout groups threads and includes only examples that meet its relevance threshold. The packet may contain prior coverage alone or no memory. **AI editorial → Editorial memory** lets you review suggestions after enough feedback accumulates. A profile activates only after approval. [Import format, retrieval and review controls](docs/editorial-memory.md)

Use the [limited pilot procedure](docs/limited-pilot.md) for permitted, independently authored candidates and a bounded run under the existing Codex subscription.

For an existing Ubuntu VPS, follow the [VPS deployment runbook](docs/vps-deployment.md) for preflight, isolated services, credential setup, SQLite migration, and restart checks.

The [seven-day readiness plan](docs/continuous-pilot.md) covers source permissions, private recommendation alerts, queue limits, daily stats and provider recovery.

[RSS/Atom intake and shared Codex limits](docs/feeds.md) describes the Phase 7.2 controls, authorization workflow and ten potential pilot feeds.

Open **Daily limits** in the private bot or send `/limits`. Use `/limits candidates 200`, `/limits codex off` or `/limits investigations off` to change the UTC caps. The defaults are 200 candidate admissions per day and no local daily cap on shared Codex calls or investigation attempts. Codex still waits for confirmed included subscription allowance.

Under **Sources**, manage Telegram channels by joined list or with `/source_add telegram @CHANNEL` and inspect their post counts and checkpoints. Add a saved X account with `/source_add x @HANDLE [SECONDS]`, then manage its monitoring preference and inspect its interval. X collection awaits provider verification and approval. [X provider and authentication](docs/x-collection.md)

`scout x-quota` configures independent Free and delegated paid account budgets. Use `/x_allocate SOURCE_ID LABEL` in the private bot to assign a configured credential reference. This prepares allocation and accounting for a future X collector. [Configuration and permissions](docs/x-collection.md#free-and-delegated-paid-allocations)

## Proxy channel relay

The repository also contains a small Telegram relay that adds fresh proxy links to a recent post from a Telegram channel that shares X content. It uses its own service, Telegram session, and SQLite state. [Configuration and VPS setup](docs/proxy-relay.md)

## Verify Scout


Run the automated suite with `uv run --no-project python -m unittest discover -s tests -v`. It uses synthetic Telegram objects, simulated Bot API calls, and temporary databases. For a live collector test on your own channel, follow [the test procedure](docs/telegram-collection.md#live-test-procedure).

Live Telegram tests used an operator-controlled channel on Ubuntu under WSL2 and on the EC2 VPS. Native Windows operation still needs verification. [WSL2 collector and bot results](docs/telegram-collection.md#live-test-results) · [VPS operational results](docs/vps-deployment.md#7-operational-test-results)

## Project documents

- [Product requirements](PRD.md)
- [Architecture](ARCHITECTURE.md)
- [Repository instructions](AGENTS.md)
- [Roadmap](ROADMAP.md)
- [Telegram evaluation and proof-of-concept procedure](docs/telegram-collection.md)
