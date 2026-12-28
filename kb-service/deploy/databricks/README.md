# KB service on Databricks Apps

**Shape: a service, not an agent.** It has no LLM of its own: the prebuilt worker agents call it to
fetch and check evidence (`/api/read`) and to verify their own LLM's answer (`/api/guard`). One app
serves every agent; each agent's rights still come from the zero-trust policy.

```
worker agent ──/api/read {user, question, atlassian_token}──▶ KB service app ──▶ Confluence (user's own grant; see "Shared read")
             ◀── context S1..Sn or refusal + context_sig        │  graph-first: intelgraph's graph, read in-process
worker agent ──/api/guard {context, context_sig, answer}──▶     │  pages read live per question, held in memory only
             ◀── verified answer (unsupported sentences removed)
kb-refresh job (hourly): build_graph ──▶ UC volume (graph.db: the map only) ──▶ app picks it up
```

**Map only.** Nothing on Databricks stores content. The graph keeps ids, titles, space names and links, file paths and symbol
names, authors, dates, status, the links between them, and vectors of titles and names. It never keeps a page body, a ticket
description, a commit, pull request, review or chat body, or a code comment. intelgraph's `Store` drops them at its single write
path, and refuses the local opt-in (`INTELGRAPH_STORE_CONTENT=1`) when `DATABRICKS_RUNTIME_VERSION` or `DATABRICKS_APP_NAME` is set.
`build_graph.py` also clears that variable. Page text is fetched live under the user's grant and held in memory for that request.
On the app, passage vectors stay in memory (no `vectors.db` is pulled or written). There is no pre-embed task. Its script
refuses to run on Databricks. `GET /api/health` returns `graph_stores_content` (expected `false`). On a deployed app a graph that
that stores content is refused when the app pulls it: it is not loaded, the map and graph lookups answer "no graph published
yet", and health shows `graph_refused` (the fix is a rebuild). The build job never copies such a graph into `history/`, and
`--restore` refuses a kept copy that stores content.
The `index_body` setting and the Settings page's "titles only" option still work, but under map only they change nothing.
Existing deployment: run `kb-refresh` once. The build strips content from the published graph it starts from (report key
`content_stripped`) and VACUUMs it. Then delete, by hand, `<volume>/vectors.db`, `<volume>/precompute_state.json`,
`<volume>/history/vectors-*.db` and every `<volume>/history/graph-*.db` and `graph.state-*.db` made before that run: they hold bodies.
Rolling back to one of them would publish bodies again.

## Request and response contract

Every call: Databricks Apps login (OAuth) by a principal listed in `agent-principals`, plus three headers.

| Header | Value |
|---|---|
| `X-KB-Timestamp` | Unix seconds; accepted within 300 s of the service's clock |
| `X-KB-Signature` | hex HMAC-SHA256 with the shared signing key over `"<ts>.<body>"`, or over `"<ts>.<nonce>.<body>"` when a nonce is sent |
| `X-KB-Nonce` (optional) | a fresh random value per attempt, 8–64 characters of `A-Z a-z 0-9 _ -` |
| `X-Request-Id` (optional, not signed) | your own id for this request, 1–64 characters of `A-Z a-z 0-9 . _ : -`. Kept as the request id when it fits; anything else is replaced by a new id |

A signed request is accepted once. The timestamp has 1-second resolution, so the same body sent twice in one
second has the same signature and the second is refused (403). **A caller that retries sends `X-KB-Nonce`
(for example `secrets.token_urlsafe(16)`) and signs it; a new nonce per attempt, never reused.** Callers that
send no nonce work as before. Any refusal for identity, signature, age or replay is a 403 with one message.

### Limits on a compromised agent (optional environment settings)

The three plain values are in `databricks.yml` at their defaults. `KB_AGENT_KEYS`, `KB_CONTEXT_KEY` and `KB_AUDIT_NOTARY_KEY` are secrets and are
**not** in the bundle (a reference to a missing secret breaks the deploy); with them unset the service starts as before.
To use them in prod see "Production" below.

| Setting | Default | What it does |
|---|---|---|
| `KB_RATE_AGENT_PER_MIN` / `KB_RATE_USER_PER_MIN` | 120 / 30 | Sliding one-minute request limits (agent; agent and user on `/api/read`); 0 = off. Over: 429 with `Retry-After`. Counted per process, so per replica. |
| `KB_AGENT_KEYS` | unset | JSON `{agent name: key}`; a listed agent signs with its own key and the shared one is refused for it. A secret: keep it in the scope. |
| `KB_CONTEXT_KEY` | `KB_SIGNING_KEY` | Service-only key sealing `context_sig`; set it when `KB_AGENT_KEYS` is used, different from every agent key. |
| `KB_AUDIT_NOTARY_KEY` | unset | Ed25519 private key (PEM or 64 hex characters) that signs every audit line, so a rewritten chain cannot be re-signed without it. A secret: keep it in the scope, never in a bundle variable. Local chain only (not the Lakebase one). `/api/health` shows `audit_signed`. |
| `KB_CONTEXT_MAX_AGE_SEC` | 900 | Oldest context `/api/guard` accepts. |

The Settings page "Agents" section switches an agent off by storing the key `disabled-agents` (a JSON list) next to the other
settings: in the secret scope `KB_SOURCES_SCOPE` when set (the app's principal already needs WRITE there), else in the local
settings folder. Each instance re-reads it every 10 seconds. This part has only been run against a fake secret client, not a workspace.
`python -m kb.audit_alerts --data <dir>` is the volume alert check (exit 1 = something over a threshold).

**`POST /api/read`**

| Request field | |
|---|---|
| `user` | the person the agent acts for (their Confluence access applies) |
| `question` | the request, as the user wrote it |
| `atlassian_token` | that user's Atlassian OAuth token (`access_token`, `token_type`, ...). On disk only while the request runs. It must belong to `user` (the service asks Atlassian `/me`, cached 5 minutes; `user` is the owner's email or Atlassian account id, compared case-blind). A different or unknown owner is a 403 |
| `previous` (optional) | the earlier request in the same conversation |
| `files` (optional) | `[{"name", "data_b64"}]` attached by the user; needs the agent's upload grant |
| `agentic` (optional) | `true` = agentic search (below). Default: one pass |

| Response field | |
|---|---|
| `context` | `status` (`ok` or `refused`), `sources` (`label` S1..Sn, `title`, `url`, `text`, `relevance`), `refusal_reason`, `withheld`, `masked`, `page_versions`, `question`, `seen`, `thin_evidence`, `set_aside` (outdated-looking pages passed over because a better page also answered: `title`, `reasons`, `in_favour_of`), `trust_note` (set when the only evidence is a page that looks outdated), `subject_terms`, `topic` and `kind` (what the request is about: `doc_question`, `dev_request`, `locate` or `vague`), `graph_hit` (code, commits or tickets from the graph were among the passages). Each source also carries `trust` (`trusted`, `normal`, `doubtful`) and `on_subject`. A source can be a code excerpt, a commit or pull request, or a ticket from the graph (no `url`) as well as a page |
| `context_sig` | HMAC over exactly the `context` returned. Pass both back to `/api/guard` unchanged |
| `related` | outside the seal, only when a graph file exists: `code`, `changes` (commits and pull requests) and `issues` (tickets) that match the request, each with a few fields (`label`, `repo`, `file`, `line`, `kind`, `date`, `author`, `tickets`, `files`, `key`, `status`, `type`, `why`, `reasons`, and an https `url`). Under the same visibility rule as the map: on a deployed app a closed Jira or Confluence source shows no ticket |
| `touches`, `owners` | outside the seal, development requests only: what a change would reach (`dependents`, `files`, `features`, with the rest counted) and up to 5 people recorded on the matching files |
| `clarify` | outside the seal, when a request is too broad to answer or names no product and the passages come from two or more products: `question` and up to 5 `choices` (`subject`, `label`, `detail`). To act on one, read again with ` (subject: <subject>)` added to the question |
| `agentic` | only when the request asked for it: `true`, or `"unavailable: no model configured"` / `"unavailable: model call failed"` (the read still succeeds, as one pass) |
| `passes` | only when the request asked for it: one `{"query", "status", "reason"}` per read, the first with the request itself |
| `request_id` | always: the id of this request (yours from `X-Request-Id`, or a new 32-character hex id). Also in the `X-Request-Id` response header, in the service's log line and in every audit entry of the request (`"request"`). Quote it to support |
| `trace` | always: how the read went, numbers and stage names only. `ms` (total so far), `stages` (`[{"stage", "ms"}]`, plus `"error"` with an exception type when a stage failed; for example `access`, `graph_lookup`, `live_search`, `live_read`, `scan`, `rank`, `rerank`, `related`), `counts` (for example `live_calls`, `pages_read`, `model_calls`, `model_failures`). Names can grow; treat unknown ones as information |

`context_sig` covers `context` only. `related`, `touches`, `owners`, `clarify`, `agentic`, `passes`, `request_id` and `trace` are not signed, `/api/guard` does not read them, and an agent that ignores them behaves as before.

Errors: 403 (caller, signature, replay, or the agent's policy denies the read), 401 `{"error": "sign_in_required"}`
(the user's Atlassian token is missing or expired). Every response to `/api/read`, errors included, carries `X-Request-Id`.

**One call.** `/api/read` is the whole contract for an agent that writes its own answer: one call returns the cleared
evidence, the related code, changes and tickets, a question back when the request is too vague, or a refusal with its
reason. Behind it the service does one graph lookup on its own disk, one batch of live reads under the person's token,
ranks in memory, and makes at most one re-rank model call (more only with `agentic: true`). `/api/guard` is a second,
optional call to check the agent's answer.

**`GET /api/metrics`**: Prometheus text. Allowed for an admin (the caller's platform identity is in `KB_ADMINS`) or for
a signed agent request with an empty body (same headers as above). Anyone else gets the plain 403. See "Observability" below.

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
setting the request names is on no cleared passage; a development or locating request whose subject the graph already answered with code, commits or tickets; any refusal that is not thin evidence (for example an agent
whose profile needs a page title to match); a rewrite that is empty or repeats an earlier query.

**Cost:** nothing on a read that succeeds first time. Each retry is one short model call (a query of at most
12 words back) plus a full read again: live Confluence fetch, scans, ranking. A refused request can take up to
three times as long as a single pass; measure it against the Apps request timeout (see "Not verified yet").
With `KB_RERANKER=llm:<endpoint>` every pass also pays the model re-rank. Every pass is in the audit chain
(`kb_layer_read` with its search query) and one `kb_agentic` event closes the loop.

**Turn it on** (both steps needed):

1. Service: `KB_LLM` is set in `databricks.yml` (`config.env`, from the variable `llm_endpoint`) and the `kb-llm`
   resource grants the app `CAN_QUERY` on that serving endpoint. In the dev target deployed on 2026-12-02 both
   are active. `GET /api/health` shows `"agentic": true` when `KB_LLM` is set. To run without a model, remove the
   `KB_LLM` and `KB_RERANKER` entries and the `kb-llm` resource, then deploy.
2. Caller: send `"agentic": true` on the reads that should retry (in the console: the checkbox "Retry search on thin evidence"). It is never on by default.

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

Measured results, their conditions and what is still open are in `eval/orbit/OBSERVATIONS.md` and in
`docs/solution.html` (section "Measured results"). They come from a lab knowledge base, not from real company
content, and are not repeated here.

## Deploy

Status of each step is stated in its own line. "Run on a dev workspace 2026-12-02" means it was run on a
development workspace on that date and worked as described. "Not yet run" means it has never been run
anywhere. Placeholders: `<catalog>`, `<schema>`, `<your sign-in>` (your Databricks user name, used as the
Settings admin), `<profile>` (a profile from `~/.databrickscfg`; leave `-p <profile>` out to use the default).

1. **Build** the app folder and the wheel. Run on a dev workspace 2026-12-02.
   `./build.sh` makes `dist/kb-service/` (compiles on Python 3.11) and `dist/intelgraph-wheel/`.
   Needs `uv` and zsh.
2. **Log in and check the bundle.** Run on a dev workspace 2026-12-02.
   `databricks auth login --host <workspace url> -p <profile>`, then
   `databricks bundle validate -t dev -p <profile> --var catalog=<catalog> --var schema=<schema> --var admins=<your sign-in>`.
   `admins` has no default on purpose; `--var admins=` means nobody can use Settings.
3. **One-time setup.** The `kb-service` scope and the `kb_assets` volume were created for the 2026-11-30 app deploy; the
   `kb-sources` scope was created on 2026-12-02. The `kb_audit` volume and the serving endpoint are what the bundle
   names, and the 2026-12-02 deploy succeeded with them.
   - Scope `kb-service` with keys `signing-key` and `agent-principals`: `databricks secrets create-scope kb-service -p <profile>`, then `databricks secrets put-secret kb-service <key> -p <profile>`.
     Key `KB_PREEMBED_TOKEN` is also read by the job (see "Needs the owner"); that it exists is not confirmed.
   - Scope for the Settings page: `databricks secrets create-scope kb-sources -p <profile>`. Leave it empty; the Settings page fills it.
   - Volumes `<catalog>.<schema>.kb_assets` (upload the model files to `models/`) and `<catalog>.<schema>.kb_audit`.
   - A serving endpoint in state READY, named in the variable `llm_endpoint`.
4. **Deploy.** Run on a dev workspace 2026-12-02.
   `databricks bundle deploy -t dev -p <profile> --var catalog=<catalog> --var schema=<schema> --var admins=<your sign-in>`
   This created the app, the `kb-refresh` job and the resource grants. In a development target (`mode: development`)
   the job's hourly schedule is created **paused**. Unpause it, or deploy a production target, to get hourly runs.
5. **Let the app write the sources scope.** Run on a dev workspace 2026-12-02. The bundle cannot do this: an app's secret
   resource is one key with one permission, and the Settings page creates keys. Take the app's id from
   `databricks apps get kb-service -p <profile>` (`service_principal_client_id`), then:
   `databricks secrets put-acl kb-sources <service_principal_client_id> WRITE -p <profile>`.
   The job reads that scope as its run-as identity (you, in the dev target): you made the scope, so you already have MANAGE.
   In a production target give the job's run-as service principal `READ` the same way.
6. **Start the app.** Run on a dev workspace 2026-12-02: `databricks bundle run kb_service -t dev -p <profile> --var ...`.
   The app starts with the console (`/`), the map (`/map`) and Settings (`/settings`), and uses the hosted model.
7. **Ask a question in the console.** Not yet run on Databricks. Needs a person to sign in to Confluence in a browser the first time.
8. **Save sources on Settings and press Test connection.** Run on a dev workspace 2026-12-07 for the Atlassian account, Confluence and Jira (not for GitHub).
   Save the Atlassian account (site URL, email, read-only API token), the spaces or projects and the repositories.
9. **Press Build on the Settings page, or run the job:** `databricks bundle run kb_refresh -t dev -p <profile> --var ...`.
   Both start the same job `kb-refresh` (`build_graph`; the `pre_embed` task was removed 2026-12-17, map only). Run from Settings on a dev workspace 2026-12-07:
   `build_graph` succeeded and the app served the new graph; `pre_embed` failed because the secret `KB_PREEMBED_TOKEN` is not set
   (since 2026-12-08 the code skips instead of failing; not yet run on a workspace).
10. **Success looks like this.** Not yet seen: the job run ends `SUCCESS`; the Settings page says the refresh finished;
    `GET /api/health` on the app shows `graph: true` and `graph_stores_content: false` (`vectors` is `false` on the app: no vector file).
11. **Give each worker agent's service principal `CAN USE` on the app;** agents sign each request (see the contract above). Not yet run.

Two lessons from the 2026-12-02 deploy (both already fixed in `databricks.yml`):

- The repository's `.gitignore` drops `dist/`, and a bundle sync follows `.gitignore`. Without
  `sync.include: [dist/**]` the bundle uploads no app code and no wheel.
- The bundle's `config.env` **replaces** the `env` list in `app.yaml`; it does not merge. Every environment variable
  therefore lives in `databricks.yml`, and `app.yaml` holds only the start command and the health check.

Roll back. Not yet run.
- Stop the schedule: `databricks bundle destroy` removes everything the bundle made (it asks first), or pause the job in the UI.
- Bad graph: a failed build or a tripped guard leaves the published graph unchanged. To undo a published one see
  "Graph history and rollback" below (job `kb-rollback`; the app picks the file up on its next 300-second poll).
- Bad deploy: check out the previous commit and redeploy: `git checkout <previous commit> && ./build.sh && databricks bundle deploy -t <target> -p <profile> --var ...`.
- Remove the app's write on sources: `databricks secrets delete-acl kb-sources <service_principal_client_id>`.
- Remove a saved Atlassian account: Disconnect on the Settings page (deletes its token from the scope).

### Operations (added 2026-12-08; none of it has run on a real workspace)

Graph history and rollback. Before `build_graph` overwrites `graph.db` the previous published file is
copied to `<volume>/history/graph-<UTC stamp>.db` (copies from before map only hold bodies: see "Map only" above); the newest 10 are kept (`--keep`, or env `KB_HISTORY_KEEP`).
If that copy fails the task fails and nothing is overwritten. The sidecar `graph.state.db` (verdicts, drafts, the change-history snapshot) is
pulled before each build and published after it (WAL folded in first, so it is one complete file), and versioned the same way as
`history/graph.state-<same stamp>.db`. Rolling back a graph restores the state file of the same build when one was kept, else the graph
only (the output says so). The first run has nothing to pull and is the history baseline. Nothing on the deployed app writes verdicts
(read-only map, review routes 404), so the file carries history and any verdicts imported from elsewhere. To roll back run the job `kb-rollback`
(`databricks bundle run kb_rollback -t <target> -p <profile> --params restore=`), read the version names in the task output, then
run it again with `--params restore=graph-<stamp>.db`. The file it replaces is itself kept first. The same command works anywhere
`/Volumes` is mounted: `python -m kb.ops_checks --volume /Volumes/<c>/<s>/kb_assets --restore <name>`.
The history code treats the volume as a normal folder (`/Volumes/...` on job compute); the rest of the job reaches it with the SDK.
That the job's compute has `/Volumes` mounted is documented but not yet seen here.

The pre-embed vector step (`jobs/precompute.py`) is no longer in the bundle. It stored vectors of page bodies, which map only forbids.
Its script refuses to run on Databricks and still works locally.

Job `kb-ops` (hourly at :30; tasks are independent; any failure fails the run and emails `alert_emails`):
`graph_fresh` (graph.db missing or over 3 hours old, or the Atlassian token expiry entered on Settings within 14 days), `audit_alerts`
(`kb.audit_alerts` over `<audit volume>/audit/`), `audit_retention` (below). Failure emails for all three jobs go to the variable
`alert_emails` (a list; empty = nobody). Set it in the target's `variables:` block, for example `alert_emails: [<address>]`.
The run-as identity needs READ on the sources scope and READ_VOLUME on the asset volume (graph_fresh), and READ_VOLUME + WRITE_VOLUME on
the audit volume (the retention task moves files).

Audit layout. Each app start writes `audit-YYYYMMDD-HHMMSS-<id>.jsonl` on its local disk and the refresher uploads it every 300 s (and once
at a clean exit) to `<audit volume>/audit/<app name>-audit-YYYYMMDD-HHMMSS-<id>.jsonl`: a restart adds a file, never replaces one, and each
file verifies on its own. Old-style `<app>-audit-YYYYMMDD.jsonl` files are still read. `kb.audit_alerts` expects `audit-*.jsonl` in one
folder, so `--audit-alerts` links the uploaded files under such names in a temp folder first. Still lost: events since the last upload when
the app is killed (up to 300 s); the Lakebase-backed log is the durable option and is not deployed or read here. Not yet run on a real workspace.
Retention: `python -m kb.ops_checks --archive-audit <audit folder> --retention-days 365` (default 365, refuses under 30) verifies each file
older than that (by the date in its name) with the hash-chain check and moves it to `audit/archive/`; a file that fails verification is left
in place and the task fails. Nothing is deleted.

### Observability (added 2026-12-24; tested locally only, not yet on a workspace)

- **Log line.** Each `/api/read` and console question writes one JSON line to stdout (Databricks Apps keeps the app's
  stdout in its Logs tab): `{"event": "kb_request", "request_id", "route", "status", "outcome", "agent" or "caller",
  "user_hash", "sources", "ms", "stages", "counts"}`. `outcome` is `answered`, `question_back`, `not_found`, `refused` or
  `error`. Identities are the same 16-character hashes the audit log uses. The line never holds the question, titles,
  page or ticket text, URLs or tokens (a test checks this: `tests/test_obs.py`).
- **Audit link.** Every audit entry written during a request carries `"request": "<id>"`, so the log line, the audit
  records and the response share one id.
- **Metrics.** `GET /api/metrics` (above): `kb_requests_total{route,outcome}`, `kb_model_calls_total`,
  `kb_model_failures_total`, `kb_live_calls_total`, `kb_pages_read_total`, the latency histogram `kb_request_seconds`
  and `kb_process_start_time_seconds`. `GET /api/health` shows the key numbers under `requests` (total, by outcome,
  model failures, p50 and p95 in ms read from the histogram buckets, so an upper bound; `null` when there are no
  requests or the value is above 120 s). **Counters are per process and reset when the app restarts.** The app runs one
  process, so they cover all traffic since the last start.
- **Console.** Under each answer, "How this was answered" shows the request id, each stage with its milliseconds, and
  the counts.

### Production (target `prod`; not validated, not deployed)

`prod` has `mode: production`, the jobs' schedules unpaused and `run_as` the service principal in `run_as_sp` (no default: validation fails
until it is given; `admins` also has no default). Give that principal: READ on scopes `kb-service` and `kb-sources`, READ_VOLUME + WRITE_VOLUME
on the asset volume, WRITE_VOLUME on the audit volume. Validate before deploying:
`databricks bundle validate -t prod -p <profile> --var catalog=<catalog> --var schema=<schema> --var admins=<sign-in> --var run_as_sp=<application id>`.
`alert_emails` is a `type: complex` variable and `production` mode needs a `workspace.root_path`: both written from the documented bundle syntax, not yet validated.

Per-agent keys (manual steps; no target-level secret override is written because it is not certain how a bundle merges the app's `env` and
`resources` lists). After `bundle validate` works, add to the app in the `prod` target, by hand:
1. `databricks secrets put-secret kb-service agent-keys` (a JSON object `{"<agent name>": "<its key>"}`) and `... put-secret kb-service context-key`
   (a key different from every agent's). Give each agent its own key.
2. In `databricks.yml` under `targets.prod.resources.apps.kb_service` add the two secret resources (`name: kb-agent-keys` / `kb-context-key`,
   `secret: {scope: ${var.secret_scope}, key: agent-keys|context-key, permission: READ}`) and the env entries `KB_AGENT_KEYS` / `KB_CONTEXT_KEY`
   with `value_from` those names, then check with `bundle validate -t prod` that the app's env list still holds every other entry (the
   list may replace instead of merge). Or put the entries straight into the base lists and create the secrets in every target you deploy.

### Needs the owner

- A read-only Atlassian API token (Settings page asks for it). Only the owner can create it.
- Approval to deploy, and the choice of who goes in `admins`.

### Platform facts behind the bundle

| Fact | Source |
|---|---|
| An app resource `job: {id, permission}` exists; permissions `CAN_VIEW`, `CAN_MANAGE_RUN`, `CAN_MANAGE`, `IS_OWNER`; `id: ${resources.jobs.<key>.id}` | read in docs: docs.databricks.com/aws/en/dev-tools/bundles/resources (app section); also seen in installed CLI v1.21.0 (`databricks bundle schema`) |
| `valueFrom` of a job resource is the job id; of a secret resource the decrypted secret value | read in docs: docs.databricks.com/aws/en/dev-tools/databricks-apps/environment-variables |
| App secret resource needs `scope`, `key`, `permission` (READ, WRITE, MANAGE): one key per resource | seen in CLI schema; docs page dev-tools/databricks-apps/resources lists scope and key but does not say so in words |
| Secret scope permissions apply to the whole scope, not per key | read in docs: docs.databricks.com/aws/en/security/secrets/secrets ("Permissions apply to the whole scope") |
| READ reads; WRITE adds writing; MANAGE adds changing ACLs | read in docs: docs.databricks.com/aws/en/security/auth/access-control/ ; command `databricks secrets put-acl SCOPE PRINCIPAL PERMISSION` seen in `--help` |
| An existing per-key resource shows up as READ on the whole scope | seen in workspace: `databricks secrets list-acls kb-service` lists the app's id with READ |
| `dbutils.secrets` works for workspace secret scopes in jobs | read in docs: docs.databricks.com/aws/en/security/secrets/ ; that a serverless `spark_python_task` reaches it through `WorkspaceClient().dbutils` is **unverified** |
| Job `permissions` entries: `level`, plus `user_name`, `group_name` or `service_principal_name`; levels as for the job resource above | seen in CLI schema; docs example for job permissions not found; not used here |
| App `config.env` in the bundle replaces the whole `env` list of `app.yaml` (no merge) | seen on a real deploy, 2026-12-02 |
| `KB_REFRESH_JOB_ID`, `KB_SOURCES_SCOPE`, `KB_ADMINS` are what the Settings page reads | seen in `src/kb/settings_build.py`, `settings_store.py`, `web_settings.py` |
| Settings-page calls (`secrets.put_secret`, `jobs.run_now`, `get_run`) against a real workspace | **unverified**: tested with a fake client only |

Checked on 2026-11-30 with the installed CLI: `databricks bundle validate -t dev -p <profile> --var catalog=<catalog> --var schema=<schema> --var admins=...` answers "Validation OK!" (run from a copy with stand-in `dist/` files). Without `admins` it stops, as intended.

## Verified locally

| Check | Result |
|---|---|
| KB tests (`pytest`, in `kb-service`), 2026-12-14, Python 3.12, developer machine | 615 passed, 2 skipped (592 on 2026-12-10; on 2026-11-30 the suite had 273 tests and passed on Python 3.12 and 3.11; it has grown since) |
| intelgraph tests (`pytest`, in `intelgraph`), 2026-12-14, Python 3.12, developer machine | 80 passed (76 on 2026-12-10; 45 on 2026-11-30, Python 3.11, installed from the wheel) |
| Answer regression (`eval/regression/test_answers.py`), 2026-12-14 | 15 passed |
| App run as Apps runs it (bundle folder, `app.yaml` command, platform env vars) | health OK; unknown caller / bad signature → 403; user without Atlassian token → 401 `sign_in_required` in 2.8 s (no hang) |
| Retrieval, latency, memory, fallback (verify suite) | 11/11 |

## Deployed 2026-11-30 (dev target, app only)

`databricks bundle deploy -t dev --select apps.kb_service ...`, then `databricks bundle run kb_service`.
Volume `kb_assets` (models uploaded), secret scope `kb-service`.

| Live check | Result |
|---|---|
| Start, health, model files from the volume | OK (16 files) |
| No Databricks login | 401 |
| Bad signature / hour-old request | 403 / 403 |
| Valid signed call by a mapped user, no Atlassian token | 401 `sign_in_required` in 3.1 s |

- The first deploy left the policy file out and the app, failing closed, denied every read. The policy file is now part
  of `dist/kb-service/data/`, which the bundle's `sync.include` covers (see the two lessons in "Deploy").
- That deployment gave the app `WRITE_VOLUME` on `kb_assets` for its audit chain copy, so it could also overwrite
  the graph, vectors and models.

## Deployed 2026-12-02 (dev target, the whole bundle)

The app runs with the console, the map and Settings; its model is a hosted serving endpoint; the job `kb-refresh`
exists with its schedule paused (development target); the `kb-sources` scope exists and the app has `WRITE` on it.
Not yet proven there: a console question answered end to end (needs a person's Confluence sign-in in a browser), a
graph build started from Settings with real tokens, a run of the refresh job, Test connection against a real
Atlassian site.

## Changed after the 2026-11-30 deployment (in the bundle deployed 2026-12-02; each behaviour not re-checked there)

- **Audit volume**: `KB_AUDIT_VOLUME` / resource `kb-audit` (see step 3). Create `kb_audit` before the next deploy.
- **Graph route per request**: a graph published after the app started is used on the next request, no restart.
- **User tokens**: the Atlassian token a caller passes is on local disk only while its request runs. A request
  with no token also left a file behind: the OAuth client saves its client registration at the user's token path
  before it finds nobody can sign in. That path is now removed after the request too (a local sign-in's file,
  present before the request, is left alone).
- **Replay**: a signed request (timestamp + signature) is accepted once within the 300 s window. A caller that
  retries adds `X-KB-Nonce` (or waits for a new timestamp). Kept in memory: one replica only.
- **Agentic search**: `/api/read` accepts `"agentic": true`; the `kb-llm` resource and `KB_LLM` / `KB_RERANKER` are
  in `databricks.yml`.
- **Job secrets**: read by the task scripts from the secret scope (see step 3 and "Not verified yet").

## Not verified yet

- **A console answer on a deployed app (status 2026-12-24).** The Atlassian organisation only lets listed domains
  receive a person's sign-in, and the app's domain is not listed. Each person reads only under their own sign-in
  (`KB_SHARED_READ` is refused on a deployed app), so until an Atlassian admin lists the app's address no console
  question is answered from Confluence there.
- **Code lines per person on the deployed app.** The live code search greps local checkouts; the deployed app has none,
  so code reaches a person only as map rows filtered by their code-host token, not as code lines read for them.
- **Throughput.** The app runs one worker process. The hosted model endpoint stalls (about 60 s) beyond about 3
  concurrent calls, so a burst of questions that all call the model queues behind it. Not load-tested on the workspace.
- **Observability** (request id, log line, `/api/metrics`): tested locally only.
- **A real Confluence read and `/api/guard` on the deployed app**: need a user's Atlassian token.
- **kb-refresh job: created, never run.** It reads the sources the Settings page saved (`--sources-scope`), which need a
  read-only Atlassian credential. Until it runs there is no graph or vectors: keyword search only.
- **Settings page on Databricks**: the scope ACL step was run (2026-12-02). Saving a token to the scope, starting the job and
  Test connection from the deployed app have not been run against a real workspace.
- **Job secrets on serverless: not run.** The scripts call `WorkspaceClient().dbutils.secrets.get(scope, key)`
  (in a job: the runtime's `dbutils`). Read in the docs: `dbutils.secrets` is supported in jobs; the job-level
  "environment variables" feature that can hold `{{secrets/scope/key}}` is Beta, needs an admin preview switch and
  serverless environment version 5 (this bundle uses 2), so it is not used. Assumed, to prove on the first run:
  that `dbutils` is reachable this way from a serverless `spark_python_task`.
- **`kb-audit` resource**: `bundle validate` accepts it; that `valueFrom` yields the volume path for a second
  volume as it does for `kb-assets` is unproven until deployed.
- **Serving endpoint from the app: deployed 2026-12-02; a model call from the app is not proven.** Read in the docs (Apps "Add a model serving endpoint
  resource", bundle resource reference): an app resource `serving_endpoint: {name, permission}` with `CAN_QUERY`
  ("send inference requests") grants the app's service principal; `valueFrom` gives the endpoint *name*; the
  endpoint must be READY; whoever adds the resource needs Can Manage on it; the app's own credentials are
  injected as `DATABRICKS_CLIENT_ID` / `DATABRICKS_CLIENT_SECRET`. Checked: `bundle validate` accepts the
  resource and the deploy succeeded. Assumed, to prove with the first console answer: that the SDK's default login inside the app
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

## Open decisions (owner: whoever runs the deployment)

- **Data residency**: where the vectors and graph live (a Unity Catalog volume is what the bundle uses).
- **Pre-embed identity**: the pre-embed job's read identity, which reads more pages than any one user.
- **Scan reuse**: reusing a page version's scan verdict for 24 h.
- **ClamAV on Apps**: see above.

## Browser screens: question console (`/`) and graph map (`/map`)

Two pages for people, beside the signed API. Anyone who can open the app (Databricks login, forwarded by the
Apps proxy) can open both; the console and map APIs refuse a request with no forwarded identity. They are not
HMAC-signed (a browser cannot sign): the console's posts carry a custom header instead, which blocks cross-site posts.

- **Console** (`/`, `/console`): ask a question; the page shows the graph pages picked, the evidence with relevance, the
  model's draft, the checked answer with the removed sentences and why, passes, time and tokens. It runs the same
  layer as the API, as `intake-agent`, and is audited with the asker's hashed identity. With `KB_LLM` unset it says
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
Confluence sign-in. `KB_DEV_IDENTITY` (local screenshots only) supplies an identity when no header is present; never set it in a deployed app.

## Search by meaning in the graph (check after every deploy)

Code, commits and tickets are found by meaning only if the graph file holds vectors. Until 2026-12-11 neither the refresh job nor a
build from Settings wrote them, so a deployed app matched exact words only ("attachment" never found "uploaded files") and said nothing
about it. Both write them now. `/api/health` reports `graph_sources_failed` (how many sources the last graph build could not sync; `0` = all synced; the names are on the Settings page, for admins) and `graph_meaning`: `false` means the graph in use has no vectors. After deploying a
build that has this fix, rebuild the graph once (Settings, or run `kb-refresh`); the app picks the new file up within five minutes.

## Shared read (local only)

`KB_SHARED_READ=1` lets answers fall back to the read-only Atlassian API token saved on the Settings page when the
asking user has no personal Confluence sign-in. It reads under one shared account for everyone, so it cannot coexist
with per-person access: the app refuses to start with it whenever per-person access is in force (always on a deployed
app; locally with `KB_PERSON_ACCESS=1`). The bundle no longer sets it. A dev app whose users cannot complete a personal
Atlassian sign-in therefore answers nothing from Confluence until they can. Locally, without per-person access, it still
works as before (`shared_read.py`; tested with fake HTTP only).

The Atlassian sign-in asks for read-only scopes: `read:me read:account offline_access read:confluence:agent-interface
search:confluence:agent-interface read:jira:agent-interface search:jira:agent-interface` (`confluence_connector.READ_ONLY_SCOPES`).
The two Jira scopes let a person's own sign-in list their Jira projects (what the map and the related lists may show them)
and run the live ticket search. A person who signed in before they were asked for sees "sign out and sign in again to
include Jira" in the response field `live` and no tickets.
