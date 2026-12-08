# Threat model

Written from the code as it is today, not from plans. Where a control is a heuristic, or has never run on a real workspace, this page says so. Marks like `ponytail:` in the code are the author's own notes about such limits.

Where the data goes is in [DATA_FLOW.md](DATA_FLOW.md).

## What is protected

| Asset | Why it matters |
|---|---|
| Page text | Confluence content that only some people may read. Held in memory per request; in the graph file unless the build keeps titles only. |
| Titles in the graph | Page titles, code names and ticket titles can themselves be sensitive. They sit in the graph file and show on the map. |
| User tokens | A user's Atlassian token reads whatever that user can read. |
| Keys | The signing keys (`KB_SIGNING_KEY`, `KB_AGENT_KEYS`), the context key (`KB_CONTEXT_KEY`), and the admin's Atlassian and GitHub tokens in the settings store. |
| Audit log | The only record of who asked what. Its value is that it cannot be quietly changed. |

## Actors

| Actor | What they can do |
|---|---|
| User | Asks questions in the console, under their own Databricks login and their own Confluence grant. |
| Admin | Listed in `KB_ADMINS`. Connects sources, starts builds, switches agents off. |
| Agent | A prebuilt agent with a service principal and a signing key. Calls `/api/read` and `/api/guard`. |
| Compromised agent | An agent whose key and principal an attacker controls. |
| Outsider | Has no login. May reach the network address. |
| Malicious page author | Can edit some Confluence page, or attach a file to a request. Wants to steer the answer or the agent. |

## Trust boundaries

| Boundary | What is trusted across it |
|---|---|
| Platform identity header | `X-Forwarded-Email` / `X-Forwarded-User`, set by the Databricks Apps proxy. The service believes it. `KB_DEV_IDENTITY` is ignored when `DATABRICKS_APP_NAME` is set (`web_map.py`). |
| Signed requests | Every `/api/*` call carries a timestamp and an HMAC over the body (`service.py`, `agent_of`). This is a second factor beside the header. |
| The user's Confluence grant | Atlassian decides what a token may read. The service never widens it. The sign-in asks for read-only scopes (`confluence_connector.narrow_scope`). |
| The model endpoint | Receives page text and questions (see DATA_FLOW.md). Its replies are not trusted: every answer sentence is checked (`grounding.py`). |
| The volume | Holds the graph, the vectors, model files and a copy of the audit chain. Anyone who can write it can replace those files. |

## Threats

"Residual" is what is left after the control. It is not a promise that the control works on a real workspace.

| Threat | Existing control (file) | Residual risk |
|---|---|---|
| Compromised agent | Caller must map to an agent name (`KB_AGENT_PRINCIPALS`) and sign (`service.py`). Per-agent policy, default deny, per profile (`agent_kb_layer.py`, `data/zerotrust_policy.json`). Rate limits per agent (120/min) and per user (30/min) (`agent_controls.py`). An admin can switch one agent off (`web_settings.py`). Every call is logged. | It can read whatever the Atlassian tokens it holds can read, up to the rate limit. A switched-off agent is only noticed after the cache expires (10 s). Rate counters are per process. |
| Stolen signing key | The key alone is not enough: the call must also arrive with the platform identity of that agent's principal. Per-agent keys limit one theft to one agent. | With the shared `KB_SIGNING_KEY`, one theft covers every agent. Rotating a key means changing the env value and restarting. There is no tool for it. If the platform header can be forged (see "outsider on the network" below), the key is the only factor left. |
| Replay | Timestamp window of 300 s. A request already accepted is refused (`seen` in `service.py`). Optional nonce for callers that repeat a body within one second. | The replay cache lives in one process. A restart empties it, so a captured request can run again within its 300 s. More than one replica would not share it. |
| Forged or reused evidence seal | `/api/guard` recomputes an HMAC over the whole context, including `issued_to` and `issued_at`. It refuses a context issued to another agent or older than 900 s. `KB_CONTEXT_KEY` can be a key no agent holds, and the service refuses to start if it equals an agent's own key. | A seal is not single use: the same agent can guard many answers against one context for 900 s. If `KB_CONTEXT_KEY` is unset it falls back to the shared signing key, and then any agent that knows that key can forge a seal. The seal covers the evidence, not the answer. |
| Prompt injection in a page | Phrase scan over normalised text, zero-width detection, decoding of base64 and hex (`prompt_injection_scan.py`). A page that fails is withheld and listed. The model prompt says to use sources only (`generation.py`). The guard checks each sentence against the cited source (`grounding.py`). | The scan is a heuristic and says so in its own comments. A rephrased instruction passes. The guard stops invented facts, not an instruction that the page genuinely states. |
| Malware in a page or attachment | Raw bytes of an attached file go through ClamAV when installed, else a small heuristic (`malware_scan.py`). Exploit shapes (`exploit_scan.py`). Size limits, no macro Word files, no encrypted PDFs (`file_intake.py`). Files are held in memory only. `/api/health` says which scanner runs. | On Databricks the heuristic runs unless ClamAV is added to the image. The exploit scan does not defend against a zip bomb (its own comment). The read fetches page bodies, not Confluence attachments. When OCR is installed, figure text in a page is read and scanned as text. |
| A model that invents text | Four layers: evidence gate before the model, constrained prompt, per-sentence checks of citations and literal values, removal of unsupported sentences (`grounding.py`). Refusal when nothing is supported. | The entailment check is itself a model call. No layer makes invention impossible, and the code says so. The checks were tuned on the sample and lab sets, and not measured on a real workspace. |
| Admin mistake | Settings need `KB_ADMINS` and the console header (fail closed when empty). Input is checked again before use. No route returns a token. Every write, test and build is in the audit log. | An admin can connect the wrong space and publish its titles. There is no second approver and no undo except another build. |
| Stolen Atlassian token | Signed API: the token is written for one request and removed when the last request for that user ends (`service.py`, `hold_token`). Files are mode 0600 in a 0700 folder. Tokens are never logged (errors log the type only). Read-only scopes. | Console tokens stay on disk until the user signs out, and include a refresh token. They are not encrypted at rest. Anyone who can read the data folder can use them. The Databricks secret backend for admin tokens has only been tested with a fake client. |
| Poisoned graph build | The build runs in a child process with a minimal environment. Credentials go by environment only. The live graph is replaced only after a build succeeds (`settings_build.py`). The graph only chooses which pages to fetch. The answer evidence is fetched live under the user's token and scanned again. | A poisoned page can pull itself into the shortlist. The graph file carries no signature, so whoever can write the volume can replace it. I found no scan of page text at graph build time. |
| Map exposure of titles | The map is read-only, hides node text and review data, and needs a platform login (`web_map.py`). | Titles and code structure show to every logged-in person who can open the app, whatever their Confluence rights. A control to hide a source's titles from the map is being added. This page does not describe it until it ships. |
| Denial of service | Rate limits per agent and per user on `/api/read`. Question length cap in the console. Upload size caps. Page and passage caps per read. | The console ask route has no rate limit. `/api/read` has no body size cap in the service code. Limits are per process. One worker serves all requests, and re-ranking is CPU heavy. |
| Log tampering | Hash chain, one lock for all writers (`audit_log.py`). A broken line breaks every later hash, and `verify()` finds it. The chain is copied to the volume every 5 minutes. | Without a notary key the chain only proves nobody edited one line. An attacker who can rewrite the whole file can recompute every hash. The service does not set a notary key today. The Lakebase option has not run on a real workspace. The local copy is lost on restart until it is copied. |
| Outsider on the network | Every route needs the platform header. `/api/*` also needs a valid signature. | The service trusts the header. If the app were reachable without the proxy, the console, map and Settings would accept a forged identity, including an admin's. This relies on the Databricks Apps network boundary. |
| Feedback comments | Console feedback is limited to 500 printable characters, one per answer, and linked to the ask by an id (`web_console.py`). | The comment is stored as typed, in the audit log, and cannot be removed. Users should not paste personal data into it. |

## Not covered

- Attacks on Confluence, Atlassian, or Databricks themselves.
- A person who has a legitimate grant and copies what they read.
- Side channels. Refusal wording and timing can show that a page exists.
