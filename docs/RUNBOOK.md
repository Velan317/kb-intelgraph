# Runbook: the KB service on Databricks

Short and plain. Details live in `kb-service/deploy/databricks/README.md`. Everything here that has never been run on a real
workspace says so. Placeholders: `<profile>` (Databricks CLI profile), `<target>` (`dev` or `prod`), `<vars>` (the `--var catalog=... --var schema=... --var admins=...`
flags, plus `--var run_as_sp=...` for prod), `<volume>` (`/Volumes/<catalog>/<schema>/kb_assets`).

## Deploy
1. `cd kb-service/deploy/databricks && ./build.sh` (builds `dist/`; needs `uv`).
2. `databricks bundle validate -t <target> -p <profile> <vars>`
3. `databricks bundle deploy -t <target> -p <profile> <vars>`, then `databricks bundle run kb_service -t <target> -p <profile> <vars>`.

Dev: run on a dev workspace. Prod: not yet run on a real workspace (see the README, "Production").

## Roll back a bad deploy
Check out the previous good commit, then run the three deploy steps again. Not yet run on a real workspace.
To remove everything the bundle made: `databricks bundle destroy -t <target> -p <profile> <vars>` (asks first).

## Roll back a bad graph
Every refresh keeps the graph it replaces in `<volume>/history/` (newest 10; `KB_HISTORY_KEEP` or the job's `--keep` changes that).
Copies made before map only (2026-12-17) hold page bodies: delete them, do not restore them (deploy README, "Map only"). Not yet run on a real workspace.
1. List the versions: `databricks bundle run kb_rollback -t <target> -p <profile> <vars> --params restore=` and read the task output.
2. Publish one: `... --params restore=graph-<stamp>.db`. The file it replaces is kept too, so a rollback can be undone.
3. The app picks the file up within about 5 minutes. Check Settings: "Last built" and the node count.

A refresh that fails or trips the guard never replaces the published graph, so most bad builds need no rollback.
The side file `graph.state.db` (reviewer verdicts, drafts, the snapshot the change history is computed against) is pulled before each build
and published after it, with the same history (`history/graph.state-<same stamp>.db`, same keep). A rollback to `graph-<stamp>.db` restores the
state file of that build too; if none was kept for that stamp (builds before this change) it restores the graph only and the output says
"graph only". The first build after this change has no state to pull and is the history baseline. Not yet run on a real workspace.
Verdicts cannot be entered on the deployed app (its map is read-only and the review routes answer 404): the file carries history and any verdicts brought in from another deployment.

## Alerts
All three jobs email the addresses in the bundle variable `alert_emails` when a task fails. Empty = nobody is emailed; check the Jobs page.

| Job / task | It failed because | Do this |
|---|---|---|
| `kb-refresh` / `build_graph` | The build or its guard failed, or the previous graph could not be copied to history. Published graph is unchanged. | Open the run output. A guard trip means a source shrank badly: check the source. A Confluence/Jira login error: see "Rotate the Atlassian token". |
| `kb-ops` / `graph_fresh` | `graph.db` is missing or over 3 hours old, or the Atlassian token is within 14 days of the expiry date entered on Settings (or past it). | Check `kb-refresh` runs (is it paused? failing?). For the token, rotate it. |
| `kb-ops` / `audit_alerts` | An agent is over its read, distinct-user or denial limit in the last hour, there are many denials from unknown callers, an audit file's hash chain is broken, or there are no audit files. | Read the JSON in the output (counts only). Over a limit: ask who runs that agent; if unexplained, disable it (below). Broken chain: treat as tampering or a damaged upload; keep the file, do not edit it. |
| `kb-ops` / `audit_retention` | A file older than the retention failed its hash-chain check and was left in place. | Same as a broken chain. The task keeps failing until the file is dealt with. |

The Settings page also shows a warning under the Atlassian token when it is within 14 days of the entered expiry date, past it, or when the last connection test was refused by Atlassian.
All of these tasks are written but not yet run on a real workspace.

## Disable an agent
Settings page, section 6 "Agents", press Disable next to the agent. Requests from it get a 403 within about 10 seconds on every instance; nothing is deleted. Enable puts it back.
(Admins only. Run against a fake store, not yet on a real workspace.)

## Rotate keys and the token
Not yet run on a real workspace for any of these. Secrets are read when the app starts, so restart the app after changing one.
- **Shared signing key** (`signing-key` in scope `kb-service`): `databricks secrets put-secret kb-service signing-key -p <profile>`, restart the app, and give every agent the new key at the same time: requests signed with the old key are refused.
- **One agent's key** (the JSON secret behind `KB_AGENT_KEYS`, prod only): change that agent's entry, `put-secret` the whole JSON again, restart the app, give the agent its new key. Other agents are unaffected. If the secret is not set up yet, see the README, "Production".
- **Context key** (`KB_CONTEXT_KEY`): replace it and restart; answers already issued stop verifying after the restart (agents just read again).
- **Atlassian API token**: create a new read-only token in Atlassian, paste it on Settings step 1, enter its expiry date in the field next to it, Save, then Test connection on Confluence and Jira. The old token is overwritten. Press Build to confirm.

## Audit log: where it is and how long it is kept
- Each app start writes its own file `audit-YYYYMMDD-HHMMSS-<id>.jsonl` on the app's disk (lost on restart) and uploads it every 5 minutes, and once more on a clean stop, to `<audit volume>/audit/<app>-audit-YYYYMMDD-HHMMSS-<id>.jsonl`. A restart adds a file; it never replaces one, and each file is a complete hash chain that verifies on its own. Files from before this change (`<app>-audit-YYYYMMDD.jsonl`) are still read by the alert check and retention. Not yet run on a real workspace.
- Can still be lost: events written since the last upload when the app is killed or crashes (up to 5 minutes). The durable option is the Lakebase-backed log (set `LAKEBASE_*`), which is not deployed and not read by these checks. Days with a restart before this change keep only the events after the last restart.
- Retention: `kb-ops` / `audit_retention` moves files older than 365 days (by the date in the file name) to `<audit volume>/audit/archive/` after verifying each one. Never fewer than 30 days; nothing is deleted. Change the number in `databricks.yml` (the task's `--retention-days`). By hand: `python -m kb.ops_checks --archive-audit <audit folder> --retention-days 365`.

## `/api/health` shows `graph_stores_content: true` after the 2026-12-28 update (old section headings)
Graphs built before 2026-12-28 could hold a `#` comment from a code block (`<pre>`, `<code>`, a code macro) as a section
heading. The graph cannot tell those from real headings once the page text is gone, so a graph without the new heading mark
(`meta.headings_rule = 2`) now counts as storing content: a deployed app refuses to publish or load it. To fix: run `kb-refresh`
(any build strips the old headings first, then writes headings again under the new rule for every page it reads; an incremental
build leaves pages it did not re-read without headings until the next full build), or run a full build with `--force` if the
guard objects. Then delete the old copies in `<volume>/history/` (they hold the old headings). Tested locally only: a tester
graph from before the change (12 pages with headings) showed `graph_stores_content: true`; the strip step every build runs first cleared it.

## `/api/health` shows `audit_truncated: true`
The running process found its audit file shorter than it left it: lines were cut off the end. Keep the file and the volume copy,
compare their last `seq`, and treat it as tampering. The flag resets on restart (each start writes a new file). Tested locally only.

## Restore from the volume history
`<volume>/history/` holds `graph-<UTC stamp>.db` (and, from before map only, `vectors-<UTC stamp>.db`, to be deleted); the stamp is when the file was replaced. See "Roll back a bad graph". There is no history for the models folder or the audit files.

## `/api/health` shows `graph_sources_failed`
How many sources the last graph build could not sync (`0` = all synced); an admin sees their names on the Settings page (graph section). The build was marked `degraded` and the graph was still published, so the app serves what it had for those sources.
Open the last `kb-refresh` run output and read `source_errors`; fix the cause (usually the Atlassian token or a changed address) and run `kb-refresh` again. The graph server's own `/health` shows the same list as `source_errors`. Tested locally only.

## The guard refuses to publish
The `build_graph` task fails with `refusing to publish: sources or link types shrank more than 30% (<name> <old>-><new>, ...)` and "the previous graph is untouched". The published graph did not change.
First check the source: a wrong space or query, a lost permission or a deleted repository shrinks a graph. If the shrink is real and expected (a space was archived on purpose), run the build by hand with `--force`. Otherwise do not force it.
Not yet seen on a real workspace.

## `reconcile_skipped` in a build report
A source's list of live items failed, was empty, or would have removed more than 30% of a source of 50 or more items, so nothing was deleted for it and old items may stay in the graph. Check the source. Once the source lists correctly again, the next build removes the items that are really gone.

## Turn on audit signing
Optional. Create an Ed25519 private key (PEM, or 64 hex characters), put it in the scope as `KB_AUDIT_NOTARY_KEY`, add it to the app's environment by hand (the bundle does not set it, because a reference to a missing secret breaks the deploy), and restart the app. `/api/health` then shows `audit_signed: true`. An invalid key stops the app at start. Whether lines written before the key was set stay unsigned was not checked. Not yet run on a real workspace.

## `/api/read` answers 403 "that Atlassian token does not belong to this user"
The agent sent an Atlassian token, and the service asked Atlassian (`GET /me`) who it belongs to; the owner is not the `user` named in the request, or Atlassian could not be asked (the service then refuses). Check that the agent sends the token of the person it names, and that the token has the `read:me` scope. The audit log records "token owner is not the claimed user". The result is cached for 5 minutes. Not yet tried against real Atlassian.

## Request limits (2026-12-28)
`/api/read` and `/api/guard` refuse a body over 16 MB with 413 before reading it (attached files about 12 MB decoded in all);
the console ask refuses a body over 64 KB. The question and `previous` fields are at most 2,000 characters on both paths;
invalid base64 in `files` is a 400. A failed live read answers 502 (`{"error": "read_failed"}`), never a bare 500.

## Look up one request (a person or an agent quotes a request id)
Every `/api/read` and console question has a request id. People see it under the answer ("How this was answered"); agents get
`request_id` in the body and the `X-Request-Id` header. Tested locally only.
1. App logs (the app's Logs tab, stdout): search for the id. The line is `{"event": "kb_request", "request_id": ...}` with the
   outcome (`answered`, `question_back`, `not_found`, `refused`, `no_answer`, `chat`, `error`), the HTTP status, the stages with milliseconds and the
   counts (`live_calls`, `live_failures`, `pages_read`, `model_calls`, `model_failures`). It never holds the question or any page text.
   The id is always the service's own (since 2026-12-28); if the agent sent its own `X-Request-Id`, search the log for
   `"client_request_id":"<its id>"` to find the service's id, then use that below.
2. Audit files: every entry of that request carries `"request": "<id>"`. For example
   `grep '"request":"<id>"' <audit volume>/audit/*.jsonl`. The `kb_layer_read` entry says which sources were returned and why
   a read was refused.
3. Reading the result: `model_failures` above 0 means the model endpoint did not answer for part of the request (the service
   fell back: local re-ranker, or evidence shown without a written answer: outcome `no_answer`). `live_failures` above 0 means
   some live page reads failed (429, time-out) and the answer rests on the pages that were read; the response says so in
   `live.read`. `error` with status 502 is a failed live read (retry); status 500 is a bug: keep the id and the log line.
   A stage with `"error"` (for example `llm_rerank`) names the exception type of the step that failed.

## Metrics
`GET /api/metrics` (Prometheus text; an admin identity in `KB_ADMINS`, or a signed agent request with an empty body) and the
`requests` block on `/api/health`. **Counters are per process and reset when the app restarts**; the app runs one process.
Watch `kb_model_failures_total` against `kb_model_calls_total` (the hosted endpoint stalls about 60 s beyond about 3
concurrent calls) and the share of `outcome="error"`. p50/p95 on `/api/health` are bucket upper bounds; `null` means no
requests yet or above 120 s. Nothing scrapes these yet: no alert is wired to them. Tested locally only.
