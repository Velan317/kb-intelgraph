# eval/

Question sets, checkers and recorded results from testing the KB service.

## The question sets (each has 40 answerable questions plus traps, except `heldout.json`: 40 plus 8)

| File | Role today |
|---|---|
| `heldout.json`, `heldout2.json`, `heldout3.json` | Used while building and tuning. Spent: a score on them is a tuned score. |
| `heldout4.json` | Hard, heavily reworded questions. Scored blind first (17/40 right evidence), then used for tuning. Spent. |
| `heldout5.json` | Blind set, scored once after the fix phase (see `orbit/OBSERVATIONS.md`). Spent after that scoring: any change tuned on it needs a new blind set. |
| `orbit/questions.json` | 20 questions on the fictional sample project. Written by the author of the pages: a smoke test, not an accuracy measurement. |

The lab knowledge base behind the first five sets (914 pages, served by a local Confluence simulator) is not published.

## What runs from a clone

- The question sets: `heldout*.json`, `heldout2_pages.json`, `heldout3_pages.json`, `orbit/`.
- The recorded results: `verify-report.json`, `recovered/`, `trace/`, `data/` and `orbit/OBSERVATIONS.md`.
  Read `orbit/OBSERVATIONS.md` before quoting any figure.
- The sample-project files in `orbit/` (`pages.json`) work with the commands in `docs/HOW_TO_USE.md`.

## What does not run from a clone

- The `heldout*_check.py` checkers and the shell runners (`a.sh`, `rest.sh`, `replay_heldout.sh`,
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
