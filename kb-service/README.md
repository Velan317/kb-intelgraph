# KB service — Requirement Agent Knowledge Base

The knowledge base (KB) that powers retrieval for the client's Requirement Agent. It ingests source documents (Jira, Confluence, code repos), scans them for threats, understands and organizes their content, makes them searchable, and serves that search to the agent through a zero-trust gateway — with every step logged to a tamper-evident audit trail.

This document is written to stand on its own: if you're reading this without the person who built it in the room, you should be able to explain what it does, what's real versus prototype, and what's left before it's production.

---

## 1. The one-paragraph version

Nine pipeline stages (M1–M9, numbered after the architecture diagram this was built from) take a raw document and turn it into something an AI agent can search: ingest → scan for threats → store → classify & chunk → organize & index → embed → retrieve → *(generate an answer — not built yet)* → govern. A separate zero-trust security layer sits between the agent and the search index, so every query is cryptographically authenticated and authorized, not just trusted because it's "inside the network." All of it is real, tested code — but it currently runs against **local stand-ins** for the production Databricks services (Vector Search, Lakebase) it's designed to plug into, because this development machine has no live Databricks workspace connected yet.

---

## 2. Status at a glance

| Stage | What it does | Status |
|---|---|---|
| M1 — Ingestion | Pulls documents from Jira, Confluence, Git | ✅ Built & tested (fixture data — no live connectors yet) |
| M2 — Security Validation | Malware, exploit, DLP, prompt-injection scanning | ✅ Built & tested (real ClamAV antivirus engine) |
| M3 — Bronze Storage | Stores cleared documents; routes flagged ones to a review queue | ✅ Built & tested (local files; Delta table version exists, untested against a live workspace) |
| M4 — Understanding | Classifies documents, splits them into chunks, extracts entities | ✅ Built & tested |
| M5 — Organization | Hashes, partitions, builds the keyword (BM25) search index | ✅ Built & tested |
| M1 — Uploaded files | Session-only PDF/DOCX/TXT uploads searched alongside Confluence, cited by file and page | ✅ Built & tested (2026-11-17). `kb/file_intake.py` mirrors agent-kit's intake rules (true type, no macros/encryption/zip bombs) plus per-page text and remote-template refusal; then ClamAV + exploit scan on raw bytes, DLP + injection scan on extracted text. Scanned PDFs (no text layer) are refused — no OCR |
| M4 — chunk sizing | Paragraph chunks bounded 250–1,500 chars; headings merge into their body; fenced code kept whole | ✅ Built & tested (2026-11-17) |
| M6 — Embedding & Storage | Turns chunks into searchable vectors | ✅ Real semantic model available (`KB_EMBEDDING_BACKEND=local`: bge-small-en-v1.5, run on-machine, no content leaves it). Default stays the hash stand-in so tests run offline. Not the approved production endpoint (CR-12 open) |
| M7 — Retrieval | Answers a search query by combining keyword + vector search, then a cross-encoder re-ranks the shortlist | ✅ Built & tested; re-ranker (ms-marco-MiniLM, local) returns absolute 0–1 relevance |
| M8 — Generation | The agent actually writing an answer using an LLM | ✅ Built with a **local** LLM (Ollama, qwen2.5:7b-instruct — nothing leaves the machine), behind 4 hallucination controls: evidence gate → cite-every-sentence prompt → per-sentence verification (citation, verbatim literals, judge) → enforcement (unsupported removed + disclosed, or refuse). The approved production model (CR-12) is still open; it swaps into `kb.generation.chat()` |
| M9 — Governance | Audit logging, cache invalidation, dependency tracking | ✅ Built & tested |
| Zero-Trust Gateway | Authenticates/authorizes every agent query to the KB | ✅ Built & tested |
| Databricks/Lakebase integration | Real production backends for the above | ⚠️ Deployed as an app to a Databricks dev workspace (2026-11-30); the scheduled refresh job has not run there yet |

**Accuracy:** no figures are quoted in this README. Results are in `eval/` in this repository (open observations in `eval/orbit/OBSERVATIONS.md`).

**Test suite: 293 tests, all passing** (2026-11-30, `KB_EMBEDDING_BACKEND=hash PYTHONPATH=src pytest tests`; the ClamAV tests need `clamd` running; the model tests download ~150 MB of local models once). Every module has a runnable self-check in addition to its test file.

**What would make a manager nervous, said plainly:** the Databricks side has run only as an app in a dev workspace, and nothing here has touched a real LLM. It's a fully working, well-tested *design proof* — the logic, the security model, and the interfaces are real and would plug into production Databricks services with a backend swap, not a rewrite. But "runs on my laptop against fixture data" and "runs in production against the client's real documents" are two different claims, and only the first one is true today.

---

## 3. Architecture

```mermaid
flowchart TB
    subgraph M1["M1 — Ingestion"]
        A["Jira / Confluence / Git\n(fixture data today)"]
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
        I["NOT BUILT\nblocked on LLM decision"]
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
| Vector search (M6) | Real, correct search logic (ranking, filtering, combining with keyword search) | The "AI understanding" of document meaning is currently a mathematical stand-in (word-overlap hashing), not a real language-understanding AI model — swapping in a real one is a backend change, not a rewrite, but it hasn't happened because no AI model has been approved for this project yet |
| Databricks/Lakebase modules | Real code, written against Databricks' actual published documentation and verified against the real software libraries | Deployed as an app to a Databricks dev workspace (2026-11-30). The scheduled job has not run there yet |
| Scale | Tested and correct at the scale of a small pilot (tens of thousands of documents) | Not yet tested at "hundreds of millions of documents" scale — that requires the real Databricks backends above, not more work on this code |

**The short version to repeat to your manager:** the *design* is production-grade and the *logic* is genuinely tested. The *infrastructure it's meant to run on* hasn't been connected yet, and one piece (the AI model itself) is still waiting on a company-wide decision outside this team's control.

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
├── dependency_cascade.py, response_cache.py    M9 governance pieces
├── audit_log.py                                Tamper-evident logging, used everywhere
├── zerotrust/                                   The security gateway (§5)
├── databricks/                                  Production backend integrations (§4)
├── fixtures/                                     Sample test documents (safe, synthetic)
└── metrics.py, generate_dashboard.py             Pipeline health dashboard generator

tests/            One test file per module — 293 tests (2026-11-30)
requirements.txt  Core dependencies
requirements-dev.txt   Installs everything the tests import (run `pip install -r requirements-dev.txt`)
requirements-databricks.txt   Only needed once a real Databricks workspace exists
```

---

## 7. Running it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# run everything (set KB_EMBEDDING_BACKEND=hash and PYTHONPATH=src as in docs/HOW_TO_USE.md)
# if ClamAV is installed, start clamd first or the run stops with a message
pytest tests/ -v

# run any module's own self-check directly, e.g.
PYTHONPATH=src python src/kb/security_validation.py
```

To regenerate the metrics dashboard (a live HTML report of real pipeline output — ingestion counts, scan results, retrieval latency):

```bash
PYTHONPATH=src python src/kb/metrics.py
PYTHONPATH=src python src/kb/generate_dashboard.py
```

---

## 8. What's next, in priority order

1. **Get real Databricks workspace credentials** — unblocks testing everything in `databricks/` against a live environment instead of just verifying it against documentation.
2. **Resolve the LLM decision** — M8 (the actual answer-generation step) can't be built until the company decides which AI model the agent uses.
3. **Real embedding model** — once an LLM/embedding provider is approved, swap it in for the current hash-based stand-in; the interface is already built for this.

---

## Client-facing deliverables

The presentation, cost analysis, architecture rationale, security/governance notes, POC evidence, and both a static and an animated architecture diagram live in [`deliverables/`](deliverables/) — built alongside this engineering repo, not a substitute for reading the code:

- [`presentation.pptx`](deliverables/presentation.pptx) — the slide deck version of this README
- [`architecture_overview.html`](deliverables/architecture_overview.html) — one-page visual summary
- [`flowchart_animated.html`](deliverables/flowchart_animated.html) — the pipeline, animated
- [`architecture_rationale.md`](deliverables/architecture_rationale.md) — *why* each design choice was made, not just what it does
- [`cost_analysis.md`](deliverables/cost_analysis.md) — scaling, maintenance, and zero-maintenance path, with measured vs. reference vs. pending numbers clearly separated
- [`security_governance.md`](deliverables/security_governance.md) — distilled for a security/compliance reviewer
- [`poc_notes.md`](deliverables/poc_notes.md) — what "working" means here and how to see it run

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
`/api/read`. Without a model the service does one pass and says so. Tests: `tests/test_agentic.py`.

## Documentation from code (on demand)

`src/kb/docs_from_code.py` drafts a reference page from source files, or lists what an existing page gets wrong
against the code. It runs only when a person runs it and never publishes: it prints a draft for review. Every line
passes the same answer guard the agents use, or is dropped and listed.

```bash
PYTHONPATH=src python -m kb.docs_from_code document path/to/module.py --title "Escalation"
PYTHONPATH=src python -m kb.docs_from_code audit path/to/module.py --page existing-page.md
```

Needs a model (`KB_LLM=databricks:<endpoint>`, or the local Ollama model). Tests: `tests/test_docs_from_code.py`.
