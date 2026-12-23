# Data flow

Where page text, titles, questions, answers, user identities and tokens travel and rest. Every row comes from the code; the file is named so you can check it.

Words: **the service** is the KB service (`kb-service/src/kb`). **The data folder** is `KB_DATA_DIR` (default `/tmp/kb-service`; local disk on Databricks Apps, lost on restart). **The volume** is the Unity Catalog volume `KB_ASSET_VOLUME`.

## The path of one question

1. A caller (an agent, or a person at the console) sends a question and a user identity. Agents sign the request; people come through the platform login.
2. The service builds a search from the question and sends it to Atlassian under the user's token (`confluence_connector.py`, `intelgraph_fetch.py`). `KB_SHARED_READ=1` (one stored key reading for everyone) is refused whenever per-person access is in force, so a deployed app never reads under anything but the person's own token; it exists for local open mode only (`shared_read.py`). With a graph, it first picks page ids from the local graph file, then fetches those pages live. The same graph lookup also returns code, commits, pull requests and ticket titles that match the question. They join the fetched pages as short passages (`intelgraph_fetch.py`, `local_graph`): up to 3 code passages (up to 60 lines of the file or function), 3 commit or pull request passages (kind, repository, subject, date, author, state, ticket keys, file names) and 2 ticket passages (key, title, type, status). They are scanned like pages. Items that score below a relevance floor (0.4) are not used as passages. Per person (always on a deployed app; locally with `KB_PERSON_ACCESS=1`) this lookup, the page ids picked by meaning and the live searches run under the asking person's own rule (`web_map.RULE`, set by the console and `/api/read`): their spaces, Jira projects and code-host repositories, bounded by what the admin opened. Page ids outside their spaces are never fetched; a page title from the map is shown only when their live fetch returned that page. A node with no acl (a shared `module:` placeholder) is never shown under a per-person list.
   Live searches at question time, nothing stored (`intelgraph_fetch.py`, `graph_first`): (a) with `KB_LLM`, one model call writes up to 3 short keyword searches, each run against the same live page search (3 pages each) and fused by rank with the request's own; (b) a ticket text search under the person's own Atlassian token (`confluence_connector.py`, `search_tickets`; only when that person's stored sign-in includes `search:jira:agent-interface`; a sign-in made before the KB asked for Jira says "sign in again to include Jira" in the response field `live` and makes no call; never the shared key); (c) a `git grep` of each local checkout the map points at (`intelgraph/query.py`, `grep`; a repository mapped through the API is not searched yet, and `live` says so). Ticket text and matching code lines are used only to find map ids; the lookup then weighs those ids like text matches. The ids, scores and matched words travel beside the sealed context, never in it.
3. Fetched pages (and the graph passages above) stay in the memory of the service. Each page is scanned: malware, exploit shapes, secrets, injection phrases (`agent_kb_layer.py`). Failed pages are withheld. Possible secrets are masked.
4. The request is analysed into a subject, a topic and a kind (`question.py`). The rules run in the service with no model. Only when `KB_LLM` is set, one short model call may refine the result (see the table below). Pages that are not about the named subject are then set aside before ranking, and one page may supply at most 3 of the passages (`agent_kb_layer.py`). Passages are cut, embedded and ranked in the service (`local_models.py`, `reranking.py`). By default this runs on the service's own CPU. With `KB_RERANKER=llm:<endpoint>`, a hosted model scores the shortlist instead. For a development or locating request whose only evidence is graph passages, ranking stays on the local model.
5. The result goes back to the caller: the cleared passages with titles and URLs, sealed with an HMAC. The request's subject, topic and kind are inside the sealed context. Beside the seal, and not covered by it, `/api/read` returns `related` (matching code, commits and pull requests, tickets: label, repository, file, line, kind, date, author, ticket keys, file names, key, status, type, the reason it matched, and an https link if there is one) and, for a development request, `touches` (counts and a few file and feature names) and `owners` (up to 5 people recorded on the matching files); for a vague request it may also return `clarify` (a question and up to 5 choices). These lists are built by code from the graph under the same visibility rule, never by a model, and only when a graph file exists. The service calls no model in this step, except for question analysis and agentic search (below).
6. Later the caller sends its answer to `/api/guard`. The guard may call a model to judge each sentence.
7. In the console, the service also writes the answer itself (`web_console.py`, `generation.py`).

## What is sent to a model

A model is called only when you configure one. `KB_LLM=databricks:<endpoint>` uses Databricks Model Serving through the SDK, inside the workspace. Any other `KB_LLM` value, or none with an answer wanted, uses Ollama at `KB_OLLAMA_URL` (default `http://127.0.0.1:11434`). The code accepts any URL there and does not check where it points. Set it to a remote host and the text leaves your environment.

| Caller | Sent to the model | Condition |
|---|---|---|
| Question analysis, `question.py` | The request as typed (spelling corrected against words on the fetched pages), cut to its first 600 characters, with a fixed instruction asking for a subject, topic and kind as JSON. No page text. Maximum 80 reply tokens. If the request names no subject and an earlier request was sent with it (`previous`), that earlier request goes in a second call the same way. | `KB_LLM` set, on every read of an agent whose profile retrieves pages. Not sent when the request carries a `(subject: ...)` choice. Not repeated on agentic retries. Any failure or malformed reply keeps the rules' result. The model cannot add a subject the request does not say, and it cannot call a request vague. |
| Re-ranker, `llm_rerank.py` | The question, and for each shortlisted passage its page title and the first 1,200 characters. About 40 passages, up to 60 more with `KB_GRAPH_LEAD`. When the request names a subject, also its subject and topic words. | `KB_RERANKER=llm:<endpoint>`. Always a Databricks endpoint. On any failure the local model is used. |
| Answer, `generation.py` | The question and every cleared source in full: label, page title, passage text (a graph passage is the code lines, commit text or ticket text described above). Page-made `[S1]` marks are stripped from what the model reads. | Console with `KB_LLM` set. Agents write their own answers with their own models; the service does not see those. |
| Guard judge, `grounding.py` | For each sentence that passes the first checks: the cited source's full text and the sentence. When the request names a subject, also the request, and the reply is two words (maximum 10 tokens). Up to 4 sentences are judged at once. | `/api/guard` and the console, when a model is set. Without one the guard fails and `/api/guard` answers 503. |
| Model-written searches, `agentic.py` (`searches`) | The request, with a fixed instruction asking for up to 3 keyword searches. Reply capped at 60 tokens; 20 s timeout, then none. | Every read when `KB_LLM` is set |
| Agentic search, `agentic.py` | The question, up to 30 titles of pages already seen, and the earlier queries. The reply is a search query of at most 12 words. | Opt-in only: the console checkbox "Retry search on thin evidence", or `agentic: true` from an agent. Needs `KB_LLM`, and a first read refused for thin evidence. Up to `KB_AGENTIC_PASSES` extra rounds (default 2, never more than 2). Not retried for a development or locating request when the graph already supplied matching items. |
| Docs from code, `docs_from_code.py` | Source code (up to 24,000 characters per run) and page statements. | Only when you run that command. Not part of a question. |

The query text sent to Atlassian is built from the question's words. Nothing else of the request goes there.

Model files for the local embedder and re-ranker are downloaded once from the public internet at first use (`local_models.py`), unless they are already in `KB_MODEL_CACHE` or on the volume. No content is sent in that download.

## Where things rest

| Data item | Where it rests | Where it travels | Retention |
|---|---|---|---|
| Page text, live read | Service memory for the request (`agent_kb_layer.py`) | Atlassian to the service; the cleared passages to the caller; to a model as in the table above | Gone when the request ends |
| Page text, scan cache | Service memory, keyed by the SHA-256 of the content: the verdict and a masked copy (`agent_kb_layer.py`, `_scanned`) | Stays in the process | 24 hours per entry, or until restart. There is no size cap |
| The map (graph) | `<data>/graph.db`, SQLite, copied from the volume (`service.py`, `assets.py`). Map only: ids, titles, space names and links, file paths and symbol names, authors, dates, status, edges, title and name vectors, feature cards made from those. No page body, ticket description, commit/PR/review/chat body or code comment, and no passage vectors (`intelgraph/store.py`, `map_form`; refused on Databricks). A local graph may opt in to bodies (`INTELGRAPH_STORE_CONTENT=1`). `/api/health` `graph_stores_content` says which | Volume to the data folder; served by the map as titles and structure | Until the next build replaces the file. Copies in `<volume>/history/` from before map only hold bodies until deleted |
| Authors of pages | The graph, as a Confluence author name or id on each page node (`intelgraph/confluence.py`, `created_by`) | Same as the graph | Same as the graph |
| Reviewer verdicts, drafts | `<data>/graph.state.db` beside the graph (`intelgraph/store.py`), written by intelgraph, not by the service | Local only | Kept across rebuilds on purpose |
| Passage vectors | Local runs only: `<data>/vectors.db` (`local_models.py`), keyed by the SHA-256 of the passage text, plus which page each came from. Never on Databricks: the app neither pulls nor writes it and the pre-embed job is not deployed (`local_models._vector_db`, `service.py`) | Local only | Until the file is replaced. Vectors can be inverted to approximate text, so treat the file as page content |
| Passage vectors, memory cache | Service memory, up to 20,000 vectors. Not for code lines or pages only a model-written search found: those are embedded and scanned without any cache | Stays in the process | Until restart |
| Questions | Service memory while answered. In the audit log only as a length (console), inside a model-written search query (agentic), or as the subject words of a refusal reason (`no page read is about "<subject>"`). Never stored whole, unless the memory store is in use | To Atlassian as search words; to a model as above | Audit log: forever |
| Answers | Not stored by the service. The console returns them to the browser. The audit log keeps only counts of supported and removed sentences | To the caller or browser | Audit log: counts only |
| User identity | The platform header, read per request. The audit log keeps the first 16 hex characters of its SHA-256 as `caller` or `user_hash` (`service.py`, `web_console.py`). The memory store keeps a hash of agent and user. Token file names are a SHA-256 prefix | Header from the Apps proxy | Hash: forever in the audit log |
| User token, signed API | `<data>/tokens/<hash>.json`, mode 0600, folder 0700. Written when the agent sends `atlassian_token`; removed when the last request for that user ends (`service.py`, `hold_token`) | Agent to service over TLS; service to Atlassian | One request. A crash can leave a file behind |
| User token, console | `<data>/console-tokens/<hash>.json`, 0600, with the OAuth client registration and a refresh token (`web_console.py`) | Atlassian sign-in redirect to `/console/callback` | Until the user signs out. Not time limited by this code |
| Admin source tokens | `<data>/settings/secrets.json` (0600), or a Databricks secret scope when `KB_SOURCES_SCOPE` is set (`settings_store.py`). Config in `sources.json` beside it | Admin's browser to the service; to the build child process by environment only | Until disconnected |
| Token owner lookup | Service memory: a hash of the access token, with the owner's email and account id in lower case (`shared_read.py`, `OWNERS`) | Stays in the process | 5 minutes per entry, or until restart |
| Accepted signed requests | `<data>/seen.db`: the timestamp and signature of each accepted request (`service.py`). No question, user or key | Local | Pruned once older than the 300 s window. The file survives a restart that keeps the disk |
| Signing and context keys | Environment variables of the app (`KB_SIGNING_KEY`, `KB_AGENT_KEYS`, `KB_CONTEXT_KEY`), on Databricks from secrets | Never sent anywhere; never logged | Until changed |
| Memory store (episodes, facts) | Optional: `MemoryStore` in `memory.py`. In memory by default. A file only if a path is given. The service does not create one. It holds clear question and answer text, owned by a hash of agent and user | Local | Episodes expire when you call `purge_episodes`; facts last until their page changes or `forget` |
| Audit log | `<data>/audit-<date>.jsonl`, or Lakebase when `LAKEBASE_HOST` is set (`service.py`, `audit_log.py`). A copy goes to `<volume>/audit/` every 5 minutes (`service.py`, `_refresh_once`) | To the volume | Never deleted by the service |
| Console feedback | Audit log: verdict, comment (clear text, up to 500 characters), page titles shown, caller hash, answer id | To the volume with the log | Never deleted |
| Console open-answer list | Service memory: answer id, caller hash, titles. Up to 1,000 | Stays in the process | Until restart |
| Models | `<data>/models` (copied from the volume or downloaded) | Hugging Face, or the volume | Until deleted |

## Audit log fields

All events carry the entry number, a timestamp, the previous hash and the entry hash. The event body is below. Identities are hashed (16 hex characters of a SHA-256) wherever the code hashes them. Hashed identities can still be matched by anyone who has the clear identity.

| Event | Fields |
|---|---|
| `kb_service_call` (refused) | path, caller hash, reason, agent name if known |
| `kb_layer_read` | agent, user hash, `shared_read: true` only when the stored shared key read the pages (never the key, email or site), status, page count, ids of attached, withheld and masked pages, titles of returned sources (now also the titles of code, commit and ticket passages, such as a commit subject or a ticket key and title), refusal reason, agentic search query (model-written text), titles set aside |
| `kb_layer_guard` | agent, status, counts of claims and removed claims, refusal reason |
| `kb_agentic` | agent, query count, the model-written queries, outcomes |
| Scan events (`security_validation.py`) | artifact id (`confluence-<page id>`), file name, source, verdict, findings. Findings are the scan's detail strings |
| `scan_reused` | artifact id, content SHA-256, verdict |
| `kb_console_ask` | caller hash, question length, answer id |
| `kb_console_feedback` | caller hash, answer id, verdict, comment, source titles |
| `kb_settings_*` | caller hash, source name, decision, token-changed flag. Never a value |
| `kb_service_rate_limit`, `kb_service_context` | agent, path, reason, scope, user hash |

Not in the log: page text, answers, questions in clear (apart from the subject words quoted in a refusal reason), tokens, keys, clear identities. The `related` lists and clarifying choices are not logged.

## What leaves the workspace

| To | What | When |
|---|---|---|
| Atlassian (`mcp.atlassian.com`, and the site API for build and Settings tests) | Search words, page ids, the user's token | Every read that is not served from the demo file |
| GitHub (`GITHUB_API_URL`, default `api.github.com`) | Repository reads for graph builds and the Settings test | Admin builds |
| Databricks Model Serving | As in the model table | `KB_LLM=databricks:...` or `KB_RERANKER=llm:...`. Stays inside the workspace |
| Ollama at `KB_OLLAMA_URL` | As in the model table | Any other `KB_LLM`. Inside or outside depends on the address you set |
| Atlassian (`https://api.atlassian.com/me`) | The user's access token as a bearer header, to ask whose token it is (`shared_read.py`, `token_owner`) | Each `/api/read` that carries an `atlassian_token`, unless the answer is cached. Not yet tried against real Atlassian |
| Hugging Face | Requests for model files | First use without cached models |
| The graph server (`INTELGRAPH_URL`) | The question, and a bearer token (`INTELGRAPH_TOKEN`) | Only if you set that variable |

Nothing in the service sends analytics or crash reports.

## Purge procedure

Use this to remove one page's or one user's data from the stores the service owns. The command is `kb-service/src/kb/purge.py`.

```sh
cd kb-service
PYTHONPATH=src:../intelgraph/src python -m kb.purge --data "$KB_DATA_DIR" --page 12345          # dry run
PYTHONPATH=src:../intelgraph/src python -m kb.purge --data "$KB_DATA_DIR" --page 12345 --apply
PYTHONPATH=src:../intelgraph/src python -m kb.purge --data "$KB_DATA_DIR" --user '<identity as the service sees it>' --apply
```

Options: `--graph`, `--vectors` and `--memory` name files outside their default place. Without `--apply` nothing is changed.

| Option | Removes |
|---|---|
| `--page <id>` | The page's passage-to-page rows and the vectors no other page uses (`vectors.db`). The graph node `conf:<id>` and its edges, through intelgraph's `Store`, then a merge of the search index and a `VACUUM` so the old words do not stay in free pages. If intelgraph cannot be imported, it prints the exact command to run. |
| `--user <identity>` | The user's token files in `tokens/` and `console-tokens/`. With `--memory`, the user's episodes and facts for every agent. It never prints the identity, only a hash prefix. |

What it cannot reach, and says so each time:

- **The audit log.** It is hash-chained. Editing a line breaks every later line, so it is never edited. A reviewer should know what it holds: hashed identities, page titles that were returned, page ids, model-written search queries, and feedback comments in clear text. It holds no page text and no clear identity. If a title or comment must go, that is a decision about the whole log (for example, archive it and start a new chain), not a purge.
- **Copies outside the data folder.** The volume's `graph.db` is copied back on the next refresh (it holds the page's title and links, no body). Purge there, or rebuild from a source that no longer has the page. The build job works in a temporary folder.
- **Vectors made while answering.** They are keyed by text hash only, so they cannot be tied to a page.
- **Feature cards and stub nodes** in the graph that mention the page.
- **Memory by page.** Memory is keyed by title and URL, not page id. Purge by user.
- **Process memory.** The scan cache, rate counters and open feedback ids are cleared by a restart.
- **The user's identity in the graph.** The graph holds Confluence author names, not the Databricks identity. Those come from the source.
