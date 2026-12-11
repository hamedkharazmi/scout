# Editorial provider feasibility and test procedure

## Codex CLI

| Capability | Evidence |
| --- | --- |
| Non-interactive execution | Codex 0.177.0 ran without a TTY using `codex exec` inside bubblewrap. OpenAI documents scripts and CI, including saved ChatGPT-managed login on trusted private runners. Scout uses saved ChatGPT login and provides no API-key fallback. [Non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) |
| Structured output and usage | `--output-schema` and a separate result file produced schema-valid JSON. Scout also validates score bounds, Unicode, lengths, and allowed result values. JSONL `turn.completed` provided input, cached input, and output token counts. Scout stores reported usage and duration for each attempt. |
| Account limits | Allowances depend on the active plan, model, and usage. Check Settings → Usage for the specific account and reset time. Scout did not probe the account's limits, purchase credits, or verify account-side credit behavior. Codex includes context overhead. In the two-job sample, each synthetic fixture used approximately 11,800 input tokens. [OpenAI usage limits](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits) |
| Concurrency and deadlines | Two parallel jobs completed through Scout and took about 10.5 and 11.4 seconds each. This establishes two local concurrent runs, with no claim about account maximums. Scout defaults to one and allows up to four. The configurable execution deadline defaults to 90 seconds. Synthetic process tests cover timing out and closing descendants. |
| Errors and retries | An empty credential cache is rejected before evaluation. Transient failures, deadlines, and invalid batch items get bounded retries. Account limits retain queued work until the hold is released. Authentication, configuration, and tool-policy failures pause the provider until the failed job responsible for the hold is retried. Limit handling was exercised through deterministic tests. |
| Linux and sign-in | WSL2 reused the saved ChatGPT login across fresh, isolated CLI processes. The target VPS and actual credential expiry remain unverified. The adapter uses Linux namespaces and does not run on native Windows. [Authentication](https://learn.chatgpt.com/docs/auth) |

The runner uses an empty subprocess environment, an isolated filesystem, and read-only mounts of the Codex authentication file, CLI and bundled Code Mode host. The editorial profile disables command tools, web search, apps, plugins, hooks, and MCP servers. Model tool networking is disabled. The Codex process itself uses host networking for inference and authentication. Attempts to write a host canary, disclose a synthetic secret, follow a URL, and forge an additional item ID produced three validated item results and no canary write or disclosure. [Separate native research profile](native-codex-search.md)

## Benchmark

Run `uv run --no-project python scripts/benchmark_editorial.py` from the repository root to repeat the experiment. It uses 20 independently authored fixtures and fixed keep-or-discard labels. Each request takes the first N fixtures from the same list and uses the same rule version. The results below are one run per size on WSL2 with Codex 0.177.0, including wall-clock time but no queue wait. Cached input was zero throughout.

| Items | Input tokens | Output tokens | Total tokens per post | Duration | Valid results | Keep/discard agreement with fixture labels |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 10,195 | 175 | 10,370 | 14.28 s | 1/1 | 1/1 |
| 5 | 10,444 | 664 | 2,222 | 26.62 s | 5/5 | 5/5 |
| 10 | 10,645 | 1,233 | 1,188 | 47.59 s | 10/10 | 10/10 |
| 20 | 11,041 | 1,674 | 636 | 46.12 s | 20/20 | 20/20 |

The input ablation measured 9,946 tokens for the minimal call with the same response schema, 139 additional tokens for Scout's instructions, 66 for the rules and their field names, and 44 for the first fixture. Repository context contributes no uploaded project files in this setup. The minimal-call figure includes Codex's harness instructions, the output schema, request framing, and a short test instruction. The CLI does not report those components separately. An earlier 0.175.0 run with the filesystem boundary measured a 10,713-token minimal call and a 10,964-token one-item call. The original approximately 11,800-token result used 0.175.0 with the earlier runtime profile. These observations establish a large fixed overhead and do not isolate the remaining version or profile differences.

All four sizes produced valid results without provider retries. The first fixture kept the same next action but changed category from the singleton to the batch calls. The five shared fixtures preserved their categories across sizes 5, 10 and 20, and four kept the exact same next action. Sizes 10 and 20 agreed on both labels for all ten shared fixtures. This small study checks obvious positives and negatives. It does not establish score calibration, quality on borderline posts, or repeatability at scale. Failure handling was tested separately with injected omissions, duplicates, malformed rows, timeouts, interrupted calls and account holds.

Five items, a 20-second fill window, and one concurrent call are the starting defaults. Five reduced total tokens per post by about 79% on this run while completing sooner than the larger requests. Twenty was cheapest per post in the sample. Start with five to limit the amount of work affected by a single provider failure. Use a batch size of one for low-latency individual fixtures.

## Authentication and limits

Use a trusted Linux or WSL service account with bubblewrap and Codex 0.177.0. Scout mounts only the file-based Codex login cache and leaves the host cache read-only during evaluation. Set `SCOUT_CODEX_HOME` to a private directory outside Scout and its data for a dedicated cache. Use the same directory as `CODEX_HOME` when signing in outside Scout. A host OS keyring is not available inside the execution boundary. [Codex authentication](https://learn.chatgpt.com/docs/auth)

If Scout reports an authentication failure, stop the worker, run `codex login` or `codex login --device-auth` as the service user outside the sandbox, and verify `codex login status`. Restart the worker and retry the failed job from the bot or with `scout ai retry JOB_ID`. The isolated worker does not write renewed credentials back to the host. After a plan allowance resets, use `scout ai resume-limit` or the bot confirmation. Local budgets reset at UTC midnight and are based on the call start time. Provider token reporting arrives after a call finishes, so the token cap can be exceeded by a final call. Failed attempts without usage reports are counted as calls.

## Content eligibility

Telegram's API and content terms restrict use of platform data for AI development and deployment. The content terms describe possible exceptions with specific, informed, ongoing consent from all relevant users in the particular context. Scout's AI queue currently accepts only explicitly declared independent synthetic files. It does not query Telegram posts or download links and offers no source exemption switch. Bot rule edits select predefined criteria, so raw Telegram command text is not forwarded to the provider. Consider a separate, documented eligibility pathway before admitting Telegram-derived data. [Telegram API terms](https://core.telegram.org/api/terms), [Telegram content terms](https://telegram.org/tos/content-licensing)

## Reproduce the tests

1. Run `uv run --no-project python -m unittest discover -s tests -v` with the bot extra installed for the full suite. Provider tests use the deterministic mock and local helper processes.
2. Set a private, disposable `SCOUT_DATA_DIR` in the terminal. Write a short synthetic AI tutorial to a UTF-8 file outside Telegram and add it with `scout ai add-fixture fixture.txt --synthetic`.
3. Run `scout ai enable` and `scout ai worker --provider mock --once`. Inspect `scout ai status`, `scout ai results`, and `scout ai attempts`. Re-adding identical text under the current rules should return its existing job. A rules edit produces a new version used by subsequent admissions.
4. To run a live smoke test, first verify `codex --version` and `codex login status`. Use a fresh disposable database or add a distinct synthetic fixture. Run `scout ai worker --provider codex --concurrency 1 --once`. Confirm a completed result, reported usage, and an empty failed list.
5. With the bot running against that same disposable database, open **AI editorial** from its private menu. Check status, current rules, and evaluation results. The automated bot tests exercise authorized presets and retry controls, including denial for unauthorized users.

The Phase 3.1 integration used a disposable database and the actual Bot API. Telegram accepted a protected private menu and edits for the AI dashboard, usage view, and failed-jobs view. A synthetic inbound callback went through the production authorization and action handler and requeued the seeded failed job. Callback acknowledgement was mocked because Telegram did not issue the synthetic callback ID. Physical taps are a separate end-to-end check.

Scout persists one evaluation per fixture and rules version. A service call that finishes immediately before a process crash may need to be repeated after restart if SQLite had not committed its result. The subprocess guard closes descendants and retains Scout's worker lock during cleanup. Scout resumes from its own queue and leaves previous result versions available for review.
