# kb-intelgraph

kb-intelgraph answers questions from a team's Confluence pages for people and for AI agents. It does not copy the pages into a search index: it keeps only a map (a graph of ids, titles, links and section headings of code, tickets and pages), uses it to pick a few pages, reads them live under the asking person's own Confluence sign-in, and shows the passages it used. It works out what each request is about (a documentation question, a development request, a "where is it" question, or too vague) and shows matching code, commits and tickets from the graph beside the pages. It checks every sentence of the answer against those passages, and it refuses when the pages do not hold the answer.

```
 build time (hourly job, or "Build" on the Settings page)
   GitHub  Jira  Confluence --> intelgraph build --> graph.db (the map only: no page, ticket or code text)
 question time (one request id: response, log line, audit entries)
   question --> authorise --> the person's own rights --> what is it about (subject, kind)
            --> pick pages (graph + meaning + live searches) --> one batch of live reads as the person
            --> scan --> rank in memory + evidence gate --> page trust
            --> model writes an answer --> answer guard --> audit log
            --> checked answer with sources, a question back, or "not found" with the reason
```

## Quick start (2 minutes, no accounts)

```sh
./demo.sh
```

Then open http://127.0.0.1:8780/ (console), `/map` (graph map) or `/settings`. The demo builds a graph from the fictional sample project in `orbit-notify/` and its page and ticket export in `eval/orbit/`, then serves the service on your machine, signed in as `demo@local`. It reads the sample pages from a file instead of Confluence. To get written answers, set a model first, for example `KB_LLM=databricks:<serving endpoint> ./demo.sh` or `KB_LLM=ollama ./demo.sh` for a local Ollama model (see `docs/HOW_TO_USE.md`). Without a model the console shows the evidence and says no answer was written. The first run needs Python 3.12 (`python3.12`, or set `PYTHON`) and installs two virtual environments under `.venv/`.

Two recordings, both without sound:

- [docs/explainer.mp4](docs/explainer.mp4) (6 minutes, captions): what it is, the screens, how the graph is built, how a question is answered, how agents connect, a small local load test, and what is proven and not yet.
- [docs/demo.mp4](docs/demo.mp4) (2 minutes): the console with a model-written answer, the graph map and Settings.

## What is in each folder

| Folder | What it holds |
|---|---|
| `kb-service/` | The service: a FastAPI app with the question console (`/`), the graph map (`/map`), the Settings page (`/settings`) and the signed agent API (`/api/read`, `/api/guard`, `/api/health`). Deploys as a Databricks App from `kb-service/deploy/databricks/`. |
| `intelgraph/` | Builds one SQLite graph of code, Jira tickets and Confluence pages, and serves its own map with one window per repository. |
| `orbit-notify/` | A small fictional repository used as sample data. |
| `eval/` | Question sets, the scorer and recorded results. `eval/README.md` has the table of sets, how to run each and the latest numbers: `eval/requests/` (fictional requests: sample, held-out, reworded) and `eval/manual/` (questions on a public NIST manual). |
| `docs/` | `HOW_TO_USE.md` (task guide), `DATA_FLOW.md` (what travels and rests where), `THREAT_MODEL.md`, `RUNBOOK.md`, and `solution.html` (the full solution document). |
| `demo.sh` | The one-command local demo. |

## Run the tests

There are two virtual environments because the two halves pin different versions of the `mcp` package. `demo.sh` creates them as `.venv/kb` and `.venv/graph`; the commands below create them by hand.

```sh
# service
python3.12 -m venv .venv/kb && .venv/kb/bin/pip install -r kb-service/requirements-dev.txt
cd kb-service && ../.venv/kb/bin/python -m pytest

# graph builder
cd .. && python3.12 -m venv .venv/graph && .venv/graph/bin/pip install -e "./intelgraph[all,dev]"
cd intelgraph && ../.venv/graph/bin/python -m pytest
```

In an activated environment these are `cd kb-service && pytest` and `cd intelgraph && pytest`. If ClamAV is installed on your machine its daemon must be running for the service tests, or the run stops with a message that says how to start it or how to run without it. `.github/workflows/tests.yml` runs the same two commands in CI; it skips `tests/test_reranking.py` because that test downloads models. `.github/workflows/quality.yml` scores the sample (gate 90%) and held-out (gate 75%) request sets weekly with the local re-ranker, map-only, and fails on any answer from another product's page; the reworded set runs as a report because it fails today (17/30, 2 wrong-product answers on 2026-12-24). It has not been run in GitHub Actions yet.

## Since 2026-12-17

- **Map only.** The graph keeps ids, titles, space names, links, file paths, symbol names, authors, dates, status and each page's own section headings. No page, ticket, commit, review or chat text, and no code. A deployed app refuses a graph that holds any. Text is read live per question and held in memory for that question only.
- **Live search.** At question time, nothing stored: the live page search (30 pages read by default, `KB_READ_PAGES`), up to 3 model-written searches (opt-in, `KB_MODEL_SEARCHES=1`), a ticket text search under the person's token, and a code search of local checkouts.
- **Per-person access.** Each person sees only what their own Atlassian sign-in (read-only Confluence and Jira scopes) and their own code-host token can see, capped by what the admin opened on Settings: on the map, in answers and through the agent API. Rights are looked up once per person and reused for 5 minutes.
- **One call for agents.** `/api/read` returns the evidence, related code, changes and tickets, a question back, or a refusal, with a `request_id` and a `trace` (stages, milliseconds, counts). See `kb-service/deploy/databricks/README.md`.
- **Observability.** One JSON log line per question on stdout (no question or page text), the request id in every audit entry, metrics at `/api/metrics` (admin or signed agent) and a summary on `/api/health`. Counters are per process and reset on restart.
- **Evals.** `eval/README.md`: four sets, how to run them, the latest numbers, and a weekly CI run with the local re-ranker.

## Guides

- [docs/HOW_TO_USE.md](docs/HOW_TO_USE.md): demo, Settings page for admins, calling the agent API, troubleshooting.
- [docs/solution.html](docs/solution.html): what it is, why it is built this way, how, where, when, who, security controls, measured results, limits. Open it in a browser.
- [kb-service/deploy/databricks/README.md](kb-service/deploy/databricks/README.md): deploy steps and the API contract.
- [eval/orbit/OBSERVATIONS.md](eval/orbit/OBSERVATIONS.md): measurements and open items.

## Status

Proven (seen working):

- The service and the graph builder pass their tests locally.
- The local demo runs end to end on the fictional sample data.
- On a Databricks development workspace (2026-12-02) the bundle deployed: the app runs with the console, the map and Settings, using a hosted model serving endpoint. The job `kb-refresh` and the Settings secret scope were created and the app was granted write access to that scope.
- On the same workspace (2026-12-07), from the Settings page of the deployed app with a real Atlassian API token: the sources were saved, "Test connection" passed for Confluence and Jira, and "Build" ran the job `kb-refresh`. Its graph step read one Confluence space and one Jira query live and the app then served the new graph. Its second step (`pre_embed`) failed; see below.
- On the same workspace (2026-12-08): a real build removed 14 pages that no longer existed on the site; the map hid every page and ticket title by default; the `kb-refresh` run ended in success with the vector step skipped (no `KB_PREEMBED_TOKEN`); dated copies of the graph and its state file were kept on the volume; the hourly checks job `kb-ops` ran once and passed; each app start wrote its own audit file; the agent off-switch worked through Settings.
- In GitHub Actions (2026-12-08): the tests with the answer regression check, and the dependency and code scans.
- Tests on a developer machine (2026-12-14, Python 3.12): service 615 passed, 2 skipped; graph builder 80 passed; answer regression 15 passed. The 90-request scoring below was not rerun after the 2026-12-14 changes.
- Review fixes (2026-12-14), tested locally only: `/api/read` checks with Atlassian that an agent's token belongs to the named user (not yet tried against real Atlassian); accepted signed requests are remembered in `seen.db` so the replay check survives a restart; optional signed audit log (`KB_AUDIT_NOTARY_KEY`); the code, commit and ticket lists are scanned like pages; the vector refresh keeps a retry list and purges vectors of pages no longer in the graph; the graph builder's publish guard also watches link types, skips a listing that would delete more than 30% of a source, records failed sources (`source_errors`, shown as `graph_sources_failed` on `/api/health`) and no longer wipes a repository when code extraction returns nothing.
- The scored request set `eval/requests/` (2026-12-10, 50 fictional requests, run through the real service code): word-overlap stand-in 49/50, local re-ranker 47/50, hosted re-ranker through the signed `/api/read` 49/50, hosted model that also writes and guards the answer 50/50. The rules were tuned on this same set, so these figures are optimistic; they show the mechanisms work, not what another knowledge base will score. Before the changes the same set scored 32/50, 29/50 and 33/50 on the first three modes.
- Unseen requests (2026-12-11): 40 further fictional requests the rules were never tuned on (`eval/requests/heldout.json`), written sloppily on purpose. Hosted model with answer and checker 38/40 (95%), 0 answers from another product's page; local re-ranker 30/40 (75%); a stronger local re-ranker (`BAAI/bge-reranker-v2-m3-int8`) 31/40; word-overlap stand-in 28/40 with 2 wrong-product answers. So the 90% bar is met with the hosted model as re-ranker (`KB_RERANKER=llm:<endpoint>`, what the Databricks bundle sets); the local model is a fallback for when the hosted call fails, not a supported quality level. Tests the same day: service 609 passed, 2 skipped; graph builder 76; answer regression 15.
- On Databricks (2026-12-11, dev app, sample space read with the dev-only shared key, see the deploy guide): 12 console questions answered end to end, 10 right; the two misses were sentences that drew on two passages but cited one, fixed the same day. After the graph was rebuilt with meaning vectors, requests that share no word with the code ("do not disturb window" for quiet hours) find it.
- A local Locust load test (2026-12-08, one process, sample pages, no model): no errors at 1 to 100 concurrent agents, about 4 reads a second. See `eval/load/README.md` for the conditions.
- The agent flow end to end on a local instance with a hosted model (2026-12-07, sample pages from a file): a signed `/api/read`, the caller's model writing an answer from the returned sources, then a signed `/api/guard`. Three answerable questions kept their answers, a sentence invented and added to each was removed, and an unanswerable question was refused.
- Measured on a lab knowledge base of 914 pages, on a blind set scored once: the right evidence reached the answer step for 39 of 40 answerable questions, 33 of 40 final answers were correct, and all 10 unanswerable questions were refused. See `docs/solution.html` for the conditions and limits.

Not yet proven:

- A console question answered on Databricks under a person's own Confluence sign-in. The Atlassian organisation restricts which domains may receive that sign-in and the app's domain is not on the list, so the Databricks runs above read with the dev-only shared key (`KB_SHARED_READ`) instead. That key is now refused in a deployed app (each person reads only under their own sign-in), so until an admin of the Atlassian organisation allows the app's address the dev app answers nothing from Confluence.
- Code lines read per person on the deployed app. The live code search greps local checkouts and the app has none, so there code shows only as map rows filtered by the person's code-host token.
- Throughput under real load. The app runs a single worker process, and the hosted model endpoint stalls (about 60 s) beyond about 3 concurrent calls.
- The request id, log line and metrics on a workspace (tested locally only).
- On the workspace: opening a source's titles on the map, a rollback with `kb-rollback`, per-agent keys, and the request limits under a real agent. These are tested locally only.
- A signed agent call on Databricks from a real agent's service principal, and a graph build that includes a GitHub repository started from the Settings page.
- Accuracy on real company content. Nothing has been measured on any: the numbers are from fictional data and one public manual (`eval/README.md`).
- Telling apart two pages that both look clean but disagree.
- A question that names no product, when two products cover the topic: it can be answered from the wrong product's page. The scored set has one such case with the stand-in ranker.
- Mapping of pull requests: no GitHub repository with pull requests has been built into a graph.

Client documents, credentials, logs, databases and model files are not part of this repository.
