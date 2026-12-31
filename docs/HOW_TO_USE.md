# How to use kb-intelgraph

This guide has three parts, one per reader:

- **A. Try the local demo.** No accounts. Two minutes.
- **B. Admin: connect Confluence, Jira and GitHub on the Settings page and build the graph.**
- **C. Developer: call the agent API (`/api/read`, `/api/guard`).**

After them: other tasks (tests, command-line graph builds, Databricks deploy, documentation from code), troubleshooting, known limits and a map of the code. For the full design see [solution.html](solution.html).

Terms: a **graph** is a set of items (code, tickets, pages) joined by links, stored in one SQLite file. A **virtual environment** (`.venv`) is a private folder of Python packages. An **environment variable** is a named setting you set in your shell.

---

## A. Try the local demo

You need Python 3.12 (`python3.12` on your path, or set `PYTHON=...`) and Git. Nothing else.

```sh
./demo.sh
```

Then open:

| URL | What it is |
|---|---|
| http://127.0.0.1:8780/ | The question console |
| http://127.0.0.1:8780/map | The graph map (read-only) |
| http://127.0.0.1:8780/settings | The Settings page (you are signed in as `demo@local`, an admin) |

What the script does:

- The first run installs two virtual environments, `.venv/kb` (the service) and `.venv/graph` (the graph builder). There are two because the two halves pin different versions of the `mcp` package.
- It builds a graph from the fictional sample project `orbit-notify/`, its pages `eval/orbit/pages.json` and its tickets `eval/orbit/jira.json`, into `~/.kb-intelgraph-demo/graph.db` (change the folder with `KB_DATA_DIR`). Later runs reuse it.
- It sets `KB_DEMO_PAGES`, so the console reads the sample pages from that file instead of Confluence. No Confluence sign-in is needed, and the console shows a banner while this is on.
- It generates a fresh signing key on each start. No agent can call the signed API of the demo; see part C to run your own instance for that.
- It uses `KB_EMBEDDING_BACKEND=hash`, a built-in stand-in for meaning search, so no models are downloaded. Set `KB_EMBEDDING_BACKEND=local` before `./demo.sh` for the real embedding model (it downloads models once; `KB_MODEL_CACHE` sets where they go).
- `PORT=<n>` changes the port. Ctrl+C stops it.

**Get written answers.** Without a model the console finds and shows the evidence and says "no answer was written". Set a model:

```sh
KB_LLM=databricks:<serving endpoint> ./demo.sh   # needs Databricks sign-in on your machine (default SDK login)
KB_LLM=ollama ./demo.sh                          # a local Ollama; model qwen2.5:7b-instruct unless KB_LLM_MODEL says otherwise
```

Any non-empty `KB_LLM` that does not start with `databricks:` uses Ollama at `KB_OLLAMA_URL` (default `http://127.0.0.1:11434`).

**Use the console.** Type a question and press **Ask** (or Ctrl/Cmd+Enter). The reply comes first, like an assistant's: the checked answer in plain prose with numbered citations [1], [2] that open the cited page (or the section the map matched), and the cited pages listed under it. While it works, the status line shows the stage from the request's trace ("Looking in the map", "Read 28 pages", "Checking every citation"); the answer itself is not streamed, because every sentence is checked against its source before any of it is shown. If the pages do not answer, the reply says so, says what was looked at (how many pages and items, in which spaces; never titles of other pages) and how to narrow the question. Below the reply: the pages the graph picked, pages withheld by the security scans, pages set aside as outdated-looking, the evidence with its relevance, and the citation check with each removed sentence and the reason. Try the example questions it offers.

**Talk to it.** Questions in a row are a conversation. A follow-up such as "and what is its longest wait?" or "who does it page?" continues the earlier question: its product and the pages its answer cited carry over (those pages are read again live, in the same batch, under your own access). When the console asks you something back ("Which product do you mean?"), answer in words ("Orbit Notify", "the second one") or click a choice, and the original question goes on. A question that names another product starts a new topic. "Hi" or "what can you do?" gets a short reply without reading anything. The conversation is kept in the service's memory only, for you only: at most 8 turns, forgotten 30 minutes after your last question, when you sign out, or when you press **New conversation**. It holds your own words, the products and ids of the cited pages and the last question asked back, never page text or answers.

The answer takes the shape of the request (the page works out which kind it is; the answer's top line says so). A question the documentation answers is shown as above. A **development request** ("I want to add an upload feature to my orbit notify") leads with what already exists: the code, the commits and pull requests that match (newest first, each with its reason), and the tickets; then "What the documentation says" (the checked answer, or the plain line "No page about <subject> covers <topic>", which is a result and not an error); then "What a change would touch" (code that depends on the matching files, their files and features, a handful with the rest counted) and "Who has worked on it" (people recorded on those files). The label is **EXISTING WORK FOUND** when the code or its history matches even though no page does, and **NOTHING FOUND** when nothing matches anywhere. A **locating question** ("where is upload handled") lists files and functions first, then the checked answer only if a page about the subject exists, then recent changes. A **too vague** request ("tell me about upload", no product named) is not answered: the page asks "Which one do you mean?" with choices taken from the graph (repositories and features whose names or contents match; a page counts toward a feature, since a page carries no product name); clicking one asks again with `(subject: <name>)` added. With no candidate it asks "Which product, service or component is this about?". A request that reads fine as asked is answered even if it looks vague. Every list is built from the graph by code, never written by the model, and follows the same visibility rule as the map: on a deployed app a closed Jira or Confluence source shows no ticket, page or feature anywhere. The model writes only the checked answer, from pages about the subject.

**Use the map.** Drag a node to move it; it stays where you drop it (**Unfreeze** releases dropped nodes). Click a node for its links and buttons such as **Impact** and **Path to...**. **Graphs** (top bar) lists each repository; picking one opens that repository's own graph in its own window. Solid links were read from a source; dashed links are inferred. In the service's `/map` the write and review buttons are hidden.

**One repository.** `/map?repo=<name>` (or a repository's tab) shows only that repository: its code, the commits tied to its tickets, and the Jira issues that belong to its features. Fitting the view keeps nodes clear of the side panels. A commit is tied to a ticket by the ticket key in its commit message, so a repository with no git history shows no commits (the sample `orbit-notify` folder has none). Pull requests need a GitHub repository and `GITHUB_TOKEN` (set in the central config), so they are not part of the local demo.

**Serve your own graph instead.** `GRAPH=<path to a graph file> ./demo.sh` serves a read-only copy of that graph. It replaces any graph already in the demo data folder; use a fresh `KB_DATA_DIR`. Page text is then fetched from Confluence, so you need a Confluence sign-in (part B, "Confluence sign-in").

---

## B. Admin: connect sources and build the graph (Settings page)

The Settings page is at `<service url>/settings`.

**Who can use it.** Anyone who can open the service can open the page and see its state. Only identities listed in `KB_ADMINS` (comma-separated, not case-sensitive) can save, test, disconnect or build. If `KB_ADMINS` is empty, nobody can. Each change, test, build and each refused attempt is written to the audit log with a hash of the caller and the source name, never a value.

**What you connect.** The page has five steps.

| Step | Fields | What they mean |
|---|---|---|
| 1. Atlassian account | Site URL, Email, API token | One account for both Confluence and Jira. The URL must be `https://<site>.atlassian.net` (or a host the deployer allows with `KB_SOURCE_HOSTS`): no port, path or login in it. |
| 2. Confluence | Space keys | The spaces to read, comma-separated, for example `ORBIT, ENG`. Up to 20. |
| 3. Jira | JQL, Project keys | The JQL picks which issues to read, for example `project = ORB`. Project keys let the builder recognise ticket references such as `ORB-12` in commit messages and pages. Optional for Confluence-only setups. |
| 4. GitHub | Repositories (owner/name, branch, short name) and a token | Up to 20 repositories. They are read through the GitHub REST API and are never cloned. The short name labels the repository in the graph. |
| 5. Build | **Build graph now** | Builds the graph from what is saved. Needs at least one source. |

**Which token, with what access.**

- **Atlassian:** an API token (created under your Atlassian account's security settings) for a **read-only** account. The build uses it with your email for HTTP basic authentication and only sends GET requests. The account needs to see the Confluence spaces and the Jira projects you list. Jira must be active on the site; where it is not, the Jira test reports "not found at that site" (seen on a site without Jira: the API answered 404).
- **GitHub:** a token with read access to each listed repository. **Building needs a token even for public repositories**, because the build reads every file, commit and per-line author through the API, far past the unauthenticated rate limit. Test connection works without one.
- Do not use a token for an account that can write.

**Where tokens are stored.**

- Locally (the demo and any run without `KB_SOURCES_SCOPE`): `<KB_DATA_DIR>/settings/secrets.json`, a file readable only by you (mode 0600) in a folder that only you can open (0700). The source list is in `sources.json` next to it.
- On Databricks (`KB_SOURCES_SCOPE` set): in that secret scope, config under the key `sources-config` and tokens under `atlassian-api-token` and `github-token`.
- No route ever returns a token, whole or in part; the page only shows that one is set. A blank token field on save keeps the stored token. **Disconnect** deletes it. The build receives tokens only through its own process environment, never on a command line or in a file, and a failed build's message has every token value blanked.

**What Test connection checks.** Each test makes one read-only request to the real service, using only the stored settings, with a 10-second timeout and no redirects followed:

| Test | The request | Passes when |
|---|---|---|
| Confluence | Confluence Cloud REST v2, `GET /wiki/api/v2/spaces?keys=...` | The site accepts the email and token and every listed space key is found and visible. |
| Jira | Jira Cloud REST v3, `GET /rest/api/3/search/jql` for one issue | The site accepts the login and the JQL runs. |
| GitHub | `GET /repos/<owner>/<name>/branches/<branch>` for each repository | Every repository and branch is readable. Private repositories need the token. |

The result is a short sentence made from the status code (for example "Atlassian rejected the email or token"). It never contains a response body, URL or token. A pass means the build can read the same thing; it does not prove the account can read every page.

**Build the graph.** Press **Build graph now**.

- Locally it runs the graph builder in the background and replaces the live graph in one step when it succeeds. A failed build keeps the old graph and shows the last lines of its message.
- On Databricks it starts the job `kb-refresh` (graph build, then pre-embedding of changed pages). In a development target the job's schedule is paused, so only this button or `databricks bundle run kb_refresh` starts it.
- A build already running answers "a build is already running".
- The status strip shows the graph's node and edge counts and when the file last changed.

**Confluence sign-in (for people asking questions).** Answers are read from Confluence under each person's own access. Sign in once through the console itself: a sign-in saved earlier for the command-line demo (another redirect address) cannot be reused by the console and is dropped there, so the console asks again. The first time, the console shows **Sign in to Confluence**. A new tab opens; approve there, return to the console, and the question runs again. The sign-in is per person and lasts until Atlassian expires it; **Sign out of Confluence** deletes it. This is separate from the Atlassian API token above, which is only for building the graph.

**What is stored, and what each person sees.**

- The graph holds the map only: ids, titles, space names, links, file paths and symbol names, authors, dates, status, the links between items, and each page's own section headings. It never holds page, ticket, commit, review or chat text, or code. A deployed app refuses a graph that holds any.
- Page and ticket text is read live at question time, under the asking person's own token, and is kept in memory only for that question.
- Live searches run at question time and store nothing: the live page search (plus up to 3 model-written searches with `KB_MODEL_SEARCHES=1`; off by default, see `docs/DATA_FLOW.md` for the measured trade), a ticket text search when the person's sign-in includes Jira, and a code search of local checkouts.
- Each person sees only what their own Atlassian sign-in and their own code-host token can see, capped by what the admin opened on Settings. This applies on the map, in console answers and through the agent API. The sign-in asks for read-only Confluence and Jira scopes (read and search), nothing that writes.
- A person's spaces, projects and repositories are looked up once and reused for 5 minutes (process memory only). A right taken away in Atlassian or on the code host can still show for up to 5 minutes; signing out, or saving or removing a code token, clears it at once.
- Code: a person pastes their own code-host personal access token in the console. It decides which repositories they see. It is kept beside their Confluence sign-in file (mode 0600), never logged or sent back, and can be removed.

---

## C. Developer: call the agent API

Three routes serve agents. All need a caller the service recognises and a signed request. One `/api/read` is meant to be enough: it returns the evidence, the related code, changes and tickets, a question back for a vague request, or a refusal with the reason. `/api/guard` is optional, to check your own model's answer.

| Route | What it does |
|---|---|
| `POST /api/read` | Returns the cleared sources `S1..Sn` for a question, or a refusal with the reason, plus `context_sig`. |
| `POST /api/guard` | Checks your model's answer against that same context and removes unsupported sentences. |
| `GET /api/health` | Status: scanner in use, embedding backend, whether the graph and vectors exist, number of agents, whether a model is set, and `requests` (counts by outcome, model failures, p50/p95 latency of this process since it started). No login check, no names. |
| `GET /api/metrics` | Prometheus text: requests by route and outcome, model calls and failures, live calls, pages read, a latency histogram. For an admin (`KB_ADMINS`) or a signed agent request with an empty body. |

**Who may call.** On Databricks the platform authenticates the caller and forwards its identity. The service maps that identity to an agent name through `KB_AGENT_PRINCIPALS` (a JSON object, service principal to agent name). Unmapped callers are refused before any work. What the agent may read is then decided by the zero-trust policy file (`kb-service/data/zerotrust_policy.json`, default deny). Give the agent's service principal `CAN USE` on the app.

**Sign each request.** Three headers:

| Header | Value |
|---|---|
| `X-KB-Timestamp` | Unix seconds. Accepted within 300 seconds of the service's clock. |
| `X-KB-Signature` | Hex HMAC-SHA256, with your signing key (the shared `KB_SIGNING_KEY`, or your own key when the operator listed you in `KB_AGENT_KEYS`), over `"<ts>.<body>"`, or over `"<ts>.<nonce>.<body>"` when you send a nonce. |
| `X-KB-Nonce` (optional) | A fresh random value per attempt, 8 to 64 characters of `A-Z a-z 0-9 _ -`. |
| `X-Request-Id` (optional, not signed) | Your own id for the request, 1 to 64 characters of `A-Z a-z 0-9 . _ : -`. The service always returns its own id (unique per request) and writes yours beside it in its log line as `client_request_id`; anything else is ignored. |

A signed request is accepted once. The timestamp has one-second resolution, so a retry with the same body in the same second is refused as a replay. Send a new nonce on every attempt. Any refusal for identity, signature, age or replay is a 403 with one message.

```python
import hashlib, hmac, json, secrets, time
import httpx

key = b"<shared signing key>"                       # from your secret store, never in code
body = json.dumps({
    "user": "<the person you act for>",
    "question": "<the request, as the user wrote it>",
    "atlassian_token": {"access_token": "<user's Atlassian OAuth token>", "token_type": "Bearer"},
}).encode()
ts, nonce = str(int(time.time())), secrets.token_urlsafe(16)
sig = hmac.new(key, f"{ts}.{nonce}.".encode() + body, hashlib.sha256).hexdigest()
r = httpx.post("<app url>/api/read", content=body, headers={
    "Authorization": "Bearer <Databricks OAuth token of the agent's service principal>",
    "X-KB-Timestamp": ts, "X-KB-Nonce": nonce, "X-KB-Signature": sig})
read = r.json()                                      # {"context": {...}, "context_sig": "...", "request_id": "...", "trace": {...}}
```

**Limits on a misbehaving or compromised agent.** These apply after the caller is recognised; unrecognised callers still get the plain 403.

| Setting | Default | Rule |
|---|---|---|
| `KB_RATE_AGENT_PER_MIN` | 120 | Requests per agent to `/api/read` and `/api/guard` in any sliding minute. 0 = off. |
| `KB_RATE_USER_PER_MIN` | 30 | `/api/read` requests per (agent, user) in any sliding minute. 0 = off. |
| `KB_AGENT_KEYS` | unset | JSON object `{"<agent name>": "<key>"}`. A listed agent must sign with its own key; the shared `KB_SIGNING_KEY` is refused for it. Unlisted agents keep the shared key. Start-up fails if an agent has no key at all, if a name is not in `KB_AGENT_PRINCIPALS`, or if a key is empty. Changing one agent's key changes nothing for the others. |
| `KB_CONTEXT_KEY` | `KB_SIGNING_KEY` | Service-only key that seals `context_sig`. Set it whenever `KB_AGENT_KEYS` is used. Unset, the seal falls back to the shared key, so an agent that still signs with the shared key could forge a seal; it must differ from every agent's own key (start-up refuses otherwise). |
| `KB_CONTEXT_MAX_AGE_SEC` | 900 | How old a context may be when it reaches `/api/guard`. 0 = no age limit. |

Over a limit the service answers **429** with a JSON body and a `Retry-After` header (seconds); wait that long and call again. Counters live in the app's process (one worker): with several replicas each counts alone. The context now carries `issued_to` (the agent) and `issued_at` (Unix seconds) inside `context`, covered by `context_sig`: pass the context back unchanged. `/api/guard` answers 403 for a context issued to another agent and 400 for one older than the age limit (read again). An admin can switch one agent off without a redeploy: Settings, step 6 "Agents", **Disable** / **Enable**. A disabled agent gets the same 403 as an unknown caller, within about 10 seconds of the click on every replica, and the refusal is in the audit log as "agent disabled by an admin".

**Unusual volume alert.** A read-only check over the audit files in the data directory, meant for a scheduled job:

```sh
cd kb-service && PYTHONPATH=src ../.venv/kb/bin/python -m kb.audit_alerts --data <KB_DATA_DIR> \
  --window-min 60 --max-reads-per-agent 500 --max-users-per-agent 50 --max-denials 20
```

It prints JSON (per agent: reads, distinct users, refused/denied requests, rate-limited requests; counts only, never a user identity or a question) and exits 1 when any agent is over a threshold, when denials with no agent attached (unknown callers) are over the denial threshold, or when an audit file's hash chain does not verify; otherwise 0. The values shown are the defaults. It reads the local files only, not a Lakebase-backed chain.

**`/api/read` request fields.** `user`, `question`, `atlassian_token` (that user's Atlassian OAuth token; it is on the service's disk only while the request runs; it must belong to `user`, given as that person's Atlassian email or account id, or the read is refused with 403), and optionally `previous` (the earlier request in the conversation), `files` (`[{"name", "data_b64"}]`, needs the agent's upload grant) and `agentic` (`true` retries a thin-evidence refusal with other search words, at most 2 extra passes; needs `KB_LLM`). Types are checked before any work: `user` and `question` are text, `previous` text or absent, `agentic` true or false, `files` a list of `{name, data_b64}` with text values; control characters (NUL, escape sequences) are refused. Anything else is a 400 with `{"detail": ...}`. The console's ask route applies the same checks and also needs a question with at least one letter or digit, up to 2000 characters.

**Response.** `context.status` is `ok` or `refused`. With `ok`, `context.sources` holds `label` (`S1`...), `title`, `url`, `text`, `relevance` and `trust`. `refusal_reason` says why when refused. Also returned: `withheld` (pages a scan quarantined), `masked`, `set_aside` and `trust_note` (outdated-looking pages passed over, and why), `thin_evidence`. The full field list is in `kb-service/deploy/databricks/README.md`.

**Request id and trace.** Every response carries `request_id`, always the service's own (also in the `X-Request-Id` header, errors included) and `trace`: `ms`, `stages` (each `{"stage", "ms"}`, with `"error"` when a stage failed) and `counts` (such as `live_calls`, `pages_read`, `model_calls`, `model_failures`). The trace holds stage names and numbers only. Log the id on your side: the service's log line and audit records for the request carry the same id, so support can find them without the question text.

**Then write the answer with your own model, citing `[S1]`, `[S2]`...** and guard it:

```python
guard_body = json.dumps({"context": read["context"], "context_sig": read["context_sig"],
                         "answer": "<your model's answer, every sentence citing a source>"}).encode()
# sign it the same way, with a new timestamp and nonce, and POST it to /api/guard
# -> {"status": "answered" | "partial" | "refused", "answer": "...", "refusal_reason": ..., "removed": [...]}
```

Pass `context` and `context_sig` back exactly as received. If the context was changed or was not issued by this service, `/api/guard` answers 400.

**Optional fields beside the context.** `/api/read` also returns, outside `context` (as are `request_id` and `trace`) (so the seal and `/api/guard` are unchanged; ignore them and nothing differs): `related`, the graph's `code`, `changes` and `issues` for the request (same trimmed items as the console; for a development request also `touches`, with `dependents`, `files` and `features`, and `owners`), and, when the request is vague or names no product while the passages come from two or more products, `clarify` (`{"question", "choices": [{"subject", "label", "detail"}]}`). To act on a choice, read again with ` (subject: <subject>)` appended to the question. All of it is filtered by the same visibility rule as the map. `context.kind` is `doc_question`, `dev_request`, `locate` or `vague`.

**Limits.** The body is at most 16 MB (else 413, before it is read), so attached files total about 12 MB decoded; `question` and `previous` are at most 2,000 characters each; `files[].data_b64` must be valid base64 (else 400).

**Errors.** 502 `{"error": "read_failed"}`: the live read failed; retry. A read where only some page batches failed is answered from the pages read, and `live.read` says it was partial. 403: caller not recognised, agent switched off, signature bad or stale, request replayed, the policy denies the read, or (guard) the context was issued to another agent. 429: over a request limit (see `Retry-After`). 401 `{"error": "sign_in_required"}`: the user's Atlassian token is missing or expired; send the user through sign-in and retry. 400 from `/api/guard`: altered context, or one older than the age limit. 503 from `/api/guard`: the model that checks answers did not respond, so the answer was not checked; retry later. `/api/guard` needs a model (`KB_LLM`, or a local Ollama) for every sentence whose names and numbers are in the cited source; `/api/read` needs none.

**Run your own instance to try it.**

```sh
cd kb-service
KB_SIGNING_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))") \
KB_AGENT_PRINCIPALS='{"my-sp":"intake-agent"}' KB_DATA_DIR=/tmp/kb-try \
PYTHONPATH=src:../intelgraph/src ../.venv/kb/bin/python -m uvicorn kb.service:create_app --factory --port 8781
```

Locally no proxy sets the caller's identity, so send `X-Forwarded-Email: my-sp` yourself; on Databricks the platform sets it. The agent name must have a profile in `kb/agent_kb_layer.py` and a `kb.confluence` `read` entry in the policy file. Use your own key value if your agent needs it (the command above generates one inline and does not show it).

---

## Other tasks

### Run the tests

Two suites, two environments (`demo.sh` creates `.venv/kb` and `.venv/graph`):

```sh
python3.12 -m venv .venv/kb && .venv/kb/bin/pip install -r kb-service/requirements-dev.txt
cd kb-service && ../.venv/kb/bin/python -m pytest

cd .. && python3.12 -m venv .venv/graph && .venv/graph/bin/pip install -e "./intelgraph[all,dev]"
cd intelgraph && ../.venv/graph/bin/python -m pytest
```

In an activated environment these are `cd kb-service && pytest` and `cd intelgraph && pytest`. Set `KB_EMBEDDING_BACKEND=hash` to avoid model downloads (the CI file `.github/workflows/tests.yml` skips `tests/test_reranking.py`, which downloads models). If ClamAV is installed its daemon must be running or the service run stops at the start with a message (see troubleshooting). The sample project has its own checks; see `orbit-notify/README.md`.

### Build a graph from the command line

```sh
python3.12 -m venv .venv/graph && .venv/graph/bin/pip install -e "./intelgraph[all]"
.venv/graph/bin/intelgraph --db ~/intelgraph-demo.db build --repo orbit-notify=./orbit-notify \
  --confluence-json eval/orbit/pages.json --jira-json eval/orbit/jira.json --project-keys ORB
.venv/graph/bin/intelgraph --db ~/intelgraph-demo.db ui          # map at http://127.0.0.1:8740/
```

Live from Atlassian: export `ATLASSIAN_EMAIL` and `ATLASSIAN_API_TOKEN` (and `ATLASSIAN_URL`, or pass `--jira-url`), then add `--jql '<JQL>' --space <SPACE_KEY>`. `--incremental` loads only what changed. `--guard` publishes only if no source shrank by more than 30 percent. A whole setup in one file: `intelgraph/examples/intelgraph.toml` with `intelgraph --config <file> build --guard`. More in `intelgraph/README.md`.

### Deploy to Databricks Apps

The guide, with what was run and what was not, is `kb-service/deploy/databricks/README.md`. In short: `./build.sh`, `databricks bundle validate`, one-time setup (secret scopes, volumes), `databricks bundle deploy`, a one-time `databricks secrets put-acl` so the app can write the Settings scope, then `databricks bundle run kb_service`. Check `<app url>/api/health` while signed in to the workspace: `graph` and `vectors` should be `true` once a refresh has run.

**Warning:** the deployed map shows page titles, ticket titles and code structure to every workspace user who can open the app, even a user with no Confluence access to those pages. Do not put anything in the graph that must stay private from those users. Console answers are different: they are read under the asking person's own Confluence sign-in.

### Generate or audit documentation from code

A command-line tool. Nothing calls it and it never publishes: it prints a draft or a list of findings for a person to review. It needs a model (`KB_LLM`). Run from `kb-service` with `PYTHONPATH=src`:

```sh
PYTHONPATH=src python -m kb.docs_from_code document ../orbit-notify/orbit/escalation.py --title "Escalation"
PYTHONPATH=src python -m kb.docs_from_code audit ../orbit-notify/orbit/escalation.py --page <existing-page.md>
```

Every line of a draft must cite its file; lines the check cannot confirm are dropped and listed on stderr. The audit lists statements the code contradicts, each quoting the code line. A run reads at most 24,000 characters of code.

---

## Troubleshooting

| What you see | Cause | What to do |
|---|---|---|
| Every page is "withheld by security scans", with findings like `clamscan exited 2` or "could not connect to clamd" | ClamAV is installed but its daemon (`clamd`) is not running. The scan fails closed, so no page passes. | Start it (macOS Homebrew: `clamd --config-file=/opt/homebrew/etc/clamav/clamd.conf`), or run without ClamAV so the built-in check is used. `demo.sh` does the second automatically when it finds ClamAV installed but not answering, and prints a note. The built-in check only looks for the standard antivirus test string; it is a stand-in, not protection. |
| The tests stop at the start with "ClamAV is installed but the clamd daemon is not running" | Same cause. | Start `clamd`, or make `clamdscan` and `clamscan` unavailable on `PATH` for the run. |
| The console shows evidence but says no answer was written ("KB_LLM is not set...") | No model is set. | Set `KB_LLM` (part A). On Databricks it is set in `databricks.yml`. |
| "The model call failed, so no answer was written. The evidence found is shown." | The model endpoint did not answer (not running, no permission, wrong name). | Check the endpoint is ready and `KB_LLM` names it. The evidence is still valid. |
| Build says "save a GitHub token first: building needs one, even for public repositories" | A GitHub source is saved but no GitHub token. | Save a token with read access on the GitHub step, then build again. |
| Build says "connect at least one source first" | Nothing is saved yet. | Complete step 1 and at least one of steps 2 to 4. |
| Save says "save the Atlassian account first: Confluence and Jira both use it" | Confluence or Jira saved before the account. | Save step 1 first. |
| Settings buttons answer "only admins can change sources" | Your sign-in is not in `KB_ADMINS`, or the request lacked the page's header. | Add your sign-in name to `KB_ADMINS` and restart; use the page, not a hand-made request. |
| Build button unavailable: "the refresh job is not deployed" | On Databricks `KB_REFRESH_JOB_ID` is not set to a number. | Deploy the bundle (it sets it from the job resource). |
| The console shows **Sign in to Confluence** | You have no valid Confluence sign-in. | Click it, approve in the new tab, return. If it asks again after an approval, try once more; sign-ins also expire. |
| Console or API answers "refused" with "evidence gate: best passage relevance 0.xx < 0.3" | No passage scored high enough. This is the intended refusal. | Reword with terms the pages use, or accept that the pages do not hold the answer. |
| "...the request asks about X, which no cleared passage contains" | The setting or identifier you named is on no page that was read. | Check its exact spelling; check the page is in a connected space. |
| `/api/health` shows `"malware_scanner": "heuristic (ClamAV unavailable)"` | No ClamAV on this machine (always the case on Databricks Apps today). | Expected. See the deploy README on the security decision. |
| `/api/health` shows `graph: false` or `vectors: false` | No graph or vectors published yet. | Run a build (Settings or the job). Until then the service uses keyword search alone. |
| A signed API call returns 403 | Unknown caller, wrong signature, a timestamp more than 300 seconds off, a replayed request, or the agent was switched off. | Check the key (an agent listed in `KB_AGENT_KEYS` must use its own, not the shared one), the clock, and that every retry has a new nonce. Ask an admin whether the agent is disabled (Settings, step 6); the audit log says which. |
| A signed API call returns 429 | The agent or the (agent, user) pair went over its per-minute limit. | Wait `Retry-After` seconds. If the limit is too low for real traffic, an operator raises `KB_RATE_AGENT_PER_MIN` / `KB_RATE_USER_PER_MIN`. |
| `/api/guard` returns 403 "not issued to the calling agent" or 400 "too old" | The context came from another agent's read, or is older than `KB_CONTEXT_MAX_AGE_SEC` (default 15 minutes). | Guard with the same agent that read, soon after the read; otherwise read again. |
| A person says an answer was wrong or failed | Any cause. | Ask for the request id shown under the answer ("How this was answered"). Find its log line (`"request_id"`) in the app's logs and its audit entries (`"request"`); see `docs/RUNBOOK.md`, "Look up one request". |
| The service will not start: "KB_SIGNING_KEY is required ... or a KB_AGENT_KEYS entry for every agent" | An agent in `KB_AGENT_PRINCIPALS` has neither its own key nor a shared key. | Set `KB_SIGNING_KEY`, or give every agent a key. |

---

## Known limits and open items

- Accuracy has been measured only on fictional data and on one public manual (NIST SP 800-82r3), not on real company content (`eval/README.md`, `docs/solution.html`, `eval/orbit/OBSERVATIONS.md`).
- No console answer has been seen on a deployed app since each person reads under their own sign-in: the Atlassian organisation does not yet allow the app's domain to receive that sign-in.
- Code lines are not yet read per person on the deployed app (it has no checkouts to search); code shows there as map rows filtered by the person's code-host token.
- The app runs one worker process, and the hosted model endpoint stalls beyond about 3 concurrent calls. Bursts of questions queue.
- Metrics and the counts on `/api/health` are per process and reset when the app restarts.
- When a correct page and an outdated one both exist, the page-trust check sets aside pages that look outdated (title markers, labels, same-title pages, stale code). Two pages that both look clean but disagree are not told apart.
- The Confluence page read does not return labels today, so the label signal of page trust is unused.
- Malware scanning on Databricks uses the built-in check; the ClamAV scanner is not available there.
- Agentic search is off unless a model is set and the caller asks for it, and it gave no measurable gain in testing.
- The deployed map shows titles and code structure to every user who can open the app.
- The citation check matches names and numbers, not their meaning: an answer that says "5 retries" where the page says "5 attempts" passes it, because 5 is stated (a known model wording limit; the second-sentence judge may or may not catch it).
- A question back is continued only when the reply picks exactly one choice (its position, its exact name, or a name only one choice contains). A reply that fits two choices ("orbit" for two Orbit products) is asked again with just those; anything else (a new question, "never mind") starts a new request.
- In the console, a greeting followed by a question runs the question; "thanks" and "never mind" get a short reply and read nothing.
- Console outcome `no_answer`: evidence was found but no model wrote an answer (none connected, or its call failed); counted apart from `answered` in the log, metrics and `/api/health`.
- With `KB_DEMO_PAGES` (local demo only) the console answers from the sample pages without a sign-in, even in per-person mode, while the map shows nothing to someone not signed in. This is demo-only and refused on a deployed app.

## Where things live

| Path | What it is |
|---|---|
| `kb-service/src/kb/service.py` | The service: signed API, app setup |
| `kb-service/src/kb/agent_kb_layer.py` | The read and guard pipeline |
| `kb-service/src/kb/web_console.py`, `console.html` | The question console |
| `kb-service/src/kb/web_settings.py`, `settings_store.py`, `settings_probe.py`, `settings_build.py`, `settings.html` | The Settings page |
| `kb-service/src/kb/agent_controls.py`, `audit_alerts.py` | Request limits and the agent off-switch; the audit alert check |
| `kb-service/src/kb/web_map.py` | The read-only map in the service |
| `kb-service/src/kb/page_trust.py` | Outdated-page detection |
| `kb-service/src/kb/grounding.py` | The evidence gate and the answer guard |
| `kb-service/src/kb/agentic.py`, `docs_from_code.py` | Agentic search; documentation from code |
| `kb-service/data/zerotrust_policy.json` | Which agent may do what |
| `kb-service/deploy/databricks/` | Bundle (`databricks.yml`), `build.sh`, jobs, deploy guide |
| `intelgraph/src/intelgraph/` | The graph builder (`cli.py`, `build.py`, `confluence.py`, `jira.py`, `github.py`, `remote.py`, `gitlog.py`, `link.py`, `locate.py`, `ui.py`) |
| `orbit-notify/` | The fictional sample project |
| `eval/` | Question sets, checkers, recorded results; `eval/orbit/OBSERVATIONS.md` |
