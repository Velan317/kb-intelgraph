# kb-intelgraph

A knowledge-base retrieval service combined with a code-and-document knowledge graph.

**Start here:** [docs/HOW_TO_USE.md](docs/HOW_TO_USE.md) (setup, tests, graph map, deploy, and known limits).

What it can and cannot do today:

- It answers questions from Confluence pages, shows the evidence it used, and checks the answer against that evidence.
- It refuses questions the pages do not answer (all 10 unanswerable questions in the measured set).
- intelgraph builds a graph linking code, commits, tickets and pages, and shows it as a local map or in the deployed app.
- It deploys to Databricks Apps as an app. The scheduled graph-refresh job is defined but has not run there yet.
- It cannot yet connect sources from a browser page, or tell a correct page from an outdated one.
- Accuracy has been measured only on a synthetic knowledge base, not on real company content.

| Folder | What it is |
|---|---|
| `kb-service/` | The KB service: graph-first and meaning-based page selection, live Confluence fetch under the user's own sign-in, security scans, ranking, evidence gate, answer check, agentic search (opt-in), documentation from code, a question console and a graph map. Deploys to Databricks Apps (`kb-service/deploy/databricks`). |
| `intelgraph/` | Builds the graph that links code, commits, tickets and pages, and serves the map. |
| `orbit-notify/` | A small fictional project used as end-to-end test material. |
| `eval/` | Question sets, checkers, test runners and recorded results. `eval/orbit/OBSERVATIONS.md` lists what was measured and what is still open. |

Client documents, credentials, logs, databases and model files are not part of this repository.
Measured results and open issues: `eval/orbit/OBSERVATIONS.md`.
