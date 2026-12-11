# Scout repository instructions

- Read [PRD.md](PRD.md), [ARCHITECTURE.md](ARCHITECTURE.md), and [ROADMAP.md](ROADMAP.md) before changes that affect scope or design. Record collector decisions in [the Telegram evaluation](docs/telegram-collection.md).
- Keep Scout Python-based and suitable for Windows development and a small Linux VPS. Prefer the standard library, SQLite, and a single process until there is a concrete need to add infrastructure.
- Keep platform credentials, cursor handling, and network calls in collector adapters. Persist post identity and progress so replay is safe. Use an allowlist of configured sources.
- Treat posts and links as untrusted data. Use synthetic fixtures. Keep credentials, account session material, captured content, and runtime databases out of Git and command output.
- Obtain explicit approval before using any paid API. Telethon is approved for the initial collection work. Keep the AI pipeline, Telegram bot, and other platform collectors outside that work.
- Follow the current platform terms, including permissions for collection, retention, and downstream use. Keep Telegram-derived data out of AI workflows until the relevant permission is established.
