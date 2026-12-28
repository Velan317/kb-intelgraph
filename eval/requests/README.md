# Scored requests

A fixed set of 50 requests, each with what a correct result is, run through the real service code (the signed `/api/read` and the console's ask route) and scored. It exists because the unit tests and the 15-question regression cannot see this failure: a request that is *about* one product, answered from the page of *another* product that happens to use the same common words.

Everything here is fictional. The knowledge base is the Orbit Notify sample (`eval/orbit/pages.json`) plus eight pages of four other products of the same fictional company (`pages_extra.json`). The scorer serves both, and builds the sample graph from both, as one knowledge base, like a real site that holds many products.

## What is in it

`pages_extra.json` (written to collide with Orbit Notify requests on common words):

| Page | Product | Collides on |
|---|---|---|
| Lumen Scan: Image and File Upload Design | Lumen Scan (document scanner) | "upload", "image", "file", "feature", "retry" |
| Lumen Scan: Batch Upload Limits and Storage | Lumen Scan | "upload", "limits", "batch", "storage" |
| Add Supplier Feature, Add User Feature, Add Asset Model Feature | Stockroom (inventory) | the filler words "add" and "feature" in the title, as in the recorded failure |
| Stockroom: Low-Stock Alerts and Notifications | Stockroom | "alert", "notification", "email" |
| Tally Expenses: Receipt Handling | Tally Expenses | "receipt", "delivery receipts" |
| Pactline: Contract Templates | Pactline (contracts) | "template", "approval" |

`requests.json`: 50 requests.

| Kind | Expect | Count | What it checks |
|---|---|---|---|
| doc_question | answer | 22 | the 10 answerable regression questions; typos and sloppy phrasing; questions that name another product (must be answered from THAT product's pages); questions with no subject whose answer is in one page |
| doc_question | refuse | 5 | the 5 unanswerable regression questions |
| dev_request | refuse | 8 | "i want to add a upload feature my orbit notify" and relatives, "add user / supplier feature to orbit notify": nothing in Orbit Notify covers it, and the other products' pages must not be shown |
| dev_request | answer | 7 | the same sentence shape for things Orbit Notify does have (retry, delivery receipts, templates, escalation, rate limit, quiet hours): must cite Orbit pages, never the colliding page |
| locate | answer / refuse | 4 / 1 | "where is retry handled", "which ticket covers the rate limiter"; and "where is upload handled" (nothing) |
| vague | clarify | 3 | "it doesnt work", "fix it", "add a feature": the right result is a question back |

Expectations were written by reading the pages. A `must_not_pages` entry `product:X` means every page of product X (the list is in `requests.json`, `products`).

### What the sample graph contains (so what `related` can expect)

Built from `orbit-notify/` + the pages + `eval/orbit/jira.json`: 14 + 8 pages, 12 Jira issues (ORB-1 to ORB-12, as epics, stories and tasks), 11 files, 21 functions, rationale notes, the links between them (`implemented_by`, `specified_by`, `calls`, `imports`...). **It has no commits and no pull requests**: `orbit-notify/` has no git history of its own. So `related` expectations name only files and tickets. A team that wants commit and pull-request expectations has to run the scorer over a graph that has them.

A `related` entry is a list of groups; each group is any-of; every group must be matched in the response outside its evidence passages and written answer (so in whatever field the console uses to list related code, issues, commits, pull requests). On code from before this work no such field exists, so those requests fail `missing_related`: that is the gap being measured.

## How to run

From the repository root, with the service's Python (the kb-service virtual environment) and the graph builder's Python for `--graph-python` (it needs graphify; the default finds `.venv/graph`):

```sh
# 1. No model, seconds. What CI would run on every push.
PATH=/usr/bin:/bin .venv/kb/bin/python eval/requests/score.py --reranker standin

# 2. The real local cross-encoder. Loads a model: on a shared machine go through the run lock.
PATH=/usr/bin:/bin:/usr/sbin GUARD_NOT_BACKGROUND=1 ~/Projects/kb-intelgraph-eval/runlock.sh 8000 run.log \
  .venv/kb/bin/python eval/requests/score.py --reranker local

# 3. A hosted model re-ranks and writes + guards the answer (about 10 minutes for 50 requests).
#    Sends the fictional sample text and these requests to your own Databricks endpoint, nothing else.
DATABRICKS_CONFIG_PROFILE=<profile> PATH=/usr/bin:/bin:/usr/sbin:<folder holding the databricks CLI> \
  .venv/kb/bin/python eval/requests/score.py --reranker llm --answer
```

Other flags: `--root <checkout>` scores another checkout of the repository (used for the baseline, below); `--only R05,vague` runs some requests or kinds; `--min-pass 0.6` exits 1 below that pass rate; `--endpoint`; `--out` (default: the temp directory). The scorer always exits 1 when `wrong_product > 0`.

Each run ends with `per request: live_calls <avg>, model_calls <avg>, seconds <avg>; model failures <n>`, read from the
`trace` each response carries (`n/a` when no response had that count). The results file has the same under `summary`
(`per_request`, `model_failures`) and each request's counts under `trace`. A run with model failures says it is not a valid
score: the hosted model was not reached for part of it. The service also prints one JSON log line per request
(`"event":"kb_request"`) to stdout during a run.

Modes: with `--reranker llm` the local model's tenth of the score is replaced by the word-overlap stand-in, so no local model loads. `--answer` takes the sources and the written, guarded answer from the console's ask route and skips the signed read (one pass of model calls, not two).

## How to read a failure

| Failure | Meaning |
|---|---|
| `wrong_product` | A page of a product in `must_not_pages` is among the sources (or cited by a sentence of the answer). The worst kind: gates CI. |
| `should_refuse_but_answered` | Nothing covers the subject, yet the read returned evidence (or the answer did not say "not covered"). |
| `refused_but_answerable` | The pages do answer it, but the read or the answer refused. |
| `missed_page` | Answered, but none of the expected pages is among the sources. |
| `missing_related` | An expected file or ticket was not shown beside the answer. |
| `no_clarifying_question` | A vague request got no question back. |

Note on `wrong_product` in `--answer` mode: it is judged on the sources the read returned, which is what an agent calling `/api/read` receives, even when the model then refuses to write an answer from them.

## Baseline: the code as it was (commit 7a4555c)

Scored on a clean checkout of that commit, 2026-12-09. Files in `baseline-7a4555c/`.

| Mode | Passed | wrong_product | should_refuse_but_answered | refused_but_answerable | missed_page | missing_related | no_clarifying_question | by kind (passed/total) |
|---|---|---|---|---|---|---|---|---|
| standin (word-overlap stand-in) | 32/50 (64%) | 8 | 5 | 0 | 1 | 8 | 3 | dev_request 5/15; doc_question 27/27; locate 0/5; vague 0/3 |
| local (real cross-encoder) | 29/50 (58%) | 2 | 10 | 0 | 0 | 8 | 3 | dev_request 3/15; doc_question 24/27; locate 2/5; vague 0/3 |
| llm + answer (hosted model) | 33/50 (66%) | 7 | 0 | 3 | 0 | 6 | 3 | dev_request 3/15; doc_question 27/27; locate 3/5; vague 0/3 |

The recorded failure is reproduced in `llm` mode at the read step: for "i want to add a upload feature my notify service" the read returned status `ok` with both Lumen Scan pages as evidence. With the same sentence naming "orbit notify" exactly, the hosted re-ranker scored the Lumen passages low and the request was refused correctly, so the loose product names are in the set on purpose. The model here (the Qwen endpoint named above) then declined to write an answer from those passages, so the "partly answered with a sentence about image capture" of the real incident was not reproduced; the wrong evidence reaching the person and the agent was.

## After the changes (2026-12-10)

Scored on the working tree that became the next commit. Files in `after/`.

| Mode | What is called | Passed | wrong_product | should_refuse_but_answered | Other failures |
|---|---|---|---|---|---|
| standin (word-overlap stand-in) | signed `/api/read` + console | 49/50 (98%) | 1 | 0 | 0 |
| local (real cross-encoder) | signed `/api/read` + console | 47/50 (94%) | 0 | 3 | 0 |
| llm (hosted re-ranker, no answer model) | signed `/api/read` + console | 49/50 (98%) | 0 | 1 | 0 |
| llm + answer (hosted model re-ranks, writes and guards) | console | 50/50 (100%) | 0 | 0 | 0 |

What the remaining failures are:

- standin, `wrong_product`: "where is retry handled" names no product, and the word-overlap stand-in lets a page of another product through. The two real re-rankers do not. The stand-in is not a model; it exists so CI can run without one.
- `should_refuse_but_answered`: a question nothing covers ("monthly cost per tenant") for which the read still returns related passages of the right product. The refusal then has to come from the step that writes the answer, which is why the `llm + answer` row has none. An agent that calls only `/api/read` must be prepared to find that the passages do not hold the answer.

Limits of this number: 50 fictional requests, and the rules were tuned on them. It shows the mechanisms work, not what the pass rate will be on another knowledge base. Score your own requests (below) before quoting an accuracy figure.

## Unseen requests and which re-ranker (2026-12-11)

The 50 requests above were used to tune the rules, so their scores flatter the rules. `heldout.json` holds 40 further fictional requests,
written before any run and never tuned on: lower-case product names, typos, abbreviations, follow-ups, questions that name no product.
Run it with `--requests eval/requests/heldout.json`.

| Mode | The 50 | Unseen 40 | Wrong product (unseen) |
|---|---|---|---|
| Hosted model: re-rank, answer, checker (`--reranker llm --answer`) | 50 | 38 (95%) | 0 |
| Local re-ranker, the default small model | 47 | 30 (75%) | 0 |
| Local re-ranker, `KB_RERANK_MODEL=BAAI/bge-reranker-v2-m3-int8` | 48 | 31 (78%) | 0 |
| Word-overlap stand-in (no model) | 49 | 28 (70%) | 2 |

Reading: the 90% bar holds with the hosted model and not without it. The failures without it are at relevance scoring: the right page is
fetched, usually near the top, and scored under the gate because the request paraphrases it. The two the hosted model still misses are a
typo-ridden ticket question and "can we stop that", which it reads as a development request. One hosted run of the 40 scored 37 because a
model call timed out; that request passed when rerun alone. The scorer runs with meaning search off (hash embeddings), so it does not
measure the graph's lookup by meaning; `intelgraph/tests/test_locate_meaning.py` and a run on a deployed app do.

## Feedback report: turning wrong answers into requests

`python -m kb.feedback_report --data <KB_DATA_DIR> [--days 7]` (from `kb-service`, `PYTHONPATH=src`) reads the audit chains, verifies each, and prints JSON: how many answers were marked correct, wrong, or not marked, and the wrong ones grouped by the pages they showed, with the answer id and the person's comment. It exits 1 if a chain is broken. It prints no identity.

The log holds no question text and no answer status. A reviewer therefore gets the comment and the page titles, not the question, and has to ask the person or reconstruct the request. To list the question itself the console would have to log it (or a hash of it with the request kind and the answer status). That is a privacy decision for the owner; nothing was changed.

To add a request from it: take a group, write the request from the comment, put the expected pages in `pages`, the pages that must not appear in `must_not_pages`, and append it to `requests.json` with the next id.

## Adding a request, and using your own

Append to `requests.json`: `id`, `request`, `kind` (`doc_question`, `dev_request`, `locate`, `vague`), `expect` (`answer` with `pages`; `refuse`; `clarify`), optionally `must_not_pages` and `related`. Keep borderline cases out: a request whose right answer you would argue about makes the number meaningless.

To replace the fictional set with your own: write 30 to 50 real requests (copy the wording people use, typos included; take the wrong ones from the feedback report), list the products and their page titles in `products`, and point `--requests` at the new file. The scorer serves `eval/orbit/pages.json` plus `pages_extra.json` and builds the graph from them, so export the pages your requests need in the same shape and replace those two files (and `orbit-notify/`, `eval/orbit/jira.json` for the graph) in a copy of the checkout, or keep the fictional set as the CI sample and add a second `--requests` file with a second checkout via `--root`.

The scheduled check in `.github/workflows/quality.yml` runs mode 2 (with `--map-only`) weekly on the sample, held-out and reworded sets. It cannot use the hosted model (no credentials in CI); run mode 3 by hand before a release.
