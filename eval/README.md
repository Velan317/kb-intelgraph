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
| Conversations | 15 fictional multi-turn conversations (33 turns) on the same sample: follow-up by pronoun or ellipsis, answer to our own question back (by name and by position), topic switch, follow-up that must refuse, a second person who must not see the first person's conversation, sign-out. Written 2026-12-28 before any conversation tuning | `... --conversations eval/requests/conversations.json` (needs `--answer` for a meaningful score) |
| Manual | 50 questions on a public NIST manual (235 sections): direct, reworded, two-section, unanswerable | `eval/manual/fetch.sh`, then `... --map-only --pages ~/.cache/kb-eval-manual/pages.json --requests eval/manual/questions.json` (see `manual/README.md`) |

Modes: `--reranker standin` (no model, seconds), `--reranker local` (local cross-encoder; downloads a model), `--reranker llm
--answer --embed local --map-only` (the hosted model re-ranks, writes and guards the answer; the production setup). Each run
ends with a line `per request: live_calls, model_calls, seconds; model failures N`. **A hosted run with model failures is not
a valid score**: the model was not reached for part of it. Also grep the run's log for `LLM re-rank failed|answer
failed|unavailable|TimeoutError`.

### Latest numbers

**2026-12-29, after the full-test fixes** (frozen snapshot `snap-fix`; logs and result files in
`~/Projects/kb-intelgraph-eval/fix/`). The hosted endpoint refused calls for most of this round ("cannot create or query
foundation model endpoints", DNS and token-refresh errors on the machine), so only one hosted run is a valid score:

| Mode | Sample | Held-out | Reworded | Manual | Conversations | Model failures |
|---|---|---|---|---|---|---|
| Hosted (2026-12-28 evening, valid) | 49/50, wrong product 0; same ids as before (R25 still misses its related ticket) | not valid: 50 model failures (30/46 scored) | not valid: 42 model failures (7/30 scored) | not run (endpoint down) | not run (endpoint down) | 0 / 50 / 42 / - / - |
| Local ranker (quality.yml flags) | 45/50, wrong product 0 | 34/46, wrong product 0 | 17/30, wrong product 0 | - | - | none (no model) |
| Stand-in ranker | 50/50 | 30/46, wrong product 1 (H09, unchanged) | 11/30 | 28/50, fetch_recall 33/40 | 29/33 | none |

Against the runs before the fixes: local ranker identical id by id on all three sets; stand-in identical except held-out
H19, now refused: it had "passed" on a test function's passage (`tests/test_orbit.py`), which is no longer evidence for a
documentation question (finding M12). On the 16 held-out requests the hosted run scored with no model failure, 15 passed;
H05 went from partly answered to refused by the citation check (not explained; the page states "08:00" and the time rule
accepts it, so most likely run-to-run variance of the judge). Held-out, reworded, manual and conversations still need a
hosted run once the endpoint answers again; the 2026-12-28 numbers below stand until then. Since this round a scored run
with any model failure exits 1 (`--allow-model-failures` to override), and `fetch_recall` reads n/a on console-only runs
(`--answer`, conversations) instead of a false 0.

**2026-12-28 (before the fixes)**

Final numbers of this round (2026-12-28, frozen snapshot `snap-chat`, hosted model, map-only + live search, defaults: 30 pages
read, second look on a miss on (`KB_ESCALATE`), model-written searches, question model, re-rank retry and the always-on loop
off, product rule on). The 2026-12-24 row is the baseline before this round. Logs: `~/Projects/kb-intelgraph-eval/chat/r1-*`.

| Mode (date) | Sample | Held-out | Reworded | Manual | Conversations | Model failures |
|---|---|---|---|---|---|---|
| Hosted (2026-12-28) | 49/50, wrong product 0 | 45/46, wrong product 0 | 22/30, wrong product 0 | 47/50, wrong product 0 | 32/33 turns, wrong product 0 | 0 / 0 / 0 / 0 / 0 (one second-look call hit its 40 s cap on held-out; counted as a model failure from now on) |
| Hosted (2026-12-24) | 48/50, wrong product 1 | 42/46 | 21/30, wrong product 1 | 47/50 | not run | 0 |

Manual by type: direct 20/20, two-section 5/5, unanswerable 10/10, reworded 12/15 (unchanged).

Changes per set: Sample R18 now refused (was answered from another product's page); R25 still misses its related ticket. Held-out H45 is still asked back between two products. Held-out H25 now refused, H24 now
answered through the second look, H38 passed this run (it varies run to run). Reworded P24 and P26 now pass, P13 now fails
(refused at the evidence gate, 0.27; was 0.90), P02 is no longer asked back but now ends "nothing found". Conversations: the one
failure is C06.1, a first turn ("What are the quiet hours in Orbit Notify?") where code passages outranked the page and the
citation check refused the draft; its follow-up C06.2 refused as expected.

Cost per request (all five runs, from each response's trace): ordinary 179 requests: 7 live calls, about 29 pages read, 3.0
model calls (one re-rank, one answer, the rest citation-check judges), 5.7 s median / 14.8 s mean (the endpoint pauses about
60 s beyond about 3 concurrent calls, which inflates the mean); follow-up 10 turns: 7 live calls, 4.0 model calls (no extra
call type: more judged sentences), 5.1 s median; escalated 18 requests (second look on a miss): 2.2 model calls on average (re-rank,
the loop call, a second re-rank when it opened pages; no answer call, since all but one stayed refused), 6.2 s median. The live
read the second look makes was not counted in `live_calls` in this run; it is from now on.

Second look (`KB_ESCALATE`, default on by this measurement): it ran on 18 of 209 requests, answered 1 (held-out H24, correct),
and left every expected refusal refused (manual unanswerable 10/10, sample and held-out traps unchanged). A small sample: a
wrong rescue would show up as a should-refuse failure in these sets first.

What is still short: Reworded is under the bar (22/30): developer requests in "add X feature for my existing codebase" form whose
related files are not shown (P07, P11), that end "nothing found" or at the evidence gate (P02, P13, P14), one asked back between
two products (P09), one that should refuse (P28) and one that should be asked back (P30). Manual reworded is 12/15. These are
retrieval and ranking misses on reworded developer requests, not conversation issues.

Limits: fictional data and one public manual only, nothing on real company content. The sample set was used for tuning, so
its score flatters the rules. The conversation set was run with the stand-in ranker while the feature was built; that run found
two bugs (the scorer posted each turn twice; a follow-up too vague on its own, such as "who does it page?", was treated as a
vague request and asked back), both fixed in code, no expectation changed.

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
