"""Databricks: what is deployed where, and which code it runs. Read-only REST, GET only.

Auth: DATABRICKS_HOST + DATABRICKS_TOKEN (a token that can list repos, jobs, serving endpoints and
apps; no write permission needed). Nodes, each with created_by and last_changed_at:
  dbx:gitfolder:<path>   a Git folder: checks_out the configured repo, at_commit its HEAD commit
  dbx:job:<id>           a job: runs a repo (git_source, or a notebook inside a Git folder) and files
  dbx:endpoint:<name>    a Model Serving endpoint: serves models; deploys a repo when mapped in config
  dbx:app:<name>         a Databricks App: runs code from a Git folder or workspace path
  dbx:model:<name>       a served model (Unity Catalog name and version)

Endpoint -> repo comes from `[databricks] endpoints = { "<endpoint>" = "<repo>" }` (exact), else a
name match (INFERRED, reviewable) when the endpoint's name contains the repo's name.
"""
import os
import re
from datetime import datetime, timezone

from .config import repo_by
from .net import get_json
from .store import Store

ACL = "databricks"


def _host() -> str:
    h = os.environ.get("DATABRICKS_HOST", "").rstrip("/")
    if not h or not os.environ.get("DATABRICKS_TOKEN"):
        raise RuntimeError("set DATABRICKS_HOST and DATABRICKS_TOKEN (read access) to sync Databricks")
    return h if h.startswith("https://") else "https://" + h


def _get(path: str, params: dict | None = None) -> dict:
    return get_json(_host() + path, params, {"Authorization": f"Bearer {os.environ['DATABRICKS_TOKEN']}"})


def _all(path: str, key: str, params: dict | None = None, cap: int = 2000) -> list:
    out, token = [], None
    while len(out) < cap:
        page = _get(path, {**(params or {}), **({"page_token": token} if token else {})})
        out += page.get(key, [])
        token = page.get("next_page_token")
        if not token:
            break
    return out


def fetch() -> dict:
    return {"repos": _all("/api/2.0/repos", "repos"),
            "jobs": _all("/api/2.1/jobs/list", "jobs", {"expand_tasks": "true", "limit": 100}),
            "endpoints": _get("/api/2.0/serving-endpoints").get("endpoints", []),
            "apps": _all("/api/2.0/apps", "apps")}


def _ms(ts) -> str:
    return datetime.fromtimestamp(int(ts) / 1000, timezone.utc).isoformat(timespec="seconds") if ts else ""


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def load(store: Store, data: dict, cfg: dict) -> dict:
    """Replace the Databricks part of the graph with this snapshot."""
    store.clear("dbx:")
    dcfg = cfg.get("databricks") or {}
    host = dcfg.get("host") or os.environ.get("DATABRICKS_HOST", "")
    n = {"git_folders": 0, "jobs": 0, "endpoints": 0, "apps": 0, "linked_to_repos": 0}
    folders = {}  # workspace path -> repo name

    def to_repo(src: str, repo: str | None, rel: str, evidence: str, conf: float = 1.0):
        if repo and store.node(f"repo:{repo}"):
            store.add_edge(src, f"repo:{repo}", rel, "EXTRACTED" if conf == 1.0 else "INFERRED", conf, evidence=evidence)
            n["linked_to_repos"] += 1

    for g in data.get("repos", []):
        gid = f"dbx:gitfolder:{g['path']}"
        r = repo_by(cfg, url=g.get("url", "")) or repo_by(cfg, github=_github_name(g.get("url", "")))
        store.add_node(gid, "deploy", g["path"].rsplit("/", 1)[-1], acl=ACL, dbx="git folder", path=g["path"],
                       git_url=g.get("url", ""), branch=g.get("branch", ""), head_commit=g.get("head_commit_id", ""),
                       created_by=g["path"].split("/")[2] if g["path"].startswith("/Repos/") else "",
                       repo=r["name"] if r else "")
        if r:
            folders[g["path"]] = r["name"]
            to_repo(gid, r["name"], "checks_out", g.get("url", ""))
            sha = (g.get("head_commit_id") or "")[:12]
            if sha and store.node(f"git:{r['name']}:{sha}"):
                store.add_edge(gid, f"git:{r['name']}:{sha}", "at_commit")
        n["git_folders"] += 1

    def folder_repo(path: str) -> str:
        return next((name for p, name in folders.items() if path == p or path.startswith(p + "/")), "")

    for j in data.get("jobs", []):
        s = j.get("settings", {})
        jid = f"dbx:job:{j['job_id']}"
        git = s.get("git_source") or {}
        r = repo_by(cfg, url=git.get("git_url", "")) or repo_by(cfg, github=_github_name(git.get("git_url", "")))
        store.add_node(jid, "deploy", s.get("name", str(j["job_id"])), acl=ACL, dbx="job", job_id=j["job_id"],
                       created_by=j.get("creator_user_name", ""), created_at=_ms(j.get("created_time")),
                       git_url=git.get("git_url", ""), branch=git.get("git_branch", ""), repo=r["name"] if r else "",
                       url=f"{host.rstrip('/')}/jobs/{j['job_id']}" if host else "")
        if r:
            to_repo(jid, r["name"], "runs", git.get("git_url", ""))
        for t in s.get("tasks", []):
            path = ((t.get("notebook_task") or {}).get("notebook_path") or (t.get("spark_python_task") or {}).get("python_file")
                    or "")
            if r and path and not path.startswith("/"):  # relative to the job's git source
                for cand in (path, path + ".py", path + ".ipynb"):
                    if store.node(f"file:{r['name']}:{cand}"):
                        store.add_edge(jid, f"file:{r['name']}:{cand}", "runs", evidence=t.get("task_key", ""))
                        break
            elif path and (fr := folder_repo(path)):
                to_repo(jid, fr, "runs", path)
            wheel = (t.get("python_wheel_task") or {}).get("package_name")
            if wheel:
                store.add_node(f"module:{wheel.replace('-', '_')}", "module", wheel.replace("-", "_"), stub=True)
                store.add_edge(jid, f"module:{wheel.replace('-', '_')}", "runs", evidence=t.get("task_key", ""))
        n["jobs"] += 1

    mapped = dcfg.get("endpoints") or {}
    repos = [r["name"] for r in cfg.get("repos", [])]
    for e in data.get("endpoints", []):
        eid = f"dbx:endpoint:{e['name']}"
        store.add_node(eid, "deploy", e["name"], acl=ACL, dbx="serving endpoint",
                       created_by=e.get("creator", ""), last_changed_at=_ms(e.get("last_updated_timestamp")),
                       state=(e.get("state") or {}).get("ready", ""),
                       url=f"{host.rstrip('/')}/ml/endpoints/{e['name']}" if host else "")
        for se in (e.get("config") or {}).get("served_entities") or (e.get("config") or {}).get("served_models") or []:
            model = se.get("entity_name") or se.get("model_name")
            if model:
                mid = f"dbx:model:{model}"
                store.add_node(mid, "deploy", model, acl=ACL, dbx="model", version=str(se.get("entity_version")
                                                                                          or se.get("model_version") or ""))
                store.add_edge(eid, mid, "serves", evidence=f"version {se.get('entity_version') or se.get('model_version')}")
        if e["name"] in mapped:
            to_repo(eid, mapped[e["name"]], "deploys", "config: [databricks] endpoints")
        else:
            guess = [r for r in repos if len(_norm(r)) >= 6 and _norm(r) in _norm(e["name"])]
            if len(guess) == 1:
                to_repo(eid, guess[0], "deploys", f"endpoint name contains '{guess[0]}'", 0.6)
        n["endpoints"] += 1

    for a in data.get("apps", []):
        aid = f"dbx:app:{a['name']}"
        src = (a.get("active_deployment") or {}).get("source_code_path") or a.get("default_source_code_path", "")
        store.add_node(aid, "deploy", a["name"], acl=ACL, dbx="app", created_by=a.get("creator", ""),
                       last_changed_by=a.get("updater", ""), last_changed_at=a.get("update_time", ""),
                       source_code_path=src, url=a.get("url", ""))
        if src and (fr := folder_repo(src)):
            to_repo(aid, fr, "runs", src)
        n["apps"] += 1
    store.commit()
    return n


def _github_name(url: str) -> str:
    m = re.search(r"github\.com[/:]([^/]+/[^/]+?)(?:\.git)?/?$", url or "")
    return m.group(1) if m else ""


def sync(store: Store, cfg: dict) -> dict:
    return load(store, fetch(), cfg)
