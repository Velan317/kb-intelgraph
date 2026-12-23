# intelgraph

One graph over **code, git history, Jira, Confluence, pull requests and review comments, Jenkins
builds, Gerrit changes, and Slack/Teams decisions**, kept current by webhooks. It is served three
ways from one process:

- **People** use an Obsidian-style map.
- **Agents** (LangGraph, Claude Code, any MCP client) use MCP.
- **Code** uses a REST API with an OpenAPI spec.

Every link says where it came from: **EXTRACTED** (read from a source) or **INFERRED** (a guess
with a confidence and evidence). How accurate the graph is gets measured on every build, not
assumed.

If Jira or Confluence isn't available, features are derived from the code alone. They can be
drafted into epics, stories and pages, which are published only after a person approves them.

## Install

```bash
pip install "intelgraph[all]"   # server (MCP, HTTP) + calls (Jedi). Python 3.11 or 3.12
# extras: mcp (stdio MCP only) · server · calls · embed (local embeddings) · dev
```

Graphify (tree-sitter) parses the code with no LLM calls. Nothing is written to the repos it reads.

## One person, one machine

```bash
intelgraph build --repo ../payments --repo ../kit --guard          # code + git history + owners
intelgraph build --repo . --jira-url https://x.atlassian.net --jql 'project = PAY' --space ENG --incremental
intelgraph ui                                                      # map on http://127.0.0.1:8740
intelgraph serve                                                   # MCP over stdio (Claude Code plugin)
intelgraph features | card F | search T | impact NODE | owners NODE | changes --since 2026-11-01 | stale | accuracy
```

Live builds (incremental or not) also list the pages and issues that still exist and remove the ones deleted at the source (Jira only for the configured `--project-keys`). If a listing fails or comes back empty, nothing is removed and the build report says why. Builds from `--jira-json` / `--confluence-json` never remove anything.

## A team: the central server

```bash
intelgraph --config intelgraph.toml user add ann --role admin,review,approve
intelgraph --config intelgraph.toml user add ci  --role admin            # CI export only
intelgraph --config intelgraph.toml user add viv --allow code:agent-kit,jira:PLAT
intelgraph --config intelgraph.toml central
```

`examples/intelgraph.toml` is a full config. It lists the repos, Jira, Confluence, Jenkins, Gerrit,
Slack and Teams sources, plus the schedule and write-back settings. `deploy/` has a Dockerfile and a systemd unit. Run it behind
HTTPS, because tokens travel in headers and cookies.

One process serves everything:

| Path | What |
|---|---|
| `/mcp` | MCP (streamable HTTP) for agents |
| `/api/...` | REST; the spec is at `/openapi.json` |
| `/hooks/<source>` | webhooks |
| `/` | the map (open `/?token=…` once; a cookie keeps you signed in) |
| `/healthz` | liveness |

**Staying current:**
- **Webhooks** apply a change within seconds. Each update touches only the issue, page, PR, build
  or repo that changed (one repo rebuilds in about 15–20 s), then relinks.
- **Polling** every `poll_minutes` covers sources without webhooks, and fetches only what changed
  since the last sync.
- **A nightly full rebuild** catches deletions. It is guarded: if any source shrank by more than
  30%, or any link type lost more than 30% of its links, nothing is published and the last good graph
  stays live (`--force` publishes anyway).
- **A listing that looks wrong deletes nothing.** If a source's listing fails, is empty, or would
  remove more than 30% of a source with 50 or more items, no item is deleted and the build report
  shows it under `reconcile_skipped`.
- **A failed source is recorded, not hidden.** Failed sources are stored in the graph as
  `source_errors`, the build report says `degraded`, and the server's `/health` lists them.
- **Empty code extraction keeps the repository.** If extracting a repository's code returns nothing,
  the nodes already in the graph stay (reported under `code_errors`). If the code really was all
  removed, force a rebuild.
- **Your work is kept separately.** Reviewer verdicts, drafts and change history live in
  `graph.state.db`, so no rebuild ever loses them.

| Webhook | Secret (env) | Verified by |
|---|---|---|
| `/hooks/github` (push, pull_request, review events) | `INTELGRAPH_GITHUB_SECRET` | `X-Hub-Signature-256` |
| `/hooks/jira` (issue created/updated/deleted) | `INTELGRAPH_JIRA_SECRET` | `X-Hub-Signature`, or the `X-Intelgraph-Secret` header from Automation |
| `/hooks/confluence` (Automation "send web request" with `{"page": {"id": "{{page.id}}"}, "event": "..."}`) | `INTELGRAPH_CONFLUENCE_SECRET` | `X-Hub-Signature` or `X-Intelgraph-Secret` |
| `/hooks/jenkins` (`curl` in a pipeline `post` step: `{"job": "...", "number": N}`, or the Notification plugin) | `INTELGRAPH_JENKINS_SECRET` | `X-Intelgraph-Secret` |
| `/hooks/gerrit` (webhooks plugin) | `INTELGRAPH_GERRIT_SECRET` | `X-Intelgraph-Secret` or `?secret=` |
| `/hooks/slack` (Events API, `message.channels`) | `SLACK_SIGNING_SECRET` | Slack signature, at most 5 minutes old |

A webhook with no secret set is switched off. The server only takes ids from a payload; it
re-reads each item from its source with its own read-only credentials:
- `ATLASSIAN_EMAIL` + `ATLASSIAN_API_TOKEN`
- `GITHUB_TOKEN`
- `JENKINS_USER` + `JENKINS_TOKEN`
- `GERRIT_USER` + `GERRIT_HTTP_PASSWORD`
- `SLACK_BOT_TOKEN`
- `MS_GRAPH_TOKEN` (Teams is polled, not pushed)

**People and access:**
- Each person gets their own token, stored only as a hash.
- `--allow` limits what a person sees, by access prefix, for example `code:payments`,
  `jira:PAY`, `confluence:ENG` or `chat:slack:C123`. The limit applies to the map, REST and MCP
  alike.
- Roles:
  - `read`: everything visible to them
  - `review`: record ✓/✗ verdicts
  - `approve`: publish drafts
  - `admin`: trigger syncs, upload traces, export the graph
- `INTELGRAPH_TOKEN` is a single shared admin token for one-person setups.

**Alerts** go to Slack or Teams (`INTELGRAPH_ALERT_WEBHOOK`) when:
- a repo starts or stops depending on another repo
- a spec page goes stale
- import accuracy drops, or a gold-set check fails
- a Jenkins build fails
- in CI, a PR reaches other repos or open epics

## Agents

**MCP from LangGraph** (`examples/langgraph_mcp.py`):

```python
client = MultiServerMCPClient({"intelgraph": {"transport": "streamable_http", "url": "https://host/mcp",
                                              "headers": {"Authorization": f"Bearer {token}"}}})
agent = create_react_agent(model, await client.get_tools())
```

**MCP from Claude Code:**
`claude mcp add --transport http intelgraph https://host/mcp --header "Authorization: Bearer $T"`,
or install the plugin in `plugin/` for a local stdio server.

**REST:** `examples/langgraph_rest.py` wraps the endpoints as LangChain tools. Both examples have a
`--check` mode that runs a LangGraph graph against the server with no model.

**MCP tools:**
- `list_features`, `feature_card`, `search`, `neighbours`, `path`, `impact`, `source`
- `owners`, `changes`, `stale_docs`, `accuracy`
- `draft_artifacts`, `propose_drafts`, `list_drafts`
- `review_queue`, `record_verdict`

Every tool takes `max_tokens`, and every call runs with the caller's access list and roles.
Agents can propose drafts but cannot approve them.

**REST:** `GET /api/{features, card, search, node, neighbours, impact, path, source, draft, owners,
changes, stale, accuracy, review, drafts, me, graph, expand}`; `POST /api/{feedback, tune, drafts,
drafts/decide, sync, traces}`; admin `GET /api/{jobs, export}`.

## The map

`intelgraph ui` runs it locally; the central server serves it too.
- **Shapes and colours:** type is shape plus colour, with code blue, Jira orange and Confluence
  aqua. Only three hues are used, the most that pass a colour-blind check when every pair can sit
  side by side. Solid links were read from source; dashed links are inferred.
- **Moving nodes:** drag a node and it stays where you drop it. **Unfreeze** releases dropped
  nodes.
- **Panels:**
  - **Accuracy:** the measured figures.
  - **Review:** inferred links, either most-uncertain first (for tuning) or a random sample (for an
    unbiased precision figure).
  - **Changes:** what moved over 1, 7, 30 or 90 days, including new or dropped cross-repo
    dependencies, highlighted on the map.
  - **Drafts:** propose, then approve or reject.
- **On each node:** Impact, Path to…, Local graph, Expand symbols, Source, and Draft tickets.
  Owners and stale-spec warnings show on the node.
- PRs, review comments, builds, Gerrit changes and chat messages are filters, off by default.
- **One repository:** `/map?repo=<name>` (the per-repository tab) also shows the Jira issues that belong to that repository's features. Fitting the view keeps nodes clear of the side panels. A commit is tied to a ticket by the ticket key in its commit message, so a repository with no git history shows no commits. Pull requests need a GitHub repository and `GITHUB_TOKEN` in the central config.
- The page loads nothing from the internet (force-graph 1.51.4, MIT, is bundled).

## Search by meaning

`locate` matches words (BM25 over titles, names, text). A request worded differently from the code or commit it needs ("upload
feature" vs `ingest_attachment`, or "read files sent with a conversation") finds nothing that way. Optionally the build also keeps
one vector per findable thing in the graph file (table `vectors`; `meta` keys `vec_model`, `vec_dim`, `vec_stamp`), and `locate`
adds the nearest ones as extra seeds, with the reason "close in meaning (0.74)". Link-following, access-list checks and
bucketing apply to them unchanged: a hidden page or ticket is never returned, named, or used as a stepping stone.

- **What is embedded** (map data only, by default): code symbols and files (kind + name split into words), commit subjects, pull requests,
  tickets and pages (title; a page's with its space name). Passages of bodies only in a graph that keeps content (below).
- **Map only (default).** The graph keeps ids, titles, space names (`space:<key>` nodes, pages `in_space`), links, names, paths,
  authors, dates and status, never a page body, ticket description, commit/PR/review/chat body or code comment; `Store.add_node` drops
  them whatever a loader passes (`store.map_form`). `INTELGRAPH_STORE_CONTENT=1` (or `Store(content=True)`) keeps them in a private
  local graph; refused on Databricks. `index_body = false` narrows a content graph further per source. A build over a graph that
  holds content strips it (`content_stripped` in the report); `confluence_pages_without_url` counts pages with no link.
- **Incremental:** a hash of each text is kept; a build re-embeds only changed nodes and deletes vectors of nodes that are gone.
  The build report has `vectors: {embedded, kept, removed, total}`, or `skipped` with the reason when there is no embedder (not an error).
- **At lookup:** the request (filler words removed) is embedded once; cosine against the vectors, floor 0.68 (tuned on a small sample:
  right answers 0.69-0.80, unrelated nearest 0.52-0.65, so re-tune on real data). The matrix is loaded once per graph version.
  No vectors, vectors from another model, no embedder, or no cached model: exactly the word-only lookup.
- **It needs, on both sides:** `fastembed` installed (`pip install 'intelgraph[embed]'`; the `[all]` extra does not include it),
  and `INTELGRAPH_EMBED=local` or `KB_EMBEDDING_BACKEND=local` set, with model `BAAI/bge-small-en-v1.5` in `KB_MODEL_CACHE`
  (default `~/.cache/kb-models`, the KB service's cache). The build may download the model once; a lookup never downloads.
- **Locally (`./demo.sh`):** the graph build there has no `fastembed` (`[all]`). Install `intelgraph[embed]` in `.venv/graph` and rebuild with
  `INTELGRAPH_EMBED=local`; the service (`KB_EMBEDDING_BACKEND=local`, cache reused by `demo.sh`) then searches by meaning.
- **Databricks:** the job installs the wheel; vectors are built only if its environment has the `embed` extra, the variable, and
  network or a cache for the model (not verified). The app copies `embed.py` and has `fastembed` in `requirements.txt` and
  `KB_EMBEDDING_BACKEND=local`, but a lookup needs the model files in `KB_MODEL_CACHE`; with none synced it stays word-only
  even though the graph carries vectors. An operator must place the `BAAI/bge-small-en-v1.5` files there (the volume sync).

## Accuracy, measured

`intelgraph accuracy`, `/api/accuracy` and the **Accuracy** button report several independent
measures. On the seven agent repos (2026-11-20):

| Layer | How it's checked | Graphify alone | In the map |
|---|---|---|---|
| Imports between files (440 Python files, 1,088 imports) | Python's own `ast`, every file, every build | precision 100%, recall 96.1% | 100%: all 42 missed imports filled in (lazy imports, `from pkg import submodule`) |
| Function calls (17,036 call sites) | Jedi (type-aware), every build when `jedi` is installed | precision 99.5–100% across repos, recall 60–80% | 1,669 missed calls added; 5 wrong links found (e.g. `importlib.metadata.version` linked to a method named `version`) and downgraded to inferred, with the reason |
| Calls that really happen | `intelgraph trace -- pytest` in the repo's own environment (one repository's full test suite) | 725 observed links: 402 already in the graph confirmed, 24 inferred links promoted, 299 added (dynamic dispatch, callbacks), 44 never fired between functions that both ran | |
| Hand-checked facts | a hand-written fact file run with `intelgraph eval` (the one used here covers private repositories and is not in this repo), 14 checks, including cross-repo impact through pinned versions | 14/14 | |
| Inferred links (about 9% of all links) | ✓/✗ reviews. Random-sample reviews give precision with a 95% interval; `intelgraph tune` sets per-method thresholds from all reviews (default target 90%) | not yet reviewed | |

**Repos read from GitHub without a clone** (`remote = true`, or `build --remote OWNER/REPO`):
measured against the local graph of the same commit on three private repos (2026-11-23):

| | Read from GitHub (Python `ast`, in memory) | Local (Graphify + checks) |
|---|---|---|
| Files | 44/44, 56/56, 74/74 | |
| Functions and classes | 91–96% (nested functions are not listed) | all |
| Imports between files | precision 100%, recall 100% (426 imports) | the reference |
| Calls | precision 97.7–99.4%, recall 66–70% of the Jedi-checked calls | the reference |

The example-website (TypeScript, read the same way): all 535 imports between its code files resolve,
through the `@/*` alias; there is no second parser to score them against.

JS/TS and Go imports are scored the same way by `imports.py` (a regex reader, not a full parser).
They are tested on fixtures, but no JS or Go repo of yours has been measured.

**Pinned versions** (Python wheels, npm tarballs, Go `vendor/`): a repo that pins an older version
of another repo resolves its imports and calls to that exact version, kept as a separate
`repo@X` snapshot. On your repos, Deployment, DVA, Release Impact and Vulnerability resolve to kit
2.2.3, and Requirement and Test Case to 2.4.0.

## What's in the graph

| Source | Nodes | Links |
|---|---|---|
| Code (Graphify, plus the import and call checks) | `repo:`, `file:`, `code:`, `community:`, `module:` | imports, calls, inherits, uses, contains |
| git | `git:` commits | touches files, mentions Jira keys |
| CODEOWNERS + git authors | owners and contributors on each file, rolled up per feature | |
| Blame (local `git blame`, or GitHub's GraphQL blame for remote repos) | `main_author`, `last_changed_by`, `last_changed_at` on every file, function and class | |
| Databricks (Git folders, jobs, serving endpoints, apps, served models) | `dbx:` with `created_by` | checks_out / runs / deploys → repo, at_commit → the deployed commit, runs → files, serves → models |
| Jira (+ the development panel) | `jira:` (reporter as `created_by`, assignee, created/updated) | child_of, issue links, implemented_in → commits and PRs |
| Confluence | `conf:` (creator and last editor, by name; last-edited time; code references) | specifies issues, names_code (files and functions in code blocks) |
| GitHub PRs | `pr:`, `review:` comments | touches, includes commits, mentions keys, comments_on files |
| Jenkins | `build:` (result, time) | built commit, touches files, mentions keys |
| Gerrit | `change:`, `review:` | touches, includes, mentions, comments_on |
| Slack / Teams | `msg:` (only messages naming a ticket or a file; decisions flagged) | mentions, names_code |
| Linker | `feature:` (one per epic, or a draft per source folder) | anchored_to, specified_by, implemented_by (EXTRACTED chains first, then inferred matches) |

**Who made each object:** `owners` (MCP) / `/api/owners?id=` answers for any node: a function,
file, ticket, page, PR, commit or Databricks job, using the same field names everywhere
(`created_by`, `main_author`, `last_changed_by`, `last_changed_at`, `assignee`, `author`). Blame
gives who last touched each line, so a function's "author" is who wrote most of its current lines,
not necessarily who first created it. Jira's last editor needs the changelog and is not read.

**Stale specs:** a page is flagged when, since it was last edited, its code took at least 5
commits, or at least 30% of its files changed. The flag shows on its card, the map, `/api/stale`
and alerts.

**History:** every build is diffed against the previous one (`changes`), so you can ask "what
changed this week" or "when did X start depending on Y" (`changes --src-repo X --dst-repo Y`).

## Write-back (approval required)

Drafts come from `draft()` (epic, stories, spec page with evidence ids) or from an agent's own text.
They wait as **proposed** until someone with the `approve` role approves them; then each one is
created on its own.

Write-back is off unless all of these are set:
- `INTELGRAPH_WRITEBACK=1`
- `[writeback] enabled = true`
- a separate write account: `ATLASSIAN_WRITE_EMAIL` and `ATLASSIAN_WRITE_TOKEN`

The read-only sync account is never used for writes. While write-back is off, approving records
the decision and shows the exact request that would have been sent.

## GitHub templates

- **`templates/code-repo/.github/workflows/intelgraph.yml`:**
  - fails a PR whose title and branch have no Jira key
  - comments with the PR's impact (files, features, downstream features, other repos), editing the
    same comment on every push
  - optionally alerts
  - gets the graph from the central server (`INTELGRAPH_SERVER` + `INTELGRAPH_CI_TOKEN`, via
    `/api/export`) or from the GitHub-only hub
- **`templates/hub/`:** a serverless alternative. A GitHub Actions hub rebuilds on dispatch, every
  15 minutes and nightly, and publishes `graph.db` as a release asset. `intelgraph import-graph`
  loads that file into a running server's graph in place.

## Modules

| Module | Job |
|---|---|
| `store.py` | SQLite (WAL) graph + separate state file (verdicts, drafts, history) |
| `code.py`, `versions.py`, `imports.py`, `audit.py`, `calls.py` | code graph, pins, JS/TS/Go imports, import audit, call audit + runtime traces |
| `gitlog.py`, `owners.py`, `jira.py`, `confluence.py`, `github.py`, `cisources.py`, `chat.py`, `databricks.py` | sources (owners also does blame) |
| `remote.py` | map a GitHub repo through the API, no clone (Python and JS/TS) |
| `link.py`, `stale.py`, `cards.py`, `generate.py`, `history.py` | features, review queue + tuning, stale specs, cards, drafts, change log |
| `api.py`, `ui.py`, `server.py`, `mcp_server.py` | one API implementation; local map; central server; MCP tools |
| `jobs.py`, `webhooks.py`, `sources.py`, `config.py`, `users.py`, `alerts.py`, `writeback.py` | worker + scheduler, webhooks, syncs, config, people, alerts, approval-gated write-back |

## Tests

80 tests, run with `pytest`. They cover:
- real Graphify and git end to end
- pinned Python, npm and Go versions; JS/TS and Go imports across repos
- the Jedi call check and runtime traces
- history, alerts, owners and stale specs
- PRs, Jenkins, Gerrit, chat and the Jira development panel loaders
- the review queue and tuning
- remote (no-clone) repos, Python and TypeScript; the full ticket → page → code → Databricks chain
  with the author of every object
- the central server: tokens, roles, access lists, cookie sign-in with CSRF guard, signed webhooks,
  job worker, write-back approval, graph export
- MCP over HTTP with a real client, and MCP over stdio

## Not verified against real services

- **Atlassian, GitHub, Jenkins, Gerrit, Slack and Teams:** run against recorded payload shapes and
  tests only, not against real sites. The Jira development-panel endpoint is undocumented.
  Write-back to Jira and Confluence has never been run live. **Databricks** has only been run on
  recorded payloads (no valid workspace login here); field names follow the public REST docs.
- **Network exposure:** the central server has only been run on localhost; binding to the network
  was not tested here.
- **Precision of inferred links:** the random-sample review hasn't been done, so it is unknown.
- **Speed:** one request at a time per server (one SQLite connection under a lock). Fine for a team;
  not load-tested.
