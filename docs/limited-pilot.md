# Limited pilot with authorized sources

Run one to three independently authored candidates through the existing local intake, editorial worker, and investigation worker. Choose a concrete discovery with one or two claims that can be checked against permitted public sources. The operator can review the evidence in the existing private bot.

## Source scope

Stage your own description written outside Telegram. Record the permitted input, purpose and source links locally. Start with a small set of reviewed public documentation destinations and short permitted evidence excerpts. A public URL can be discovered before its retrieval or use has been authorized. Keep the destination allowlist to the exact hosts you have reviewed, and approve individual additional URLs in the existing review workflow as needed. [Candidate format and permissions](phase42-pilot.md#submit-and-review-candidates)

The pilot uses the existing manual intake. Collected Telegram posts, forwarded submissions and Telegram post URLs remain outside the AI workflow. Telegram's API terms restrict AI development and deployment uses of platform-derived data. Its content terms describe exceptions limited to explicit, informed and ongoing consent from all relevant users in the specific context. A controlled channel alone does not supply that permission. [Telegram API terms](https://core.telegram.org/api/terms#1-privacy-security) · [Telegram content terms](https://telegram.org/tos/content-licensing)

## Host and capacity checks

- Run the AI workers on Linux with bubblewrap and a working user namespace. Use the pinned Codex CLI and its packaged Code Mode host under the same service account. Keep its file-based ChatGPT sign-in outside Scout's repo and data directory. Verify sign-in in the service environment. Scout mounts the cache read-only and renewal happens outside the worker. The private Telegram bot needs its existing token and numeric allowlist. [Authentication and recovery](editorial-provider.md#authentication-and-limits)
- Use the same private `SCOUT_DATA_DIR` for both workers and the bot, on a local filesystem that supports SQLite WAL and file locks. Confirm profile v2 and take a consistent SQLite backup before the pilot. If moving to a VPS, check the restored profile, queue counts, permissions and a test restart under the target service account. Verify the private bot can open a candidate and its report from that database.
- Check the account's remaining Codex allowance and reset time in **Settings → Usage**. Scout's local call and token ledgers measure Scout requests. The account allowance can also include eligible ChatGPT use. Verify today's local usage from `scout ai usage` and `scout research status` before setting caps. Use an available quota window and sequence the first editorial and research runs. [OpenAI usage limits](https://help.openai.com/en/articles/20001625-understanding-chatgpt-and-codex-usage-limits)
- Check for queued or pending historical work before enabling automatic admission. The research worker considers completed editorial results that have no prior automatic-admission decision. Keep earlier decisions and results in place. Stop and inspect unexpected work before spending provider capacity.

## Run a bounded pilot

The commands below assume the same data directory and a quota window with room for the suggested caps. Replace the example host with a permitted documentation host. Use the normal private bot and the local draft file.

```sh
uv run --no-project scout ai memory status
uv run --no-project scout ai usage
uv run --no-project scout research status
uv run --no-project scout ai budget --calls 3 --tokens 45000
uv run --no-project scout research configure --auto on --depth 2 --max-depth 3 --call-budget 3 --request-budget 10
uv run --no-project scout ai stage-candidate /private/path/candidate.json --independent
```

Submit with `/submit_candidate DRAFT_ID` in the authorized private bot. Then run the workers sequentially for the first set.

```sh
uv run --no-project scout ai enable
uv run --no-project scout ai worker --provider codex --concurrency 1 --batch-size 3 --once
uv run --no-project scout research enable
uv run --no-project scout research worker --analysis codex --search native --native-search-mode cached \
  --allow-host docs.example.org --max-rounds 2 --max-searches 1 --max-pages 3 --max-ai-calls 2 \
  --max-tokens 40000 --max-seconds 150 --once
```

Scout starts with supplied eligible URLs. Native search provides discovery leads where needed. The bounded HTTPS adapter retrieves authorized evidence separately. Open `/candidate EDITORIAL_ID` and follow **Investigation**. Check claim status, evidence links, practical limitations and outstanding test needs before accepting a recommendation. Document checks and independent corroboration can inform a recommendation. A hands-on action records the operator's intent to test.

After the first run, compare queue state and usage before resuming. Confirm that a retry of a submitted draft leaves one editorial job and that a worker restart does not duplicate completed work. If evidence remains unavailable because a site is unapproved, assess the exact URL before granting permission. If a provider hold or budget stops progress, preserve the job and resume after the allowance is available. Disable new processing with `scout ai disable` and `scout research disable` when the pilot ends. Existing job and review records stay available. [Investigation controls and recovery](investigation.md)

## Phase 6.2 EC2 pilot

On 2026-12-11 the authorized ChatGPT Plus session reported 100% short-window allowance and 69% longer-window allowance after the reset, with no additional credits. The owner approved using Plus for this pilot. The VPS ran the deployed systemd workers sequentially with one three-item editorial batch and a limit of one investigation. The operator posted independently authored copies in the controlled channel, and Scout collected all three. The private bot admitted the original local drafts by ID. No Telegram-derived content entered the model calls.

| Candidate | Relevance / usefulness / novelty | Editorial decision | Investigation |
| --- | ---: | --- | --- |
| 21, offline captions with sherpa-onnx | 94 / 87 / 74 | Investigate | Automatically routed to report 15. Documentation supports offline streaming recognition. CPU-only real-time performance on a Raspberry Pi 4 remains unverified. |
| 22, exaggerated Chrome Prompt API offer | 63 / 23 / 25 | Discard | The editorial stage flagged device and setup claims. Official Chrome documentation specifies device requirements and an initial model download. |
| 23, generic AI announcement | 18 / 2 / 4 | Discard | The announcement offered no concrete release, access change or workflow. |

Profile v2 applied to all three drafts. The memory gate selected zero excerpts and supplied one prior-coverage signal for Chrome. The model cited that signal when assessing novelty. The investigation fetched the two supplied URLs first and stored them as evidence IDs 23 and 24. One completed cached native search returned 12 URLs. Scout retained these as leads, including normalized GitHub metadata links, and based the supported verdict on a stored passage from the official documentation. No hands-on claim or independent corroboration was recorded. [sherpa-onnx documentation](https://k2-fsa.github.io/sherpa/onnx/) · [GitHub repository metadata](https://api.github.com/repos/k2-fsa/sherpa-onnx) · [Chrome Prompt API documentation](https://developer.chrome.com/docs/ai/prompt-api)

| Stage | Codex calls | Reported input / output | Cached input included | Worker wall time | Peak worker cgroup memory |
| --- | ---: | ---: | ---: | ---: | ---: |
| Editorial | 1 | 11,299 / 560 | 0 | 16 s | 129 MiB |
| Research | 2 | 34,685 / 685 | 21,248 | 26 s | 116 MiB |
| Total | 3 | 45,984 / 1,245 | 21,248 | 42 s | Sequential workers |

Candidate 21 went from submission to completed report in 499 seconds, including the wait for the provider reset. Available host RAM stayed above 2.57 GiB, and free root disk stayed above 1.30 GiB. The hourly disk warning is active at 500 MiB in the Scout journal. The two source reads used public HTTPS and Tavily remained disabled.

The operator opened the report through the private bot and rejected investigation 15. A fresh process found the saved decision and retrieved it as an example for a related offline-caption probe. An unrelated database-import probe omitted it. The probes queued no model calls, and profile v2 remained active. The current bot delivers recommendations on demand through `/candidate` and its investigation view.

The live run encountered no provider limit. All 134 automated tests passed, including an analysis limit retaining a partial report and a native search limit holding subsequent work. Both workers and automatic admission are disabled after the run, with the pre-pilot budgets restored. Continuous operation remains gated on source permissions and sustained provider capacity.
