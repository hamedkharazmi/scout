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

## Verify the proof of concept

Run the automated suite with `uv run --no-project python -m unittest discover -s tests -v`. It uses synthetic Telegram objects, simulated Bot API calls, and temporary databases. For a live collector test on your own channel, follow [the test procedure](docs/telegram-collection.md#live-test-procedure).

The live collector and bot tests passed under Ubuntu on WSL2 with an operator-controlled channel. Native Windows and VPS operation still need verification. [Collector results](docs/telegram-collection.md#live-test-results), [Bot results](docs/telegram-collection.md#bot-integration-checks)

## Project documents

- [Product requirements](PRD.md)
- [Architecture](ARCHITECTURE.md)
- [Repository instructions](AGENTS.md)
- [Roadmap](ROADMAP.md)
- [Telegram evaluation and proof-of-concept procedure](docs/telegram-collection.md)
