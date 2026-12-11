# Editorial memory and profile review

Scout keeps owner-supplied published posts and typed operator feedback in its existing private SQLite database. Memory supplies small editorial comparisons alongside each independent candidate. Published examples and approvals are editorial signals. Investigation verdicts still require the existing independent evidence and passage IDs. Audience engagement is kept in a separate table and omitted from matching, editorial prompts, and profile proposals.

## Import an owner-supplied X archive

X provides a downloadable account snapshot. Extract only the appropriate posts from your own archive and prepare UTF-8 JSON in the following normalized format. Scout takes a local file and requires explicit ownership and permission for editorial processing. It makes no X requests. [X archive instructions](https://help.x.com/en/managing-your-account/how-to-download-your-x-archive)

```json
{
  "format": "scout-x-v1",
  "account": "@The_MissAI",
  "collected_at": "<ISO 8601 collection timestamp with timezone>",
  "posts": [
    {
      "id": "<original decimal post ID as a string>",
      "text": "<original post text>",
      "published_at": "<ISO 8601 publication timestamp with timezone>",
      "conversation_id": "<root post ID as a string, when known>",
      "reply_to_id": "<parent post ID as a string, when applicable>",
      "links": ["<associated HTTP or HTTPS URL>"],
      "categories": ["workflow", "آموزش"],
      "benefits": ["<editorially reviewed practical benefit>"],
      "entities": ["<canonical product or entity name>"],
      "metrics": {"likes": 0, "replies": 0, "reposts": 0}
    }
  ]
}
```

Only `id`, `text`, and `published_at` are required for each post. An optional `url` must match the account and post ID. Scout derives the canonical X URL when it is omitted. Omit unknown optional fields rather than substituting placeholder data. A row-level `collected_at` overrides the import-level timestamp. Supply it whenever `metrics` is present. Supported metrics are likes, replies, reposts, quotes, views and bookmarks. Published times and collection times are normalized to UTC. The importer accepts a 32 MB UTF-8 JSON file with up to 50,000 entries. Use the normalized JSON above for archive data rather than supplying the whole X ZIP, JavaScript wrappers, private messages or other accounts' text.

```sh
uv run --no-project scout ai memory import-x /private/path/missai.json --owned
uv run --no-project scout ai memory status
```

Each post retains its original text and canonical URL, thread relations, metadata and import provenance. Threads use the explicit conversation ID when provided and otherwise follow included parent links. Continuations and associated links are retained under the root example. A missing root postpones indexing that thread until the root arrives. Link-only content stays attached as metadata. Reimporting the same file produces no extra posts, examples or engagement snapshots. Later collection timestamps record separate snapshots. An import can enrich metadata, and conflicting original text, publication time or thread relationships reject the transaction.

## Retrieval and novelty

The worker uses SQLite FTS5 and indexed normalized URL, entity and exact content matches. Persian normalization handles Arabic forms of kâf and yeh, digits, diacritics, and joiners. English and Persian category names map to the same vocabulary. Shared canonical entities help across languages. Category matches are broad and may require closer review. When SQLite lacks FTS5, indexed URL, entity and exact content matching continues to work. [SQLite FTS5](https://www.sqlite.org/fts5.html)

A candidate can receive a mixture of related approved or published examples and contrasting feedback. The current default permits four examples per candidate, with a conservative UTF-8 prompt budget of 560 bytes per candidate and 2,200 bytes per batch. UTF-8 bytes are a token-budget proxy. The vendor reports actual tokens after the call. Worker batching and usage gates still apply. Memory is queried locally and put inside the existing per-item prompt data. There is no extra model call.

```sh
uv run --no-project scout ai memory configure --example-limit 4 --item-budget 560 --batch-budget 2200
```

Use zero for any of the three limits to run without memory. Scout requires a minimum relevance score before including an excerpt. Exact normalized content, a shared specific resource, or corroborating matches on a named tool, a distinctive phrase, or a task and its constraints carry the score. Broad categories and FTS rank order eligible examples. Generic terms and landing pages carry little weight. Excerpts start near the matched subject when possible. Each positive or negative example must qualify individually, so a packet can be empty.

The prior-coverage field describes the match, such as the same resource or a previously covered tool. When only the tool identity is established, Scout can send coverage without a historical excerpt. Evaluate novelty from the substance of the candidate's proposed change. Bilingual task and constraint aliases complement the existing Persian normalization and English/Persian categories. Names outside those aliases still match by identity, URL, or distinctive words. Scout strips URLs from excerpts, excludes the candidate's own prior review, and keeps engagement and written notes local.

## Review and learn

Candidate and investigation views in the authorized private bot have immediate controls for **Approve**, **Reject**, **Needs more research**, **Already known**, **Not interesting**, **Misleading claim**, and **Hands on**. Use `/candidate_feedback JOB_ID ACTION [TEXT]` or `/investigation_feedback JOB_ID ACTION [TEXT]` for an optional note or correction. Action keys are `approve`, `reject`, `needs_research`, `already_known`, `not_interesting`, `misleading`, and `hands_on`. Repeated clicks do not erase a written note. Scout keeps the history and uses the current typed decision as context. An unreviewed item has no decision. A misleading or familiar claim is stored distinctly from an editorial rejection.

After 25 new feedback entries, use **AI editorial → Editorial memory → Generate proposal** or the equivalent CLI. Configure a different threshold if needed. The deterministic analyzer groups feedback by subject and reviewer, using the latest decision in the window. It shows candidate rule additions, supporting decisions and optional notes, reasons, and possible side effects. It creates a pending proposal. A proposal captures the profile it was written against and requires explicit approval against that profile. Approval creates and activates an immutable version. Rollback changes the active version for future admissions. It preserves recorded versions, results, and feedback. Existing jobs remain on their assigned rule versions.

```sh
uv run --no-project scout ai memory propose
uv run --no-project scout ai memory proposal PROPOSAL_ID
uv run --no-project scout ai memory approve PROPOSAL_ID --confirm
uv run --no-project scout ai memory dismiss PROPOSAL_ID
uv run --no-project scout ai memory profiles
uv run --no-project scout ai memory rollback VERSION --confirm
```

Proposal generation uses no provider call. Creating a proposal consumes the current feedback window, and future proposals use subsequent entries. An explicit manual rule edit is still supported. Imported examples, engagement and individual feedback never activate a profile. Written Telegram notes remain in local review. Scout accepts the operator's typed control decision and keeps third-party Telegram posts outside the AI pipeline. [Telegram content terms](https://telegram.org/tos/content-licensing)

## Verification and batch measurements

Run `uv run --no-project python -m unittest discover -s tests -q`. Tests cover persistent import counts, reply cycles and incomplete roots, FTS5 normalization, cross-language categories, positive and negative retrieval, memory limits, typed corrections, profile acceptance and rollback, and prompt isolation. The live benchmark used the existing Codex subscription, independently authored synthetic inputs and synthetic feedback in a temporary database.

```sh
uv run --no-project python scripts/benchmark_editorial_memory.py --provider codex --sizes 5 10
```

| Batch | Memory | Provider calls | Input / output tokens | Local preparation | Wall time | Successful |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 5 | Off | 1 | 10,444 / 691 | 0.19 ms | 31.63 s | 5/5 |
| 5 | On | 1 | 10,997 / 763 | 6.93 ms | 33.56 s | 5/5 |
| 10 | Off | 1 | 10,677 / 1,238 | 0.23 ms | 34.76 s | 10/10 |
| 10 | On | 1 | 11,044 / 1,318 | 13.88 ms | 51.80 s | 10/10 |

Memory added 553 and 367 reported input tokens under the earlier ranking. Both memory runs supplied two examples per candidate. In the 5-item memory run, 8,832 reported input tokens were cached. The other runs reported zero cached input tokens. Provider latency varied across single runs.

The Phase 5.2 offline regression used the private 30-candidate calibration snapshot at its original batch size of 10. It retained all five previously audited direct examples, omitted all 19 unrelated examples and six adjacent examples, and returned five excerpts plus one coverage-only packet. Packed context fell from 4,735 to 919 UTF-8 bytes across the set. This replay compares retrieval only. It makes no new editorial accuracy or provider-token claim. To repeat it with the saved private snapshot, run `uv run --no-project python scripts/check_editorial_retrieval.py data/editorial-quality`.
