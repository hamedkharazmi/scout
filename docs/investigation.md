# Phase 4 investigation and verification

This page records the deterministic verification baseline. [Native Codex search](native-codex-search.md) diagnoses the original isolated-probe failure and records the current provider behavior. [Phase 4.1 intelligent research](intelligent-research.md) introduced AI analysis, repository search, and exact-URL approval.

## Verified research capabilities

| Mechanism | Observed in the Scout environment |
| --- | --- |
| Codex CLI 0.177.0 | The CLI accepted `web_search="cached"`, `"live"` and `"indexed"` with the pinned, isolated runner and a fixed public Python documentation query. The probes reported an unavailable error item and emitted no successful web-search tool event, despite exit code zero. The CLI's answer and any URL it supplied were therefore excluded as evidence. The cached and live probes took 17.07 and 14.67 seconds and reported 33,780 input tokens each, including 22,272 cached input tokens. A separate indexed probe took 16.49 seconds and also reported an unavailable event. These are observations about this isolated authentication/runtime profile. [Codex search settings](https://learn.chatgpt.com/docs/agent-approvals-security) |
| Public documentation HTTPS | Retrieved and parsed Python 3.11 docs in 2.44 seconds, Python 3.10 docs in 2.00 seconds, and the GNU GPL text in 1.90 seconds. HTML scripts and navigation were skipped. Explicit publication dates are retained when exposed in recognized metadata. A retrieval timestamp only establishes when Scout saw the document. |
| GitHub public metadata | Unauthenticated documented `GET /repos/{owner}/{repo}` returned metadata for `ollama/ollama` in 1.40 seconds and exposed SPDX `MIT`. A separate GitHub repository page fetch took 2.65 seconds. Public requests have a documented primary limit of 60 per IP per hour, and secondary limits can apply. Repository SPDX metadata describes the repository and does not establish the license of every associated model or service. [Repository endpoint](https://docs.github.com/en/rest/repos/repos#get-a-repository), [GitHub rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api) |

Scout uses the public HTTPS provider in the CLI and a deterministic mock provider in the offline tests. Discovery uses a small curated catalog, explicitly permitted links in an independent fixture, and documented GitHub metadata for recognized repository URLs. A local operator can add reviewed publishers, independent sources, and claim match rules through a separate catalog. Arbitrary web search, logged-in sources, JavaScript-rendered pages, and open-ended semantic verification are outside this implementation.

## End-to-end benchmark

One small WSL2 run used four independently authored synthetic claims and the public provider. It exercised the actual SQLite queue, HTTPS retrieval boundary, classification, evidence persistence, and cached replay. These measurements are single samples.

| Run | Public HTTPS requests | Duration | Supported | Contradicted | Unverified | Evidence records |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cold investigation | 3 | 6.888 s | 2 | 1 | 1 | 3 |
| Warm deeper investigation | 0 | 0.143 s | 2 | 1 | 1 | 3 |

The sources were the versioned Python documentation, the Ollama repository, and its public GitHub metadata. The versioned Python page resolved the feature-version claims, and GitHub metadata resolved the repository license claim. No source resolved the synthetic throughput claim. Conflict, explicit freshness cutoffs, independent corroboration, timeout, budget exhaustion, and misleading source markup were tested against controlled fixtures.

## Evidence and source permissions

The public verifier associates checked exact URLs with publisher or operator-reviewed evidence and conservative literal matches. A candidate cannot declare its own source authoritative or supply the phrase that verifies it. An original-source URL is surfaced as a candidate-provided lead. Only a separate reviewed source identified by the operator can count as independent corroboration, and the report applies a conservative same-site check. Source and claim governance is required for new products. Unconfigured claims commonly remain unverified.

Evidence stores the exact retrieved URL, retrieval time, source classification, optional publication date, observation, and a limited excerpt when explicitly permitted. Reports distinguish document review and independent corroboration. Marking a report for hands-on testing records an operator decision without executing anything. Relevant checks can cover pricing, limits, features, accounts, watermarks, license, geography, and reproducibility when the relevant public evidence exists. Absence of evidence never establishes the absence of a fee, watermark, or restriction.

Eligible inputs are locally staged, independently authored descriptions or declared synthetic fixtures. Collected Telegram content stays outside the research queue, and the public lookup rejects Telegram post hosts. Written feedback stays local. Telegram's published content terms govern any later proposal to process material obtained through the platform. [Telegram content terms](https://telegram.org/tos/content-licensing)

## Reproduce and operate

Use a disposable `SCOUT_DATA_DIR` and write the following independently authored UTF-8 fixture to `fixture.json`.

```json
{
  "name": "Synthetic Python and Ollama feature check",
  "summary": "Verify a Python feature and the Ollama repository license against primary documentation.",
  "entities": ["python asyncio", "ollama"],
  "claims": [
    {"text": "Asyncio TaskGroup was added in Python 3.11.", "check": "features"},
    {"text": "Asyncio TaskGroup was added in Python 3.10.", "check": "features"},
    {"text": "Ollama's GitHub repository is MIT licensed.", "check": "license"},
    {"text": "The offline workflow doubles throughput for every input.", "check": "reproducibility"}
  ],
  "sources": [
    {"url": "https://docs.python.org/3.11/library/asyncio-task.html", "kind": "official"},
    {"url": "https://api.github.com/repos/ollama/ollama", "kind": "official"}
  ]
}
```

```sh
uv run --no-project scout research add-fixture fixture.json --synthetic
uv run --no-project scout research enable
uv run --no-project scout research worker --once
uv run --no-project scout research list done
uv run --no-project scout research report 1
uv run --no-project scout research deeper 1
uv run --no-project scout research worker --once
```

The continuous worker polls independently of the bot and editorial worker. Automatic admission defaults off. When enabled, it considers completed `investigate` results and `review` results with a claim supplied in the candidate or flagged by editorial analysis. Both must meet both configured scores. The defaults are 75 relevance and 70 usefulness. A useful idea with only a proposed hands-on test can stay in editorial review. A discarded result stays out of automatic research. The bot distinguishes editorial scores from evidence review status. Its hands-on action records a decision for manual testing.

Use `scout research configure --auto on --depth 3 --max-depth 6 --call-budget 10 --request-budget 25` to configure admission, depth and daily UTC caps. Existing active jobs deduplicate by normalized claims, discovery entities, freshness constraints, and source scope. Recent completed reports are reused until TTL expiry. The candidate view can open the shared report. Results already considered by automatic admission keep that history. Use manual research for a specific older candidate when needed. Local usage is based on job attempts and reserved public GETs, including failed requests. Rate-limit headers control the durable hold when supplied. Lookup results and misses persist while a job is paused at a budget boundary.

Use `--catalog reviewed.json` for an operator-reviewed JSON array with the same `name`, `summary`, `entities`, `claims` and `sources` schema. Catalog entity names and aliases are used for discovery. Catalog claim entries can set `supports` and `contradicts` to short literal phrase lists and `min_published` to an ISO publication-date cutoff. If entries use different cues or authority, split them by source. Set `quote: true` only when a short evidence excerpt is permitted. Add a specifically permitted hostname using `--allow-host`. The catalog is trusted local configuration and must never be generated from a candidate or fetched content.

The public worker accepts exact configured HTTPS hostnames on port 443. It resolves and pins a global-unicast address, checks the TLS certificate hostname, refuses redirects, avoids proxy settings and credentials, limits text/JSON/HTML sizes, and runs DNS and socket reads in a killable process. Public document lookup performs no script execution or account actions. The offline suite tests forged evidence and invalid source authority, recovery, limits, private address variants, redirect policy, malicious markup, and private Bot API review controls. Run it with `uv run --no-project python -m unittest discover -s tests -q`.

The live private-bot smoke test sent synthetic research views through Telegram's Bot API. Six message edits were accepted. Simulated inbound updates exercised the report, claim evidence, hands-on decision, and deeper request. The last two actions were verified in a temporary database.
