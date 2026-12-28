# eval/

Question sets, checkers and recorded results from testing the KB service.

## The scored sets (current)

All run in process through the real service code by `eval/requests/score.py` (no Confluence, no sign-in). Bar: above 90%
on each set and no answer from another product's page.

| Set | What it is | Run (from the repository root, add the mode flags below) |
|---|---|---|
| Sample | 50 fictional requests on the Orbit Notify sample plus 8 colliding pages of other products. The rules were tuned on it | `eval/requests/score.py` |
| Held-out | 46 fictional requests never tuned on: typos, lower-case names, follow-ups | `... --requests eval/requests/heldout.json` |
| Reworded | 30 fictional requests reworded away from the pages' wording | `... --requests eval/requests/paraphrase.json` |
| Manual | 50 questions on a public NIST manual (235 sections): direct, reworded, two-section, unanswerable | `eval/manual/fetch.sh`, then `... --map-only --pages ~/.cache/kb-eval-manual/pages.json --requests eval/manual/questions.json` (see `manual/README.md`) |

Modes: `--reranker standin` (no model, seconds), `--reranker local` (local cross-encoder; downloads a model), `--reranker llm
--answer --embed local --map-only` (the hosted model re-ranks, writes and guards the answer; the production setup). Each run
ends with a line `per request: live_calls, model_calls, seconds; model failures N`. **A hosted run with model failures is not
a valid score**: the model was not reached for part of it. Also grep the run's log for `LLM re-rank failed|answer
failed|unavailable|TimeoutError`.

### Latest numbers

Final numbers of this round (2026-12-24, frozen snapshot, map-only + live search, defaults: 30 pages read, model-written
searches, question model, re-rank retry and retrieval loop off, product rule on). The 2026-12-23 hosted row is the baseline
before this round.

| Mode (date) | Sample | Held-out | Reworded | Manual | Model failures | Per request |
|---|---|---|---|---|---|---|
| Hosted model, map-only + live search (2026-12-24) | 48/50, wrong product 1 | 42/46, wrong product 0 | 21/30, wrong product 1 | 47/50, wrong product 0 | 0 / 0 / 0 / 0 | 7 live calls; 2.5 / 3.0 / 2.9 / 3.2 model calls (one re-rank, one answer, the rest citation-check judges); 12 / 17 / 8 / 15 s |
| Hosted model, baseline (2026-12-23) | 46/50 | 43/46 | 23/30 | 40/50 | not recorded per run | about 7 live calls with 3 model-written searches; 3-5 model calls plus judges |
| Local re-ranker, map-only, no answer model (2026-12-24) | 45/50, wrong product 0 | 33/46, wrong product 0 | 16/30, wrong product 1 | 33/50, wrong product 0 | n/a (no model call) | 7 live calls; 3.4 / 3.6 / 5.1 / 10.5 s |

Manual by question type (hosted, 2026-12-24): direct 20/20, two-section 5/5, unanswerable 10/10, reworded 12/15
(baseline 18/20, 5/5, 9/10, 8/15). The same build reading 10 pages scored 40/50 (reworded 6/15): the gain is the wider read.

Seconds per request on the local row rose from under 1 s: passages read for a request are now embedded for that request
only (no cross-request vector cache, map-only rule), on CPU, about 3-10 s for 30 pages.

What is still short: Reworded is under the bar (21/30). Wrong product: R18 and P26 (evidence from one other product only,
for a request that names no product, so the product rule does not apply). Held-out H45 and Reworded P02 and P09 are now asked
back ("Which product do you mean?") instead of answered from two products: they count as failures, not as wrong product.
Held-out H25 ("how many templates can pactline hold") passed in the run before the product rule and was answered here from
an Orbit page; the rule did not fire for it (the sample's space key PACT is not the word "pactline").

Limits: fictional data and one public manual only, nothing on real company content. The sample set was used for tuning, so
its score flatters the rules.

## Older lab sets (each has 40 answerable questions plus traps, except `heldout.json`: 40 plus 8)

| File | Role today |
|---|---|
| `heldout.json`, `heldout2.json`, `heldout3.json` | Used while building and tuning. Spent: a score on them is a tuned score. |
| `heldout4.json` | Hard, heavily reworded questions. Scored blind first (17/40 right evidence), then used for tuning. Spent. |
| `heldout5.json` | Blind set, scored once after the fix phase (see `orbit/OBSERVATIONS.md`). Spent after that scoring: any change tuned on it needs a new blind set. |
| `orbit/questions.json` | 20 questions on the fictional sample project. Written by the author of the pages: a smoke test, not an accuracy measurement. |

The lab knowledge base behind the first five sets (914 pages, served by a local Confluence simulator) is not published.

## What runs from a clone

- The question sets: `heldout*.json`, `heldout2_pages.json`, `heldout3_pages.json`, `orbit/`.
- The recorded results: `verify-report.json`, `trace/`, `data/` and `orbit/OBSERVATIONS.md`.
  Read `orbit/OBSERVATIONS.md` before quoting any figure.
- The sample-project files in `orbit/` (`pages.json`) work with the commands in `docs/HOW_TO_USE.md`.

## What does not run from a clone

- The `heldout*_check.py` checkers and the shell runners (`replay_heldout.sh`,
  `combo/`, `verify.py`). They need the lab knowledge base of 914 pages, local model
  files and local databases. None of those are published, so these scripts stop at the first
  missing file. Some also point at folders under `~/Projects/` on the author's machine.
- Anything in `orbit/` that runs the full service against that knowledge base.

## Why the runner scripts are here

They are kept as a record of how the recorded results were produced. They are not a
supported way to reproduce the numbers, and they have not been made portable.

## Sample tickets (`orbit/jira.json`)

`orbit/jira.json` holds ten fictional tickets (ORB-1 to ORB-10) and two fictional epics (ORB-11, ORB-12), all labelled `fictional-sample-data`. The demo Atlassian site has no Jira, so this file stands in for it: `intelgraph build ... --jira-json eval/orbit/jira.json`.

### When Jira is switched on

1. The site owner adds the Jira product to the Atlassian site (an admin action in the Atlassian admin console) and creates a project with key `ORB`.
2. Create the tickets in that project (the file shows what each one says), or point the build at any existing ORB project.
3. Give the read-only service account Browse access to the project.
4. Build with live tickets instead of the file: replace `--jira-json eval/orbit/jira.json` with `--jira-url https://<site>.atlassian.net --jql "project = ORB"`.

Not run: no Jira site was available, so the live path is untested here.
