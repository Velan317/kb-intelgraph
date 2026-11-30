# KB service on Databricks Apps

**Shape: a service, not an agent.** It has no LLM of its own: the prebuilt worker agents call it to
fetch and check evidence (`/api/read`) and to verify their own LLM's answer (`/api/guard`). One app
serves every agent; each agent's rights still come from the zero-trust policy.

```
worker agent ──/api/read {user, question, atlassian_token}──▶ KB service app ──▶ Confluence (user's own grant)
             ◀── context S1..Sn or refusal + context_sig        │  graph-first: intelgraph's graph, read in-process
worker agent ──/api/guard {context, context_sig, answer}──▶     │  vectors: pre-embedded, looked up
             ◀── verified answer (unsupported sentences removed)
kb-refresh job (hourly): build_graph ──▶ pre_embed ──▶ UC volume (graph.db, vectors.db) ──▶ app picks them up
```

## Request and response contract

Every call: Databricks Apps login (OAuth) by a principal listed in `agent-principals`, plus three headers.

| Header | Value |
|---|---|
| `X-KB-Timestamp` | Unix seconds; accepted within 300 s of the service's clock |
| `X-KB-Signature` | hex HMAC-SHA256 with the shared signing key over `"<ts>.<body>"`, or over `"<ts>.<nonce>.<body>"` when a nonce is sent |
| `X-KB-Nonce` (optional) | a fresh random value per attempt, 8–64 characters of `A-Z a-z 0-9 _ -` |

A signed request is accepted once. The timestamp has 1-second resolution, so the same body sent twice in one
second has the same signature and the second is refused (403). **A caller that retries sends `X-KB-Nonce`
(for example `secrets.token_urlsafe(16)`) and signs it; a new nonce per attempt, never reused.** Callers that
send no nonce work as before. Any refusal for identity, signature, age or replay is a 403 with one message.

**`POST /api/read`**

| Request field | |
|---|---|
| `user` | the person the agent acts for (their Confluence access applies) |
| `question` | the request, as the user wrote it |
| `atlassian_token` | that user's Atlassian OAuth token (`access_token`, `token_type`, ...). On disk only while the request runs |
| `previous` (optional) | the earlier request in the same conversation |
| `files` (optional) | `[{"name", "data_b64"}]` attached by the user; needs the agent's upload grant |
| `agentic` (optional) | `true` = agentic search (below). Default: one pass |

| Response field | |
|---|---|
| `context` | `status` (`ok` or `refused`), `sources` (`label` S1..Sn, `title`, `url`, `text`, `relevance`), `refusal_reason`, `withheld`, `masked`, `page_versions`, `question`, `seen`, `thin_evidence` |
| `context_sig` | HMAC over exactly the `context` returned. Pass both back to `/api/guard` unchanged |
| `agentic` | only when the request asked for it: `true`, or `"unavailable: no model configured"` / `"unavailable: model call failed"` (the read still succeeds, as one pass) |
| `passes` | only when the request asked for it: one `{"query", "status", "reason"}` per read, the first with the request itself |

Errors: 403 (caller, signature, replay, or the agent's policy denies the read), 401 `{"error": "sign_in_required"}`
(the user's Atlassian token is missing or expired).

**`POST /api/guard`**: request `context` and `context_sig` (as returned by `/api/read`) and `answer` (the agent's
LLM answer, each sentence citing `[S1]`...). Response: `status` (`answered`, `partial`, `refused`), `answer`
(unsupported sentences removed), `refusal_reason`, `removed` (the sentences taken out). 400 when the context was
altered or not issued by this service.

## Agentic search (opt-in)

`kb.agentic`: a capped retry loop around the read. Pass 1 is the normal read; when it finds enough evidence it is
returned unchanged and no model is called. Only when pass 1 is refused for thin evidence does a model propose
other search words (from the question and the page titles already seen) and the service reads again, at most
2 more times (`KB_AGENTIC_PASSES`, 0–2). The rewrite changes which pages are fetched and nothing else: ranking,
the evidence gate and the answer guard still judge the request as the user wrote it, and evidence found on a retry
must clear a higher relevance bar than the first read.

**Never retried:** an access denial; a read where a scan withheld any page or attached file; a refusal because the
setting the request names is on no cleared passage; any refusal that is not thin evidence (for example an agent
whose profile needs a page title to match); a rewrite that is empty or repeats an earlier query.

**Cost:** nothing on a read that succeeds first time. Each retry is one short model call (a query of at most
12 words back) plus a full read again: live Confluence fetch, scans, ranking. A refused request can take up to
three times as long as a single pass; measure it against the Apps request timeout (see "Not verified yet").
With `KB_RERANKER=llm:<endpoint>` every pass also pays the model re-rank. Every pass is in the audit chain
(`kb_layer_read` with its search query) and one `kb_agentic` event closes the loop.

**Turn it on** (off by default, both steps needed):

1. Service: uncomment resource `kb-llm` in `databricks.yml` and `KB_LLM` in `kb-service/app.yaml`, with the
   serving endpoint's name in both; deploy. `GET /api/health` then shows `"agentic": true`.
2. Caller: send `"agentic": true` on the reads that should retry.

`KB_RERANKER=llm:<endpoint>` is a separate switch on the same resource: the model scores passages on every read
(the local re-ranker stays as fallback and tie-break). It is not needed for agentic search.

## Documentation from code (on demand)

`kb.docs_from_code` is a command-line tool, not part of the service: nothing calls it, and it never publishes.
It prints a draft for a person to review. It needs a model (`KB_LLM=databricks:<endpoint>`, or the local one).

```
python -m kb.docs_from_code document path/to/module.py --title "Escalation"   # a page draft from the code
python -m kb.docs_from_code audit path/to/module.py --page existing-page.md   # statements the code contradicts
```

`document`: the code is the only source; every line of the draft passes the same answer guard the agents use
(cites a file, its names and numbers appear verbatim in that file) or is dropped and listed on stderr.
`audit`: a finding is kept only if the code line it quotes is really in the code. At most 24,000 characters of
code per run.

## Results

Retrieval and answer accuracy are being re-measured and are deliberately not quoted here. Results will be
recorded in the evaluation workspace (`~/Projects/kb-intelgraph-eval`; open observations in
`orbit/OBSERVATIONS.md`).

## Deploy

1. `./build.sh` → `dist/kb-service/` (app source: 1 MB, no file near the 10 MB limit, compiles on Python 3.11) and
   `dist/intelgraph-wheel/` (for the job).
2. Log in: `databricks auth login --host <workspace>`; then `databricks bundle validate -t dev`.
3. Create, once:
   - secret scope `kb-service` with `signing-key` (random 32+ bytes, shared with the calling agents) and
     `agent-principals` (JSON: `{"<agent service principal>": "requirement-agent", ...}`),
     plus for the job `ATLASSIAN_EMAIL`/`ATLASSIAN_API_TOKEN` (graph build) and `KB_PREEMBED_TOKEN` (pre-embed).
     The job scripts read these themselves (`--secret-scope`, passed by `databricks.yml`; an environment variable
     already set wins), so the job's run-as identity needs `READ` on the scope;
   - a UC volume `<catalog>.<schema>.kb_assets`; upload the model files to `models/` once
     (`~/.cache/kb-models` layout: bge-small-en-v1.5 + ms-marco-MiniLM-L-6-v2);
   - a second UC volume `<catalog>.<schema>.kb_audit` (variable `audit_volume`): the app's audit chain copy.
     The app gets `WRITE_VOLUME` there and only `READ_VOLUME` on `kb_assets`. `KB_AUDIT_VOLUME` unset = the
     chain is copied to the asset volume as before (which then needs `WRITE_VOLUME` again);
   - only for agentic search or LLM re-ranking: a model serving endpoint in state READY (see "Agentic search");
   - `intelgraph.toml` in the workspace (repos as Git folders or remote GitHub, Jira JQL, Confluence spaces, `index_body = false`).
4. `databricks bundle deploy -t dev --var catalog=... --var schema=... --var intelgraph_config=...`, run the job once, then start the app.
5. Grant each worker agent's service principal `CAN USE` on the app; agents sign each request (see the contract above).
6. Check `GET /api/health`: `graph: true`, `vectors: true`, scanner mode, `agentic` (true only with `KB_LLM` set).

## Verified locally

| Check | Result |
|---|---|
| KB tests (`pytest tests`, hash embeddings), 2026-11-30, on Python 3.12 and on Python 3.11 | 273 pass on each |
| intelgraph tests on Python 3.11, installed from the wheel | 45 pass |
| App run as Apps runs it (bundle folder, `app.yaml` command, platform env vars) | health OK; unknown caller / bad signature → 403; user without Atlassian token → 401 `sign_in_required` in 2.8 s (no hang) |
| Retrieval, latency, memory, fallback (verify suite) | 11/11 |

## Deployed 2026-11-30 (dev target, app only)

`databricks bundle deploy -t dev --select apps.kb_service ...`, then `databricks bundle run kb_service`.
Volume `workspace.kb_service.kb_assets` (models uploaded), secret scope `kb-service`.

| Live check | Result |
|---|---|
| Start, health, model files from the volume | OK (16 files) |
| No Databricks login | 401 |
| Bad signature / hour-old request | 403 / 403 |
| Valid signed call by a mapped user, no Atlassian token | 401 `sign_in_required` in 3.1 s |

- `sync.include` in `databricks.yml` is required: `.gitignore` has `data/`, so the first deploy left the
  policy file out and the app (failing closed) denied every read.
- That deployment gave the app `WRITE_VOLUME` on `kb_assets` for its audit chain copy, so it could also overwrite
  the graph, vectors and models.

## Changed after that deployment (tested locally, not deployed)

- **Audit volume**: `KB_AUDIT_VOLUME` / resource `kb-audit` (see step 3). Create `kb_audit` before the next deploy.
- **Graph route per request**: a graph published after the app started is used on the next request, no restart.
- **User tokens**: the Atlassian token a caller passes is on local disk only while its request runs. A request
  with no token also left a file behind: the OAuth client saves its client registration at the user's token path
  before it finds nobody can sign in. That path is now removed after the request too (a local sign-in's file,
  present before the request, is left alone).
- **Replay**: a signed request (timestamp + signature) is accepted once within the 300 s window. A caller that
  retries adds `X-KB-Nonce` (or waits for a new timestamp). Kept in memory: one replica only.
- **Agentic search**: `/api/read` accepts `"agentic": true`; `kb-llm` resource and `KB_LLM` / `KB_RERANKER` are
  in the config, commented out.
- **Job secrets**: read by the task scripts from the secret scope (see step 3 and "Not verified yet").

## Not verified yet

- **A real Confluence read and `/api/guard` on the deployed app**: need a user's Atlassian token.
- **kb-refresh job: not deployed.** It needs a read-only Atlassian credential and an `intelgraph.toml`. Until it
  runs there is no graph or vectors: keyword search only.
- **Job secrets on serverless: not run.** The scripts call `WorkspaceClient().dbutils.secrets.get(scope, key)`
  (in a job: the runtime's `dbutils`). Read in the docs: `dbutils.secrets` is supported in jobs; the job-level
  "environment variables" feature that can hold `{{secrets/scope/key}}` is Beta, needs an admin preview switch and
  serverless environment version 5 (this bundle uses 2), so it is not used. Assumed, to prove on the first run:
  that `dbutils` is reachable this way from a serverless `spark_python_task`.
- **`kb-audit` resource**: `bundle validate` accepts it; that `valueFrom` yields the volume path for a second
  volume as it does for `kb-assets` is unproven until deployed.
- **Serving endpoint from the app: not deployed, not run.** Read in the docs (Apps "Add a model serving endpoint
  resource", bundle resource reference): an app resource `serving_endpoint: {name, permission}` with `CAN_QUERY`
  ("send inference requests") grants the app's service principal; `valueFrom` gives the endpoint *name*; the
  endpoint must be READY; whoever adds the resource needs Can Manage on it; the app's own credentials are
  injected as `DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`. Checked here: `bundle validate` accepts the
  resource when uncommented. Assumed, to prove on the first deploy: that the SDK's default login inside the app
  picks those credentials up for `serving_endpoints.query`, and that the chosen endpoint answers the chat format
  the code sends. The same docs page marks Databricks-hosted foundation endpoints (`databricks-...`) as legacy in
  the resource picker and points to a Unity Catalog "model service" (`uc_securable`, `EXECUTE`) instead; the code
  queries a serving endpoint by name, so that route is not used and not tested.
- **Agentic read time on Apps**: up to three reads in one request; unmeasured against the request timeout.
- **Each no-token read registers an OAuth client with Atlassian** (then is refused with 401). Seen in a test
  against a stub authorization server; the file it leaves is now removed, the registration call itself remains.
- **Caller identity**: a user login is recognised; a calling *service principal* has not been tested.
- **ClamAV**: the docs don't say whether an app can run a daemon. Without it the scanner falls back to its
  heuristic and `/api/health` says so. **Security decision**: run ClamAV as a separate service, accept the
  heuristic for Confluence page text, or keep uploads off until a scanner is provisioned.
- **Lakebase audit chain**: wired (set `LAKEBASE_*`), but that module has never run against a real database.
  Without it, the local chain is copied to the volume every 5 minutes (up to 5 minutes can be lost on a crash).
- **Request timeout**: the docs don't state it; earlier community reports say ~30–120 s. A read takes 0.5 s plus
  the live Confluence fetch (5–16 s measured), which is inside that, but it is unmeasured on Apps.

## Open decisions (owner: client)

- **D-15 / CR-08**: where the vectors and graph live (UC volume recommended).
- **D-21**: the pre-embed job's read identity, which reads more pages than any one user.
- **D-18**: reusing a page version's scan verdict for 24 h.
- **ClamAV on Apps**: see above.

## Browser screens: question console (`/`) and graph map (`/map`)

Two pages for people, beside the signed API. Anyone who can open the app (Databricks login, forwarded by the
Apps proxy) can open both; the console and map APIs refuse a request with no forwarded identity. They are not
HMAC-signed (a browser cannot sign): the console's posts carry a custom header instead, which blocks cross-site posts.

- **Console** (`/`, `/console`): ask a question; the page shows the graph pages picked, the evidence with relevance, the
  model's draft, the checked answer with the removed sentences and why, passes, time and tokens. It runs the same
  layer as the API, as `requirement-agent`, and is audited with the asker's hashed identity. With `KB_LLM` unset it says
  so and shows the evidence only.
- **Sign-in**: with no usable Confluence token for the asker, `ask` returns an authorization URL and the page shows
  "Sign in to Confluence". Atlassian redirects to `/console/callback` on this app (public URL from `DATABRICKS_APP_URL`,
  else the request host; that address must be reachable by the user's browser). The callback is accepted once, within
  10 minutes, and only for the user who started it; the token is kept at
  `<data dir>/console-tokens/<sha256 of identity, 32 hex>.json` (0600, directory 0700), never read by `/api/read`, never
  logged or sent to the page. "Sign out of Confluence" deletes the file.
- **Map** (`/map`): intelgraph's page over the app's own `graph.db`, read-only, API under `/map/api/`. Only graph, node,
  expand, impact, path and search exist. Drafts, review, write-back, accuracy, changes, users and source answer 404 and
  their buttons are hidden; node details leave out feature cards and page/ticket text.

**Caveat:** the map shows page and ticket titles and code structure to every workspace user who can open the app,
whatever their Confluence permissions. Console answers are different: they are fetched under the asking user's own
Confluence sign-in. `KB_DEV_IDENTITY` (local screenshots only) supplies an identity when no header is present; never set it in `app.yaml`.
