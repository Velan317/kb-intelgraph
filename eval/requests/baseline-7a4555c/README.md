# Baseline, commit 7a4555c (before the smarter-answers work)

Scored 2026-12-09 on a clean checkout of that commit with `score.py --root <checkout>`. Result files: `standin.json`, `local.json`, `llm.json` (per request: sources, status, answer, failure types).

| Mode | Passed | wrong_product | should_refuse_but_answered | refused_but_answerable | missed_page | missing_related | no_clarifying_question | by kind (passed/total) |
|---|---|---|---|---|---|---|---|---|
| standin (word-overlap stand-in) | 32/50 (64%) | 8 | 5 | 0 | 1 | 8 | 3 | dev_request 5/15; doc_question 27/27; locate 0/5; vague 0/3 |
| local (real cross-encoder) | 29/50 (58%) | 2 | 10 | 0 | 0 | 8 | 3 | dev_request 3/15; doc_question 24/27; locate 2/5; vague 0/3 |
| llm + answer (hosted model) | 33/50 (66%) | 7 | 0 | 3 | 0 | 6 | 3 | dev_request 3/15; doc_question 27/27; locate 3/5; vague 0/3 |

The hosted-model run used the Qwen3 Next 80B instruct endpoint of the owner's own Databricks workspace (only the fictional sample text and the requests were sent).
