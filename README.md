# kb-intelgraph

A knowledge-base retrieval service combined with a code-and-document knowledge graph.

| Folder | What it is |
|---|---|
| `kb-service/` | The KB service: graph-first and meaning-based page selection, live Confluence fetch under the user's own sign-in, security scans, ranking, evidence gate, answer check, agentic search (opt-in), documentation from code, a question console and a graph map. Deploys to Databricks Apps (`kb-service/deploy/databricks`). |
| `intelgraph/` | Builds the graph that links code, commits, tickets and pages, and serves the map. |
| `orbit-notify/` | A small fictional project used as end-to-end test material. |
| `eval/` | Question sets, checkers, test runners and recorded results. `eval/orbit/OBSERVATIONS.md` lists what was measured and what is still open. |

Client documents, credentials, logs, databases and model files are not part of this repository.
Measured results and open issues: `eval/orbit/OBSERVATIONS.md`.
