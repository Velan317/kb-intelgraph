# How to use kb-intelgraph

## What this is

kb-intelgraph has two tools that work together.

- **kb-service** answers questions from Confluence pages (a team wiki). It shows the evidence it used and checks the answer against that evidence.
- **intelgraph** builds a graph (a set of items joined by links) of code, commits, tickets and pages. It shows the graph as a map.

The repository also holds a sample project and the question sets used to measure results. Nothing has been measured on real company content yet.

## What you need before you start

- Python 3.11 or 3.12. The Databricks app runs Python 3.11.
- Git, if you want commit history in a graph. A folder without git still builds.
- For the tests: the packages listed below, and the ClamAV scanner daemon for some malware-scan tests. The `hash` setting (below) avoids downloading machine-learning models.
- For live Jira or Confluence: an Atlassian API token and your site address. A read-only account is recommended. Keep the token in environment variables, not in files: `ATLASSIAN_EMAIL` (your login email) and `ATLASSIAN_API_TOKEN`.
- For the Databricks deploy: a Databricks workspace, the Databricks CLI (`databricks`, used to log in and deploy), `uv` (a Python package tool) and zsh (the build script uses it). See the deploy steps below.
- For the question console and the map on Databricks: only a login to the workspace.
- For agentic search or documentation from code: a model endpoint. Optional.

Terms used below:

- **Virtual environment** (`.venv`): a private folder of Python packages for one project.
- **Graph file**: a single database file that holds one built graph. Pick any path you like.
- **Environment variable**: a named setting for a program, set in your shell before you run it.

## Quick start: see the graph map locally

This builds a small graph from the sample project and opens the map in your browser. Run every command from the repository root.

1. Create a virtual environment and install intelgraph:

   ```bash
   python3.12 -m venv .venv
   source .venv/bin/activate
   pip install -e "./intelgraph[all]"
   ```

2. Build a graph from the sample code and its Confluence export:

   ```bash
   intelgraph --db ~/intelgraph-demo.db build --repo orbit-notify=./orbit-notify --confluence-json eval/orbit/pages.json --jira-json eval/orbit/jira.json --project-keys ORB
   ```

3. Open the map. It runs on your own machine only, at `http://127.0.0.1:8740/`:

   ```bash
   intelgraph --db ~/intelgraph-demo.db ui
   ```

4. To stop the map, press Ctrl+C in the terminal.

Without `--db`, intelgraph uses its default graph file. That file is empty until you build a graph into it.

## Quick start: run the tests

There are two test suites. Run them separately.

**kb-service tests** (293 tests):

1. Install the service's packages. Do this in a virtual environment, as above:

   ```bash
   cd kb-service
   python3.12 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements-dev.txt
   ```

2. Run the tests:

   ```bash
   KB_EMBEDDING_BACKEND=hash PYTHONPATH=src python -m pytest -q tests
   ```

`KB_EMBEDDING_BACKEND=hash` tells the service to use a simple built-in stand-in for meaning search. It avoids downloading models. If ClamAV is installed on your machine, its scanner daemon (`clamd`) must be running, or the test run stops at the start with a message. Start it with `clamd --config-file=/opt/homebrew/etc/clamav/clamd.conf` (Homebrew on a Mac). With no ClamAV installed, the tests use a built-in simpler check.

**intelgraph tests** (46 tests):

```bash
cd intelgraph
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[all,dev]"
python -m pytest -q tests
```

The sample project has its own checks. See `orbit-notify/README.md`.

## Build a graph from your own repository and Confluence export

You can build offline from files you already have, or live from Jira and Confluence.

**Offline build.** Use a folder of code (a git repository is best) and a JSON file of Confluence pages:

```bash
intelgraph --db <graph file> build --repo <NAME>=<PATH> --confluence-json <pages.json> --project-keys <KEYS>
```

- `--repo` can be given more than once. Use `NAME=PATH`, for example `payments=../payments`.
- `--confluence-json` takes a JSON list of pages. Each page needs `id`, `title`, `spaceKey` and `body.storage.value`. The sample file `eval/orbit/pages.json` has this shape.
- `--project-keys` lists Jira project keys to look for in commit messages, separated by commas, for example `PAY,OPS`.

**Live build.** Set the two Atlassian variables first, then:

```bash
intelgraph --db <graph file> build --repo <NAME>=<PATH> --jira-url https://<your-site>.atlassian.net --jql '<JQL>' --space <SPACE_KEY>
```

- `--jira-url` can be left out if `ATLASSIAN_URL` is set.
- `--jql` picks the Jira issues to load.
- `--space` is the Confluence space key.
- Add `--incremental` to load only what changed since the last sync.
- Add `--guard` to publish only if no source shrank by more than 30 percent. Without `--guard`, the build publishes whatever it read.

For a whole setup in one file, copy `intelgraph/examples/intelgraph.toml` and run `intelgraph --config <file> build --guard`. Both examples are described in `intelgraph/README.md`.

## Deploy the service to Databricks Apps

Databricks Apps runs a web app inside your Databricks workspace. The deploy files are in `kb-service/deploy/databricks/`. The full guide is `kb-service/deploy/databricks/README.md`. Read it before you start.

1. Build the app folder and the intelgraph package. The script uses the intelgraph source in this repository. To use another copy, set `INTELGRAPH_SRC` to its `src/intelgraph` folder:

   ```bash
   cd kb-service/deploy/databricks
   ./build.sh
   ```

   The script writes `dist/kb-service/` and `dist/intelgraph-wheel/`. It needs `uv` and Python 3.11. If Python 3.11 is missing, the script says to run `uv python install 3.11`.

2. Log in to your workspace with the Databricks CLI:

   ```bash
   databricks auth login --host https://<your-workspace>
   ```

3. Check the bundle (the deploy definition in `databricks.yml`):

   ```bash
   databricks bundle validate -t dev
   ```

4. Create the one-time setup in the workspace. The deploy README lists each item in its step 3. In short: a secret scope named `kb-service` with the signing key and the list of calling agents, a volume for model files (`kb_assets`), a second volume for the audit copy (`kb_audit`), and your `intelgraph.toml` in the workspace.

5. Deploy the bundle, filling in your own names:

   ```bash
   databricks bundle deploy -t dev --var catalog=<catalog> --var schema=<schema> --var intelgraph_config=<workspace path to intelgraph.toml>
   ```

   The dev deploy in `eval/orbit/OBSERVATIONS.md` used `--select apps.kb_service` to deploy the app alone.

6. Run the graph refresh job once. The job is defined in `databricks.yml`, but it has not been run on Databricks yet:

   ```bash
   databricks bundle run kb_refresh
   ```

7. Start the app:

   ```bash
   databricks bundle run kb_service
   ```

8. Check the app. Open `<your-app-url>/api/health` while signed in to the workspace. The response should show `graph` and `vectors` as `true`. The `agentic` value is `true` only when a model is set.

9. Give each calling agent's service principal (the workspace identity an agent runs as) the `CAN USE` permission on the app. The request format agents must send is in `kb-service/deploy/databricks/README.md`. It is not repeated here.

To turn on agentic search, the deploy README's "Agentic search" section lists the two changes to make.

## Use the question console

The console is the web page at the root of the app, `<your-app-url>/`.

1. Open the app in your browser and sign in to Databricks if asked.
2. The first time, the page asks you to sign in to Confluence. Click **Sign in to Confluence**. A new tab opens. Approve the request there, then go back to the console and ask again. You do this once. Answers are read under your own Confluence access, so you see only the pages you may see in Confluence.
3. Type a question and click **Ask**.
4. Optional: tick **Retry search on thin evidence**. This is agentic search. It is off unless you tick it. It only works if the service has a model set (`KB_LLM`). Otherwise the search runs once.
5. If the pages do not answer the question, the console refuses. It does not guess.
6. To sign out of Confluence, click **Sign out of Confluence**.

## Use the graph map

There are two maps.

**On your own machine.** Run the local map from the quick start:

```bash
intelgraph --db <graph file> ui
```

It runs at `http://127.0.0.1:8740/` and only your machine can reach it. Use `--port` to pick another port. Use `--no-browser` to skip opening a browser.

**On Databricks.** The map is at `<your-app-url>/map`. It is read-only. Any workspace user who can open the app can see it.

> **Warning:** the deployed map shows page titles, ticket titles and code structure to every workspace user who can open the app. This is true even when that user has no Confluence access to those pages. Do not put anything in the graph that must stay private from those users.

Controls (both maps):

- Drag a node to move it. It stays where you drop it. **Unfreeze** releases dropped nodes.
- Click a node to see its links and its buttons (for example **Impact** and **Path to…**).
- The deployed map hides **Source**, **Draft tickets** and the other write or review buttons.
- **Graphs** (top bar) lists every repository with its node count. Pick one to open that repository's own graph in its own browser window, titled with the repository name. Picking it again brings the same window forward. **Open each in its own window** opens all of them; if your browser blocks some pop-ups, the list shows links to open them one by one. In a repository window, search, details and impact stay inside that repository, and a line tells you how many results are in other repositories (open the full graph for those).

## Generate or audit documentation from code

This tool is for when a documentation page is messy and the code is clear. It is a command-line tool. Nothing calls it, and it never publishes anything. It prints a draft or a list of findings for a person to review.

It needs a model. Set `KB_LLM` first. The app's `kb-service/deploy/databricks/kb-service/app.yaml` shows the form, for example `databricks:<endpoint-name>`. A local model also works.

Run these from the `kb-service` folder, with `PYTHONPATH=src`:

1. Write a page draft from the code:

   ```bash
   PYTHONPATH=src python -m kb.docs_from_code document ../orbit-notify/orbit/escalation.py --title "Escalation"
   ```

   Every line in the draft must cite the file it comes from. Lines the check cannot confirm are dropped, and the tool lists them on stderr.

2. Check an existing page against the code:

   ```bash
   PYTHONPATH=src python -m kb.docs_from_code audit ../orbit-notify/orbit/escalation.py --page <existing-page.md>
   ```

   The audit lists statements in the page that the code contradicts. Each finding quotes the code line that proves it.

A run reads at most 24,000 characters of code. Pass fewer files per run if you hit that limit.

## How accuracy was measured and where the results are

The main measured results are on a synthetic knowledge base of 914 pages. The questions were written for the test. They were scored once and never used for tuning.

- Right evidence was retrieved for 39 of 40 questions.
- The final answer was correct for 33 of 40 questions.
- All 10 unanswerable questions were refused.

An earlier, harder question set scored 17 of 40 before pages were chosen by meaning, and 31 of 40 after. That set was then used for tuning, so treat its later score as a tuned score.

Agentic search gave no measurable gain in testing, once pages were also chosen by meaning.

Nothing has been measured on real company content.

Where to look:

- `eval/heldout5.json` is the blind question set behind the first results. The checker files sit next to it as `eval/heldout5_check.py`.
- `eval/heldout4.json` is the harder set.
- `eval/orbit/OBSERVATIONS.md` lists what was measured, what changed, and what is still open. Read it before you quote any figure.

## Known limits and open items

- There is no settings page in the browser for connecting GitHub, Jira or Confluence. Sources are set in a configuration file, and credentials are stored as secrets.
- The scheduled job that rebuilds the graph is in the bundle, but it has not been run on Databricks.
- When a correct page and an outdated page both exist, nothing yet tells the system which one to trust.
- Malware scanning on Databricks uses a simpler built-in check. The ClamAV scanner is not available there.
- The deployed map shows titles and code structure to every workspace user who can open the app (see above).
- Agentic search is off unless you turn it on. It needs a model.
- Accuracy has been measured only on synthetic data.

## Where things live

| Path | What it is |
|---|---|
| `kb-service/src/kb/service.py` | The service: the signed API for agents, and the app setup |
| `kb-service/src/kb/web_console.py` | The question console (`/`) and its Confluence sign-in |
| `kb-service/src/kb/web_map.py` | The read-only map page (`/map`) |
| `kb-service/src/kb/agentic.py` | Agentic search: the optional retry |
| `kb-service/src/kb/docs_from_code.py` | Documentation from code: `document` and `audit` |
| `kb-service/tests/` | The service tests |
| `kb-service/requirements.txt` | Python packages for the service |
| `kb-service/requirements-dev.txt` | Everything the tests need (installs the files above and the Databricks ones) |
| `kb-service/data/zerotrust_policy.json` | Which agents may read what (the only file kept in `data/`) |
| `kb-service/deploy/databricks/` | Deploy files: `build.sh`, `databricks.yml`, `README.md` |
| `kb-service/deploy/databricks/kb-service/app.yaml` | App settings (`KB_LLM`, `KB_EMBEDDING_BACKEND`, and others) |
| `kb-service/deploy/databricks/jobs/` | The refresh job's scripts |
| `intelgraph/src/intelgraph/cli.py` | The `intelgraph` command and its options |
| `intelgraph/src/intelgraph/build.py` | The build steps |
| `intelgraph/src/intelgraph/ui.py` | The local map (`intelgraph ui`) |
| `intelgraph/src/intelgraph/server.py` | The team server (`intelgraph central`) |
| `intelgraph/examples/` | Example configuration files (`intelgraph.toml`, `agents-local.toml`) |
| `intelgraph/tests/` | The intelgraph tests |
| `orbit-notify/` | A small fictional project used as test material |
| `eval/` | Question sets, checkers, test runners and recorded results |
| `eval/orbit/OBSERVATIONS.md` | What was measured and what is still open |
