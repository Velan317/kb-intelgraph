"""Central server configuration: one TOML file listing the sources. Secrets never go in it; each
source reads its credentials from environment variables (see README).

    db = "/srv/intelgraph/graph.db"
    workdir = "/srv/intelgraph/work"            # repo clones and pinned-version snapshots
    project_keys = ["PAY", "OPS"]               # Jira projects to recognise in commits and chat

    [server]
    host = "0.0.0.0"
    port = 8740
    users = "/srv/intelgraph/users.json"        # per-person tokens (intelgraph user add)
    nightly = "02:00"                           # UTC: full rebuild, catches deletions
    poll_minutes = 15                           # fallback sync for anything without a webhook; 0 = off
    alert_webhook_env = "INTELGRAPH_ALERT_WEBHOOK"
    gold = "/srv/intelgraph/gold.json"          # optional accuracy gate, re-run after each full build

    [[repos]]
    name = "agent-kit"
    url = "https://github.com/acme/agent-kit.git"   # or path = "/srv/code/agent-kit" (used as-is)
                                                     # or remote = true: read through the API, never cloned
    branch = "main"
    github = "acme/agent-kit"                        # pull requests and review comments

    [jira]
    url = "https://acme.atlassian.net"
    jql = "project in (PAY, OPS)"
    dev_panel = ["GitHub"]                      # code hosts to read from Jira's development panel

    [confluence]
    url = "https://acme.atlassian.net"          # defaults to jira.url
    spaces = ["ENG"]

    [jenkins]
    url = "https://jenkins.acme.internal"
    jobs = { "agent-kit/main" = "agent-kit" }   # job path -> repo name

    [gerrit]
    url = "https://gerrit.acme.internal"
    projects = { "platform/agent-kit" = "agent-kit" }

    [slack]
    channels = ["C0123456"]

    [teams]
    channels = [{ team = "<team id>", channel = "<channel id>" }]

    [databricks]                                # read-only: DATABRICKS_HOST + DATABRICKS_TOKEN env
    host = "https://adb-123.azuredatabricks.net"
    endpoints = { "requirement-agent" = "agent-kit" }   # serving endpoint -> repo it deploys (optional)

    [writeback]                                 # approved drafts only; off unless enabled
    enabled = false
    jira_project = "PAY"
    confluence_space_id = "123456"              # numeric id (Confluence v2 API), not the key
"""
import tomllib
from pathlib import Path

DEFAULTS = {
    "server": {"host": "127.0.0.1", "port": 8740, "users": "", "nightly": "02:00", "poll_minutes": 15,
               "alert_webhook_env": "INTELGRAPH_ALERT_WEBHOOK", "gold": ""},
    "repos": [], "project_keys": [],
}


def load(path: str | Path) -> dict:
    cfg = tomllib.loads(Path(path).read_text())
    for k, v in DEFAULTS.items():
        if isinstance(v, dict):
            cfg[k] = {**v, **cfg.get(k, {})}
        else:
            cfg.setdefault(k, v)
    if "db" not in cfg:
        raise ValueError(f"{path}: 'db' is required")
    base = Path(path).resolve().parent
    at = lambda p: str((base / Path(p).expanduser()).resolve())  # noqa: E731 (relative to the config file; ~ allowed)
    cfg["db"] = at(cfg["db"])
    cfg["workdir"] = at(cfg.get("workdir", Path(cfg["db"]).parent / "work"))
    for key in ("users", "gold"):
        if cfg["server"].get(key):
            cfg["server"][key] = at(cfg["server"][key])
    names = set()
    for r in cfg["repos"]:
        if not r.get("name") or not (r.get("url") or r.get("path") or (r.get("remote") and r.get("github"))):
            raise ValueError(f"{path}: each [[repos]] needs a name and a url, a path, or remote = true with github")
        if r["name"] in names:
            raise ValueError(f"{path}: repo {r['name']!r} listed twice")
        names.add(r["name"])
        r.setdefault("branch", "main")
        if r.get("path"):
            r["path"] = at(r["path"])
    if "confluence" in cfg and "jira" in cfg:
        cfg["confluence"].setdefault("url", cfg["jira"].get("url", ""))
    for section, key in (("jenkins", "jobs"), ("gerrit", "projects"), ("databricks", "endpoints")):
        for target in (cfg.get(section) or {}).get(key, {}).values():
            if target not in names:
                raise ValueError(f"{path}: [{section}] maps to unknown repo {target!r}")
    return cfg


def repo_dir(cfg: dict, repo: dict) -> Path:
    return Path(repo["path"]) if repo.get("path") else Path(cfg["workdir"]) / "repos" / repo["name"]


def repo_by(cfg: dict, **match) -> dict | None:
    """Find a configured repo by name, GitHub full name or clone URL."""
    for r in cfg["repos"]:
        if any(r.get(k) and str(r[k]).lower().removesuffix(".git") == str(v).lower().removesuffix(".git")
               for k, v in match.items()):
            return r
    return None
