# Phase 4.2 pilot and operator review

[Native Codex search and the resumed investigations](native-codex-search.md#pilot-follow-up) record the follow-up to this initial run. Tavily is disabled by default and requires no credentials for the current milestone.

## Submit and review candidates

Author the description outside Telegram. Use your own words and include public source links you have reviewed for the intended use. The [pilot dataset](../fixtures/phase42-pilot.json) contains 20 examples. Copy the value of an entry's `candidate` field into a local JSON file, or follow this shape.

```json
{
  "name": "Local notes lookup with a vector index",
  "summary": "Compare exact and approximate lookup on a small set of independently authored notes.",
  "entities": ["Faiss"],
  "claims": [{"text": "Faiss provides similarity search over dense vectors.", "check": "features"}],
  "sources": [{"url": "https://api.github.com/repos/facebookresearch/faiss", "kind": "public"}]
}
```

1. Run `scout ai stage-candidate FILE --independent` using the same data directory as the bot.
2. In your authorized private bot chat, send `/submit_candidate DRAFT_ID`. The bot queues the local draft once and returns its editorial ID.
3. Use `/candidate EDITORIAL_ID` to see the recommendation, score, reasons and investigation when available. The standard editorial worker processes the draft. Eligible results enter the standard investigation queue if automatic admission is enabled. `/investigate EDITORIAL_ID` requests a separate explicit review.
4. Use `/candidate_feedback EDITORIAL_ID approve|reject|hands_on [TEXT]` at the editorial level. An investigation also offers **Approve**, **Reject**, and **Hands on** buttons and `/investigation_feedback JOB_ID approve|reject|hands_on [TEXT]`. The draft, submitting user, decisions and optional feedback persist locally. Feedback does not change rules or feed a model.

Telegram carries a numeric draft ID, a review view and operator actions. The AI input comes from the locally staged description. The bot rejects forwarded submissions and does not copy chat prose, posts or attachments into the queue. The locally staged description must be independently authored. Telegram-origin content remains excluded. [Telegram content terms](https://telegram.org/tos/content-licensing)

## Tavily setup and boundaries

Save a Tavily **Researcher** key as `~/.config/scout/tavily.key` for the worker account, or configure `SCOUT_TAVILY_KEY_FILE` to point to another private key file outside the repository. Use mode 0600 on Linux or a restricted ACL on Windows. Disable pay-as-you-go in the account dashboard. `scout research tavily-check` verifies the account and attempts one basic search. `scout research tavily-usage` shows the local ledger. The current account's authenticated check is pending a key.

```sh
uv run --no-project scout research worker --analysis codex --search tavily --tavily-day 10 --tavily-month 200
```

Scout checks Tavily's documented usage endpoint before every uncached search and proceeds only for a confirmed free plan with zero paid-overage allowance. It refuses an exhausted plan. Each new POST reserves one credit locally before sending, records the provider's reported usage where available, and counts ambiguous failures conservatively. Local day and month limits use UTC and are separate from provider billing windows. The no-card plan advertises 1,000 monthly credits and one credit for basic search. Scout disables automatic depth upgrades, generated answers, raw content and images. The worker stores only result URLs in a one-day cache. Test responses cover paid and exhausted plans, budget caps, invalid keys, redirects, failed calls and repeated queries. [Search API](https://docs.tavily.com/documentation/api-reference/endpoint/search), [Usage API](https://docs.tavily.com/documentation/api-reference/endpoint/usage), [Tavily allowance](https://help.tavily.com/articles/8298987937-billing-credits-usage-limits), [Cache permissions](https://help.tavily.com/articles/1612400809-storing-caching-retaining-output)

A Tavily query can use only name terms grounded in the local candidate and a small vocabulary of research topics. Search responses supply leads. A result needs the existing exact-URL approval for retrieval, with the exception of the already permitted fixed GitHub repository metadata route. Evidence comes from Scout's bounded retrieval. URL-first research happens before search, and GitHub search remains available when Tavily cannot supply a usable destination. Both credentialed Tavily and public HTTPS requests use fixed TLS destinations, reject redirects and bound call time and response size. Tavily receives the API key through a private subprocess pipe. Codex never receives the key.

## Recorded pilot

The first pilot ran on this Linux development host with the existing ChatGPT subscription. It used independently authored descriptions about real products, public API metadata, and selected upstream project documents. The intake test exercised the private aiogram dispatcher with simulated incoming and outgoing API calls. The live bot serves the same review views. No source post or private chat data was used. The source and usage results below apply to this run only.

| Measure | Observed |
| --- | ---: |
| Candidates received | 20 |
| Completed editorial evaluations | 19 |
| Accepted for editorial review or investigation | 14 |
| Discarded by editorial AI | 5 |
| Filtered by explicit preprocessing control | 1 |
| Recommended by editorial AI for investigation | 7 |
| Passed investigation score thresholds | 6 |
| Partial investigation reports | 6 |
| Claims left unverified | 11 |
| Retrieved evidence documents recorded | 10 |
| Editorial calls / evidence-analysis calls attempted | 4 / 1 |
| Reported editorial input / output tokens | 44,589 / 2,831 |
| Reported evidence-analysis tokens | Unavailable on the failed call |
| Tavily requests / credits | 0 / 0 |
| Time through editorial drain / complete run | 108 s / 154 s |
| Peak resident size reported by the timed launcher | 165 MiB |

The evidence-analysis call returned a provider usage limit. Scout persisted the hold, recorded partial reports and left claims unresolved. The pilot produced no decisive evidence citations, so live research accuracy, citation relevance and practical usefulness are still unscored. The peak memory figure comes from the development-host command and is a process-level measurement. It does not measure the concurrent VPS workload.

| Pilot | Private bot candidate | Scout action | Investigation |
| --- | ---: | --- | --- |
| P01 llama.cpp grammar | 1 | Review | — |
| P02 Presidio | 2 | Investigate | #1 partial |
| P03 MarkItDown | 3 | Investigate | #2 partial |
| P04 Silero VAD | 4 | Review | — |
| P05 Chroma | 5 | Review | — |
| P06 SafeTensors | 6 | Review | — |
| P07 Transformers.js | 7 | Review | — |
| P08 Faiss | 8 | Investigate | #3 partial |
| P09 Sentence Transformers | 9 | Investigate | #4 partial |
| P10 LLMLingua | 10 | Investigate | #5 partial |
| P11 OpenHands cloud claim | 11 | Investigate recommendation, below threshold | — |
| P12 Open WebUI license | 12 | Investigate | #6 partial |
| P13 Instructor | 13 | Review | — |
| P14 llama.cpp hosted-cost claim | 14 | Review | — |
| P15 PyTorch audio update | 15 | Discard | — |
| P16 ONNX Runtime activity | 16 | Discard | — |
| P17 token counting reminder | 17 | Discard | — |
| P18 LlamaIndex promotion | 18 | Discard | — |
| P19 repeated Markdown tip | 19 | Discard | — |
| P20 preprocessing control | 20 | Filtered | — |

Two cases are worth checking in human review. The editorial model flagged the OpenHands cloud claim but its usefulness score of 57 kept it below the threshold of 70. It put the unsupported llama.cpp hosted-cost claim in review with usefulness 52. The investigation gate can therefore skip claims worth challenging when the pitch itself scores poorly. A useful next experiment is a human-labeled rule for routing specific misleading claims to verification. The results do not justify changing production thresholds yet.

## Independent labels and reproduction

The blank [operator review sheet](../fixtures/phase42-human-review.csv) is separate from model input. If you want a blind comparison, label a fresh copy of the candidate cases before reading their recommendations. Use `accept` or `reject` in `editorial_accept`, `yes` or `no` in `needs_investigation`, and optionally ordered claim verdicts such as `supported|contradicted|skip`. Use 1–5 for practical usefulness and evidence relevance. Blank cells are left unscored. The script generates confusion counts only when human labels exist. Its claim comparison uses the candidate's claim order and records missing analysis separately. See the bot's `/candidate` detail for single-case feedback.

```sh
uv run --no-project python scripts/phase42_pilot.py --data-dir /path/to/private-pilot --output /path/to/private-pilot/results.json
uv run --no-project python scripts/phase42_pilot.py --score /path/to/private-pilot/results.json --labels fixtures/phase42-human-review.csv
uv run --no-project python -m unittest discover -s tests -q
```

The pilot runner requires a database with idle queues, uses a temporary exclusion literal for P20, and restores the prior configuration. Use a fresh data directory for repeat measurements. The local pilot data on this host remains available in the private bot. When the subscription permits further research, the six partial reports can be reopened with **Investigate deeper** or `/investigate deeper JOB_ID`. A result set using Tavily requires a key and a confirmed free plan before any search goes out.
