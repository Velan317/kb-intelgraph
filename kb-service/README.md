# KB service

A knowledge-base service for AI agents. For a question it picks pages (graph first, then meaning, then keyword search), reads them live from Confluence under the asking user's own sign-in, scans them for threats, ranks passages, refuses when the evidence is thin, and checks the answer sentence by sentence. Callers pass a zero-trust gateway and every step is logged to a tamper-evident audit trail. It deploys as a Databricks App.

For the whole picture start at the repository `README.md` and `docs/solution.html`. This file is the module-level reference. Some tables below are older than the current code; where they disagree with `docs/HOW_TO_USE.md`, `docs/solution.html` or `deploy/databricks/README.md`, those win.

---

## 1. The one-paragraph version

Nine pipeline stages (M1–M9, numbered after the architecture diagram this was built from) take a raw document and turn it into something an AI agent can search: ingest → scan for threats → store → classify & chunk → organize & index → embed → retrieve → generate an answer (a model writes it; the answer guard checks it) → govern. A separate zero-trust security layer sits between the agent and the search index, so every query is cryptographically authenticated and authorized, not just trusted because it's "inside the network." All of it is real, tested code. The service has been deployed as an app to a Databricks dev workspace (2026-11-30 and 2026-12-02). Vector Search and Lakebase are still local stand-ins or unproven there; see `deploy/databricks/README.md` for what has and has not run.

---

## 2. Status at a glance

| Stage | What it does | Status |
|---|---|---|
| M1 — Ingestion | Pulls documents from Jira, Confluence, Git | ✅ Built & tested. At question time pages are fetched live from Confluence through the Atlassian MCP server; Jira, Confluence and GitHub are read at graph-build time by intelgraph |
| M2 — Security Validation | Malware, exploit, DLP, prompt-injection scanning | ✅ Built & tested (real ClamAV antivirus engine) |
| M3 — Bronze Storage | Stores cleared documents; routes flagged ones to a review queue | ✅ Built & tested (local files; Delta table version exists, untested against a live workspace) |
| M4 — Understanding | Classifies documents, splits them into chunks, extracts entities | ✅ Built & tested |
| M5 — Organization | Hashes, partitions, builds the keyword (BM25) search index | ✅ Built & tested |
| M1 — Uploaded files | Session-only PDF/DOCX/TXT uploads searched alongside Confluence, cited by file and page | ✅ Built & tested (2026-11-17). `kb/file_intake.py` applies the intake rules (true type, no macros/encryption/zip bombs) plus per-page text and remote-template refusal; then ClamAV + exploit scan on raw bytes, DLP + injection scan on extracted text. Scanned PDFs (no text layer) are refused — no OCR |
| M4 — chunk sizing | Paragraph chunks bounded 250–1,500 chars; headings merge into their body; fenced code kept whole | ✅ Built & tested (2026-11-17) |
| M6 — Embedding & Storage | Turns chunks into searchable vectors | ✅ Real semantic model available (`KB_EMBEDDING_BACKEND=local`: bge-small-en-v1.5, run on-machine, no content leaves it). Default stays the hash stand-in so tests run offline. On Databricks the model that writes answers is a hosted serving endpoint set by `KB_LLM` |
| M7 — Retrieval | Answers a search query by combining keyword + vector search, then a cross-encoder re-ranks the shortlist | ✅ Built & tested; re-ranker (ms-marco-MiniLM, local) returns absolute 0–1 relevance |
| M8 — Generation | The agent actually writing an answer using an LLM | ✅ Built with a **local** LLM (Ollama, qwen2.5:7b-instruct — nothing leaves the machine), behind 4 hallucination controls: evidence gate → cite-every-sentence prompt → per-sentence verification (citation, verbatim literals, judge) → enforcement (unsupported removed + disclosed, or refuse). The model is chosen by `KB_LLM` (`databricks:<serving endpoint>`, or the local Ollama model); it is called through `kb.generation.chat()` |
| M9 — Governance | Audit logging, cache invalidation, dependency tracking | ✅ Built & tested |
| Zero-Trust Gateway | Authenticates/authorizes every agent query to the KB | ✅ Built & tested |
| Databricks/Lakebase integration | Real production backends for the above | ⚠️ Deployed as an app to a Databricks dev workspace (2026-11-30, whole bundle 2026-12-02); the refresh job was created there and has not run |

**Accuracy:** no figures are quoted in this README. Results are in `eval/` in this repository (open observations in `eval/orbit/OBSERVATIONS.md`).

**Test suite:** run `cd kb-service && pytest` (the suite grows; 615 passed and 2 skipped on 2026-12-14, Python 3.12, and the run on a fresh checkout is the authority). If ClamAV is installed its daemon `clamd` must be running, or the run stops with a message; the model tests download about 150 MB of local models once unless `KB_EMBEDDING_BACKEND=hash` is set. Every module has a runnable self-check in addition to its test file.

**What would make a manager nervous, said plainly:** the Databricks side has run only as an app in a dev workspace; a console question answered end to end there, a graph build started from the Settings page with real tokens, and a run of the refresh job have not been seen. Accuracy has been measured only on a lab knowledge base, not on real company content. "Runs on a laptop and in a dev workspace" and "runs in production against real documents" are two different claims, and only the first is true today.

---

## 3. Architecture

```mermaid
flowchart TB
    subgraph M1["M1 — Ingestion"]
        A["Jira / Confluence / Git\n(graph build) + live Confluence fetch"]
    end
    subgraph M2["M2 — Security Validation"]
        B["Malware (ClamAV) · Exploit · DLP · Prompt-injection scan"]
    end
    subgraph M3["M3 — Bronze Storage"]
        C1[("Cleared documents")]
        C2[("Review queue\n(flagged content)")]
    end
    subgraph M4["M4 — Understanding"]
        D["Classify · chunk · extract entities"]
    end
    subgraph M5["M5 — Organization"]
        E["Hash · partition · BM25 keyword index"]
    end
    subgraph M6["M6 — Embedding & Storage"]
        F[("Vector store")]
    end
    subgraph M7["M7 — Retrieval"]
        G["Query-adaptive keyword + vector search"]
    end
    subgraph GW["Zero-Trust Gateway"]
        H{"Certificate check\n+ authorization policy"}
    end
    subgraph M8["M8 — Generation (agent)"]
        I["Model writes the answer\n+ answer guard checks it"]
    end
    subgraph M9["M9 — Governance"]
        J["Tamper-evident audit log\nDependency cascade\nResponse cache"]
    end

    A --> B --> C1
    B -.flagged.-> C2
    C1 --> D --> E --> F --> G
    I -- "presents identity certificate" --> H
    H -- "authorized query" --> G
    G -- "answer context" --> I
    J -. "logs every step" .-> B
    J -. "logs every step" .-> C1
    J -. "logs every step" .-> H
    J -. "invalidates stale cache" .-> G
```

**Why it's structured this way:** each stage does one job and hands off to the next, so a change in one (say, adding a new document source) doesn't ripple through the others. The zero-trust gateway is deliberately a separate layer wrapping M7, not baked into it — the agent should never be able to reach the search index without proving who it is first, on *every* query, not just once at login.

---

## 4. What's real, and what's a stand-in — read this before trusting any of it

This is the most important section for understanding what you're actually looking at.

| Component | What's real | What's a stand-in, and why |
|---|---|---|
| Threat scanning (M2) | A real antivirus engine (ClamAV, 3.6M+ signatures), real recursive zip-bomb detection, real credential-leak patterns (AWS/GitHub/Slack keys, JWTs, credit cards); the entropy check skips readable URL slugs (it was quarantining most real Confluence pages on citation links) | Prompt-injection detection is pattern-matching, not a real defense against a determined attacker — that needs an AI-based classifier, a separate future project |
| Audit trail (M9) | A real cryptographic hash chain (tamper-evident) with optional digital signing | Currently a local file — production would write this to Databricks' Lakebase database |
| Zero-trust security | Real certificate-based identity verification (the same cryptographic standard, SPIFFE, that companies like Google use internally), real access-control policy, real revocation | Runs as one program on one machine — a real deployment needs the search index to be a genuinely separate, network-isolated service, not code in the same process |
| Vector search (M6) | Real, correct search logic (ranking, filtering, combining with keyword search), and a real embedding model (`KB_EMBEDDING_BACKEND=local`) | The default `hash` backend is a word-overlap stand-in so tests run offline. Vectors are stored in a local SQLite file, not in Databricks Vector Search |
| Databricks/Lakebase modules | Real code, written against Databricks' actual published documentation and verified against the real software libraries | Deployed as an app to a Databricks dev workspace (2026-11-30, whole bundle 2026-12-02). The scheduled job has not run there yet |
| Scale | Tested and correct at the scale of a small pilot (tens of thousands of documents) | Not yet tested at "hundreds of millions of documents" scale — that requires the real Databricks backends above, not more work on this code |

**The short version:** the logic is tested locally. The infrastructure it is meant to run on has been touched only in a dev workspace, and several paths there are unproven (see `deploy/databricks/README.md`).

---

## 5. Security model

Every query the agent makes to this KB passes through a **zero-trust gateway**, following a real security standard (NIST SP 800-207) rather than a custom scheme:

1. The agent must present a cryptographic identity certificate with every single request — there's no "logged in once, trusted from now on."
2. That certificate is checked against a list of what that specific identity is allowed to do (the agent can search; it cannot, say, write new documents).
3. Every decision — allowed or denied — is written to the tamper-evident audit log, so there's a permanent record of who accessed what, and when.
4. A compromised identity can be revoked immediately, without waiting for its certificate to naturally expire.

This is the same trust model ("never trust automatically, verify every request") used in modern enterprise security architectures, applied here at the scale this project actually needs, not over-built for it.

---

## 6. Repository layout

```
src/kb/
├── ingestion.py, security_validation.py, ...   M1-M7 pipeline stages
├── malware_scan.py, exploit_scan.py,
│   dlp_scan.py, prompt_injection_scan.py       M2's individual threat checks
├── understanding.py, organization.py,
│   embedding_storage.py, retrieval.py          M4-M7
├── question.py, request_kinds.py                What a request is about; one answer shape per kind
├── agentic.py                                   Opt-in retry of a thin-evidence refusal
├── dependency_cascade.py, response_cache.py    M9 governance pieces
├── audit_log.py                                Tamper-evident logging, used everywhere
├── zerotrust/                                   The security gateway (§5)
├── databricks/                                  Production backend integrations (§4)
├── fixtures/                                     Sample test documents (safe, synthetic)
└── metrics.py, generate_dashboard.py             Pipeline health dashboard generator

tests/            One test file per module
requirements.txt  Core dependencies
requirements-dev.txt   Installs everything the tests import (run `pip install -r requirements-dev.txt`)
requirements-databricks.txt   Only needed once a real Databricks workspace exists
```

---

## 7. Running it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# run everything (pytest.ini sets the import path; KB_EMBEDDING_BACKEND=hash avoids model downloads)
# if ClamAV is installed, start clamd first or the run stops with a message
KB_EMBEDDING_BACKEND=hash pytest tests/ -v

# run any module's own self-check directly, e.g.
PYTHONPATH=src python src/kb/security_validation.py
```

To regenerate the metrics dashboard (a live HTML report of real pipeline output — ingestion counts, scan results, retrieval latency):

```bash
PYTHONPATH=src python src/kb/metrics.py
PYTHONPATH=src python src/kb/generate_dashboard.py
```

---

## 8. What's next

See "Known limits and open items" in `docs/solution.html` and `eval/orbit/OBSERVATIONS.md`. In short: prove a console answer, a Settings-driven build and the refresh job on Databricks; tell two clean-looking but disagreeing pages apart; measure on real content.

---

## Glossary

- **M1–M9**: the nine pipeline stages, numbered per the original architecture diagram.
- **BM25**: a keyword-search ranking algorithm, good at finding exact matches (error codes, function names) that AI-style search sometimes misses.
- **Vector search / embedding**: turning text into a list of numbers so a computer can find "similar meaning" documents, not just exact keyword matches.
- **SPIFFE / SVID**: an open standard for giving software services a verifiable cryptographic identity, the same category of technology used for zero-trust security at large tech companies.
- **Lakebase**: Databricks' managed database service — the intended home for this project's audit logs and cached responses.
- **Zero-trust**: a security model where every request is independently verified, rather than trusting anything just because it's "inside" the network.

## Shared KB access layer (every agent)

`src/kb/agent_kb_layer.py` is the default path between every agent and Confluence: authorize (SVID + policy, before any fetch) → live read-only fetch under the user's own token → scan every page → retrieval + evidence gate only for agents whose profile allows RAG → `guard()` on the agent's answer. Audit-logged throughout.

```python
ctx = await layer.read(agent_cert, user, question)    # KBContext: sources S1..Sn or refusal
answer = my_llm(question, ctx.sources)                 # agent cites S-labels
result = layer.guard(agent_cert, answer, ctx)          # unsupported sentences removed
```

Profiles per agent: `PROFILES` in the module. Confluence access per agent: `kb.confluence/read` entries in `data/zerotrust_policy.json` (default-deny). Tests: `tests/test_agent_kb_layer.py`.

## KB service (what the worker agents call)

`src/kb/service.py` puts the layer above behind HTTP, one deployment for every agent (Databricks Apps):
`POST /api/read` returns the cleared sources or a refusal plus a signature over them, `POST /api/guard` checks the
agent's answer against that same context. Requests are HMAC-signed and accepted once; a caller that retries adds
an `X-KB-Nonce` header. Full request/response contract, settings and deploy steps:
[`deploy/databricks/README.md`](deploy/databricks/README.md). Tests: `tests/test_service.py`.

Observability (`src/kb/obs.py`, `src/kb/trace.py`): each `/api/read` and console question gets a request id (the
caller's `X-Request-Id` when it is a plain token), returned in the body and header with a `trace` (stage names,
milliseconds, counts), written into every audit entry of the request, and into one JSON log line on stdout that holds no
question, title, body, URL or token. `GET /api/metrics` serves Prometheus counters (admin or signed agent); `/api/health`
shows a summary. Counters are per process and reset on restart. Tests: `tests/test_obs.py`.

## What a request is about, and the answer shape

`src/kb/question.py` analyses every request into a subject (the product, system or agent it concerns, or none), a topic and a kind: `doc_question`, `dev_request`, `locate` or `vague`. Rules run first and need no model. Only with `KB_QUESTION_MODEL=1` (and `KB_LLM`), one short call may refine the result, inside limits: it cannot add a subject the request does not say, and only the rules can call a request vague. When a subject is named, pages that are not about it are set aside before ranking, and one page can supply at most 3 of the passages when another page also has strong ones. Code, commits, pull requests and ticket titles from the graph join the pages as short evidence passages (`intelgraph_fetch.py`); on a deployed app a source closed on the Settings page contributes no ticket, and code and commits are always visible, as on the map.

`src/kb/request_kinds.py` gives each kind its own answer shape, built from the graph by code, never by a model. A development request leads with the existing code, commits and tickets, then what a change would touch and who worked on it; a locating question lists files and functions; a vague request gets a clarifying question with choices. `/api/read` returns these beside the sealed context, not inside it: `related` (code, changes, issues), `touches` and `owners` (development requests), and `clarify`. The seal and `/api/guard` do not cover them. Field detail: `deploy/databricks/README.md`. Tests: `tests/test_question.py`, `tests/test_request_kinds.py` (and the scored set in `eval/requests/`).

Known limit: a question that names no product, when two products cover the topic, can be answered from the wrong product's page.

## Agentic search (opt-in)

`src/kb/agentic.py`: a capped retry loop around `layer.read`. If the first read finds enough evidence it is returned
unchanged and no model is called. Only a refusal for thin evidence is retried: a model proposes other search words,
the layer reads again, at most 2 extra passes (`KB_AGENTIC_PASSES`). The rewrite only changes which pages are
fetched; the evidence gate and the answer guard still judge the user's own words, and retry evidence must clear a
higher bar. Never retried: access denials, reads where a scan withheld a page or file, a refusal because the setting
the request names is on no cleared passage. Cost: one short model call plus one more full read per retry, nothing
when the first read succeeds.

```python
ctx, passes = await agentic.read(layer, agent_cert, user, question)   # passes: query, status, reason per read
```

Turn it on: set `KB_LLM=databricks:<serving endpoint>` and, through the service, send `"agentic": true` on
`/api/read`, or tick "Retry search on thin evidence" in the console. It is never on by default. A development or
locating request whose subject the graph already answered is not retried. Without a model the service does one pass and says so. Tests: `tests/test_agentic.py`.

## Documentation from code (on demand)

`src/kb/docs_from_code.py` drafts a reference page from source files, or lists what an existing page gets wrong
against the code. It runs only when a person runs it and never publishes: it prints a draft for review. Every line
passes the same answer guard the agents use, or is dropped and listed.

```bash
PYTHONPATH=src python -m kb.docs_from_code document path/to/module.py --title "Escalation"
PYTHONPATH=src python -m kb.docs_from_code audit path/to/module.py --page existing-page.md
```

Needs a model (`KB_LLM=databricks:<endpoint>`, or the local Ollama model). Tests: `tests/test_docs_from_code.py`.
