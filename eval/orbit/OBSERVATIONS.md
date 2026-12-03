# Test observations (observe only: no fixes until testing is done)

Changed mid-test before the observe-only instruction (left in place): intelgraph Markdown code-reference
detection; one repair pass in kb.docs_from_code document.

| # | Observation | Where |
|---|---|---|
| 1 | Graph missed the answer page for "texts" vs "SMS" wording (O03) | page selection, 15/16 |
| 2 | Messy pages only: 0/5 escalation answers right, each confident and cited | live pipeline |
| 3 | Answer guard checks answer-matches-source, not source-is-correct | guard |
| 4 | Audit found 9 real contradictions, missed ~5 planted (all of the meeting-notes page: 0 found) | docs_from_code audit |
| 5 | One audit finding was a question on the page, not a contradiction | docs_from_code audit |
| 6 | First document run dropped a true fact (duty contact rule); judge rejected it | docs_from_code document |
| 7 | Live questions took 25-54 s each | live pipeline |
| 8 | Jira not active on the Atlassian site (API 404): tickets are references only | environment |
| 9 | KB Confluence sign-in expired after 11 days; needed manual browser approval | connector |
| 10 | Two model-loading runs overlapped (my live run and the agentic agent's); both capped, but breaks one-at-a-time | process |
| 11 | Agentic retries can turn a correctly refused trap into an answer; agent added a higher bar for retries | agentic (dev set) |
| 12 | With the generated page present: 3/5 right, 0 wrong values, 2 refused ("no claim survived verification") although the generated page was retrieved first and states the answer (E3 limit per hour, E5 duty contact) | guard / live |
| 13 | Messy pages are still retrieved alongside the generated page; nothing marks one page as more trustworthy than another | ranking |
| 14 | E1 and E4 were "partial": the guard removed part of a correct draft | guard |
| 15 | Live questions with the generated page: 22-66 s, 2.9k-4.5k tokens each | live pipeline |
| 16 | Agentic search changed no outcome on the development set: 36/40 with and without; it has never rescued a question in any run | agentic (dev set) |
| 17 | The 4 dev-set misses are 3 confident wrong-page answers (relevance 0.60-0.99) and 1 missing-setting refusal: a retry on thin evidence cannot reach them | retrieval / rerank |
| 18 | Trap questions with the hosted reranker: only 6/10 refused on the dev set; D47-D50 leak on the first pass | rerank / evidence gate |
| 19 | A retried question cost 18.6k tokens and 20.6 s (vs ~4.8k and 3.6 s); retried lab questions took 10-83 s | agentic |
| 20 | Retry bar (0.70) is tuned on two data points with one reranker | agentic |
| 21 | Hosted reranker gives +/-1 run-to-run variation on the 40 lab scenarios | rerank |
| 22 | Missing-setting refusals spend ~4k tokens on reranking before refusing | first-pass logic |
| 23 | Demo console on :8770 still runs old code (needs restart for the agentic flag); its checkbox was not opened in a browser | console |
| 24 | Service: an identical request retried within the same second is refused as a replay (1 s timestamp resolution) | service |
| 25 | Service: unverified whether the OAuth client writes a registration file to the token path that is never removed | service |
| 26 | Job secrets: reading them via dbutils from a serverless job is assumed, not proven; needs a real job run | deploy |
| 27 | One test run printed "libc++abi: recursive_mutex lock failed" after passing; did not recur; cause unknown | tests |
| 28 | deploy README still says "247 pass" from an older Python 3.11 run | docs |
| 29 | BLIND SET (heldout4, 50 questions): retrieval 17/40 (42.5%) without the loop, 21/40 (52.5%) with it; earlier sets scored 90%. Not yet diagnosed: random pages from all 794 unused (earlier sets used a 60-page pool), heavier paraphrase, or a scoring mismatch | retrieval (top priority) |
| 30 | Blind set traps: 5/10 refused without the loop, 4/10 with it (G42 leaked through a retry despite the 0.70 bar) | agentic / evidence gate |
| 31 | Agentic search rescued 4 blind questions (G08, G15, G17, G30); cost 5,926 vs 4,727 tokens and 7.4 vs 3.2 s per question; 9/50 retried | agentic |
| 32 | Agentic search is not wired into the service (/api/read) and not deployed | service |
| 33 | Agentic search and docs-from-code are documented only in their file headers: not in the deploy README, repo README or Rev C solution document | docs |
| 34 | Rev C solution document still carries the earlier accuracy figures | docs |
| 35 | Blind set end to end: 16/40 correct answers (40%); traps refused 10/10 once the answer guard runs; 5,858 tokens/question | end to end |
| 36 | Blind set: the right page reached the sources for only 18/40 questions: the loss is in page selection (graph + search), before ranking | page selection (root of #29) |
| 37 | Live sample project (20 questions, real Confluence): 14/16 correct, right page 16/16, traps 4/4, with and without the loop; mean 39-40 s per question | live |
| 38 | O07 and O11: right page retrieved, answer still incomplete (O07) or refused (O11) | guard / answer |
| 39 | On the live sample the loop fired once (a trap, stayed refused) and changed no outcome | agentic |

## After the fix phase (2026-11-30)

| Measurement | Before fixes | After fixes |
|---|---|---|
| Hard set heldout4 (now a tuning set), right evidence | 17/40 | 31/40 (30 strict) |
| Development set heldout3, right evidence | 36/40 | 39/40 |
| Lab scenarios | 37/40 | 37/40 |
| BLIND heldout5 (scored once): right evidence | n/a | 39/40 without and with the loop |
| BLIND heldout5: traps refused at retrieval | n/a | 6/10 without the loop, 5/10 with |
| BLIND heldout5 end to end: correct answer / traps refused | n/a | 33/40 / 10/10; 5,619 tokens per question |
| Live sample project, 20 questions | 14/16, traps 4/4 | 14/16, traps 4/4 (O11 now gives the 45-minute rule but as "partial"; O07 still wrong) |
| Messy pages + generated page, 5 questions | 3 right, 0 wrong, 2 refused | 3 right, 1 WRONG (E2 answered from the messy page), 1 refused |
| docs_from_code audit, planted contradictions found | 9-10/15 | 13/15 |

Still open after fixes:
- Nothing tells the system which page to trust: E2 was answered from the messy page even with the generated page present (obs 3, 13).
- E5 (duty contact) still refused; O07 (quiet-hours exceptions) still answered with a neighbouring fact.
- Blind set: 6 questions had the right evidence but no correct answer (97.5% -> 82.5%): not yet examined.
- Trap refusal at the retrieval stage is 5-6/10; the answer guard has caught every leak so far.
- Agentic search: no gain on heldout3, heldout5 or live; +4 on heldout4 before the page fix, 0 after; one extra trap leak on heldout5.
- Jira inactive on the site; hourly job undeployed (needs credentials); job secret access unproven.

## Page trust (2026-11-30)

What was built: `kb-service/src/kb/page_trust.py` gives each fetched page a level (trusted, normal, doubtful) from signals
in the page itself, with no model call. When passages that cleared the evidence gate come from both a doubtful and a
non-doubtful page, the doubtful page is set aside and listed (`set_aside`); when only doubtful pages answer they are kept
with a `trust_note`. Signals: a copy/old/draft marker in the title (brackets, next to a separator, "copy of", "(2)"),
labels or status, a cleaner page with the same title, an older page with the same title, and intelgraph's stale flag.
The signal lists were written before looking at the questions.

How it was measured: the replay `eval/orbit/trust_replay.py` serves the 14 pages of `pages.json` (it already holds the three
messy pages and the generated page) through the real AgentKBLayer with a fake fetch (the 5 pages whose words overlap the
question most), hash embeddings, the local re-ranker, model `databricks-qwen3-next-80b-a3b-instruct`. No live Confluence.
The escalation set is 5 questions and has been used before: it is a development set, not a test. Files: `trust-evidence.json`
(evidence only), `trust-answers.json` (answers, guard result, pages per question).

| Question | Pages supplying evidence before | After | Set aside | Answer before | Answer after |
|---|---|---|---|---|---|
| E1 | Delivery Retry Policy, generated page, Release Notes, Overview | same | none | right (240 s) | right |
| E2 | generated page, "escalation stuff (OLD??...)", "Escalation Policy v2 FINAL (copy) (2)" | generated page only | both messy pages (title marked in brackets; the copy also has a cleaner same-topic page) | WRONG (push, email, SMS) | right (push, sms, voice) |
| E3 | the copy, generated page | generated page only | the copy | right, "partial" | right, "answered" |
| E4 | the copy, generated page, the old notes, DLQ runbook | generated page, DLQ runbook | the copy, the old notes | right | right |
| E5 | generated page, the copy (low relevance), DLQ runbook | same | none: the copy's passages scored 0.02-0.08, below the gate, so the rule did not apply | right | right |

- Escalation set: 4/5 right before, 5/5 after, 0 wrong values after. This replay is not the earlier live run (that one had
  3 right, 1 wrong after the fix phase): page selection here is a crude stand-in, so the before column differs from the live one.
  The one change that matters is E2, the question this was built for.
- 20 orbit questions: the same pages supplied evidence before and after for every question (nothing set aside, no note), so
  trust cannot have made any of them worse. With trust on, 13/16 answerable were right and 4/4 traps refused, 0 wrong values.
  The three misses (O02 partial, O05 and O07 refused) were not compared with a before-run of answers (only evidence was);
  O05 is a page the crude fake fetch did not pick. The live figure was 14/16.
- Fetch metadata: the Confluence page read returns `status`, version number and save time with the page, so those are passed on
  (checked against a read of one page through the Atlassian connector available here, not through the service's own client).
  Labels are NOT in that response and would cost another call per page, so the labels signal exists but is unused today.
  The test pages have no dates that differ, so the age signal was not exercised on them.

Still open:
- Two pages that both look clean but disagree are not resolved (nothing marks either one).
- "Notes 12/03 sync" has no marker in its title, so it is "normal"; it is only left out when it does not answer.
- A doubtful page below the evidence gate stays in the sources (E5) next to the good page; it is labelled, not removed.
- A doubtful page on a different sub-topic is set aside whenever a clean page also answers; if that page holds the only
  fact needed, the answer can lose it.
- Same-title age rule uses a 30-day gap; not tested on live pages.
- The stale flag only exists when the graph was built with history and page edit dates.
