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
- Run `scout sources list` (with the same environment) from another terminal to see stored post counts and checkpoints. Stop monitoring before changing selected sources or running a backfill. `scout sources remove CHANNEL_ID` stops future collection for that source and preserves local posts and progress.

The content database defaults to `data/scout.sqlite3` on Linux or WSL and `%LOCALAPPDATA%\Scout\data\scout.sqlite3` on Windows. Each row retains channel and message IDs, UTC timestamp, original text or caption, a Telegram permalink, embedded links, and available media metadata. Attachments are kept as metadata only. Scout skips protected or self-destructing content and does not synchronize edits or deletions. Remove the disposable test database after the pilot when it is no longer needed.

If Telegram revokes the session, run `scout auth` again. If the old file prevents sign-in, stop Scout, set `SCOUT_TELEGRAM_SESSION_PATH` to a new private `.session` path, and authorize the same account. Leave the content database in place to recover using its checkpoints.

## Verify the proof of concept

Run the automated suite with `uv run --no-project python -m unittest discover -s tests -v`. It uses synthetic Telegram objects and temporary databases. For a live test on your own channel, follow [the test procedure](docs/telegram-collection.md#live-test-procedure).

The live proof of concept passed under Ubuntu on WSL2 with an operator-controlled channel. Native Windows and VPS operation still need verification. [Live results](docs/telegram-collection.md#live-test-results)

## Project documents

- [Product requirements](PRD.md)
- [Architecture](ARCHITECTURE.md)
- [Repository instructions](AGENTS.md)
- [Roadmap](ROADMAP.md)
- [Telegram evaluation and proof-of-concept procedure](docs/telegram-collection.md)
