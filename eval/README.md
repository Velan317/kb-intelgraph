# eval/

Question sets, checkers and recorded results from testing the KB service.

## What runs from a clone

- The question sets: `heldout*.json`, `heldout2_pages.json`, `heldout3_pages.json`, `orbit/`.
- The recorded results: `verify-report.json`, `recovered/`, `trace/`, `data/` and `orbit/OBSERVATIONS.md`.
  Read `orbit/OBSERVATIONS.md` before quoting any figure.
- The sample-project files in `orbit/` (`pages.json`) work with the commands in `docs/HOW_TO_USE.md`.

## What does not run from a clone

- The `heldout*_check.py` checkers and the shell runners (`a.sh`, `rest.sh`, `replay_heldout.sh`,
  `combo/`, `verify.py`). They need the lab knowledge base of 914 synthetic pages, local model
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
