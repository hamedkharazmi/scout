# Native Codex search

Native Codex is Scout's primary general-purpose discovery provider. The worker still starts with candidate and operator-approved URLs. A discovery call is useful when the investigation needs a source it does not already have. Cached is the default. Live is available explicitly. Tavily stays disabled unless selected and no Tavily credential is needed. [Official Codex web search](https://learn.chatgpt.com/docs/web-search)

## Install and verify

Install Codex CLI 0.177.0 and its bundled `codex-code-mode-host` with the package for the matching Linux architecture. Use bubblewrap on Linux or WSL. Scout resolves the native CLI through the npm package layout or the installed native binary and finds its companion in the same directory. A standalone installation must include both. `SCOUT_CODEX_BIN` can select the trusted local executable. Startup checks the two executables, the CLI version and ChatGPT sign-in. The following capability command uses one subscription-backed call against a fixed public query and requires a completed native search event with usable results.

```sh
uv run --no-project scout research native-search-check
uv run --no-project scout research native-search-check --native-search-mode live
uv run --no-project scout research worker --analysis codex --once
uv run --no-project scout research worker --analysis codex --native-search-mode live --once
```

Use `--search off` for Codex analysis of supplied evidence only. Use `--search github` to select the separate scoped repository search. A missing companion or failed hosted call produces a specific error. A zero process exit code cannot qualify search. The historical probe mounted only the CLI and missed the companion. A repeat with just the additional read-only mount produced completed cached and live events from the same sandbox and login. [Codex CLI release](https://github.com/openai/codex/releases/tag/rust-v0.177.0), [Isolation diagnosis](https://github.com/openai/codex/issues/41145)

## Profiles and review policy

Both profiles retain the isolated filesystem, read-only credential mount, empty inherited environment, disabled command networking and disabled shell, MCP, plugins and unrelated tools. Editorial batching and structured evidence analysis keep web search disabled and reject tool events. The research discovery profile accepts only matched, completed native search actions. Scout records its structured URL entries and ignores snippets, model prose, unsafe URLs and non-search actions. It allows at most one discovery invocation per investigation, bounded by the search, AI, token, and time budgets. If Codex reports an account limit, Scout records the partial result and stops claiming more AI research jobs until the hold expires.

The hosted search query contains only bounded terms derived from independently authored candidate identities and a fixed topic suffix. It receives no privately fetched passages. The command network sandbox does not govern the hosted search service. Returned URLs are leads. Exact reviewed documents, explicit operator URL approvals, and scoped GitHub repository metadata can be fetched in a separate process. GitHub metadata discovered from a repository page is scoped to the candidate's known identity. Scout preserves destination DNS checks, public IP pinning, TLS validation, redirect refusal and response bounds. Other URLs remain pending review, even if the host is generally allowlisted.

Only independently retrieved documents get evidence IDs and numbered passages. Tool-free analysis uses those IDs. Invalid references cannot produce decisive verdicts. A restart uses persisted search leads and usage records. The authorized private bot lists the number of completed native search events separately from attempted calls. Third-party Telegram posts stay excluded. [Telegram content terms](https://telegram.org/tos/content-licensing)

## Measured discovery and analysis

Comparable single runs on the development host used three independently authored claims about [the Faster Whisper repository](https://github.com/SYSTRAN/faster-whisper). The cached and live runs started without a URL. The baseline was given the canonical GitHub repository API URL. Each qualified run separately retrieved the same upstream metadata. It supported MIT, contradicted Apache 2.0, and kept a universal transcription speed claim unverified. Both decisive verdicts referenced stored passages.

| Run | AI calls | Completed search events | Retrieved pages | Reported input / output tokens | Cached input tokens | Wall time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Cached discovery then analysis | 2 | 1 | 1 | 39,118 / 600 | 0 | 42.083 s |
| Live discovery then analysis | 2 | 1 | 1 | 37,013 / 621 | 21,248 | 41.334 s |
| Supplied URL and analysis | 1 | 0 | 1 | 10,674 / 490 | 0 | 24.906 s |

An earlier cached run found several similarly named repository leads and exhausted its page budget without reaching the intended publisher. Scout now uses the explicit repository identity when the candidate supplies it. Both qualified discovery runs still returned other leads requiring approval. URL-first saved one AI call in this comparison. The measurements neither estimate subscription quota consumed by each turn nor establish a reliable latency ordering between modes. No guaranteed subscription savings were observed. A passing tool event only establishes that discovery ran. Research quality depends on separately retrieved sources and the verdicts those sources support.

## Pilot follow-up

Scout preserved the 20 original drafts, the 19 editorial results, the preprocessing outcome, and all six original partial reports. It resumed the six selected investigations as follow-ups. Of the 11 original claims, five were supported, one was contradicted, and five remained unverified. Across the follow-ups, including two additional Presidio runs, Codex made 10 calls and reported 123,308 input and 4,921 output tokens. One native search completed. Every decisive citation resolved to a stored evidence document. The case IDs are visible through the existing private bot. The controlled tests exercise missing binaries, failed and malformed search events, adversarial results, unexpected tools, provider holds, authorization, and restart. Run them with `uv run --no-project python -m unittest discover -s tests -q`.

| Candidate | Initial report | Follow-up | Outcome for original claims |
| --- | ---: | ---: | --- |
| P02 Presidio | 1 | 14 | Detection and anonymization components supported. Complete coverage of company identifiers unverified. |
| P03 MarkItDown | 2 | 8 | Format conversion supported. Exact spreadsheet fidelity unverified. |
| P08 Faiss | 3 | 9 | Dense vector similarity search supported. Universal recall unverified. |
| P09 Sentence Transformers | 4 | 10 | Reranker support verified. Laptop latency unverified. |
| P10 LLMLingua | 5 | 11 | Prompt compression supported. Universal quality preservation unverified. |
| P12 Open WebUI | 6 | 12 | Unrestricted branding removal contradicted by the published license. |

Presidio's original URLs were stale after a project migration. The intermediate reports remain available as #7 and #13. The final follow-up used the reviewed canonical project source while redirect refusal remained in force. These are document-based assessments. Hands-on claims still need testing. Human reference labels and review remain independent of the model results. [Phase 4.2 pilot](phase42-pilot.md), [Presidio project source](https://github.com/data-privacy-stack/presidio), [Open WebUI license](https://github.com/open-webui/open-webui/blob/main/LICENSE)
