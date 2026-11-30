"""The extra sources of the central config, synced in bulk (polls, nightly) or one item at a time
(webhooks): GitHub pull requests, Jenkins builds, Gerrit changes, Slack/Teams messages, Jira's
development panel, and single Jira issues / Confluence pages.

Every sync records its time in meta (`<source>_synced_at`) so the next one only fetches what changed.
A source that fails is reported and skipped; the rest of the sync still runs.
"""
import json
from datetime import datetime, timedelta, timezone

from . import chat, cisources, confluence, databricks, github, jira
from .store import Store

OVERLAP = timedelta(hours=1)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _since(store: Store, key: str, incremental: bool) -> str | None:
    last = store.get_meta(key) if incremental else ""
    return (datetime.fromisoformat(last) - OVERLAP).isoformat(timespec="seconds") if last else None


def sync_all(store: Store, cfg: dict, projects: set[str], incremental: bool = True, issues: list | None = None) -> dict:
    report, started = {}, _now()

    def guard(name: str, fn):
        try:
            report[name] = fn()
        except (RuntimeError, KeyError, ValueError, OSError) as e:  # one broken source must not stop the rest
            report[name] = {"error": str(e)[:300]}

    for r in cfg["repos"]:
        if r.get("github"):
            since = _since(store, f"github_synced_at:{r['name']}", incremental)

            def gh(r=r, since=since):
                n = github.load(store, github.fetch(r["github"], since, limit=r.get("pr_limit", 50)), r["name"], projects)
                store.set_meta(f"github_synced_at:{r['name']}", started)
                return n
            guard(f"github:{r['name']}", gh)
    if cfg.get("databricks"):  # deployments: Git folders, jobs, serving endpoints, apps -> repos
        guard("databricks", lambda: databricks.sync(store, cfg))
    jk = cfg.get("jenkins") or {}
    for job, repo in (jk.get("jobs") or {}).items():
        guard(f"jenkins:{job}", lambda job=job, repo=repo: cisources.jenkins_load(
            store, cisources.jenkins_fetch(jk["url"], job, jk.get("limit", 20)), job, repo, projects))
    gc = cfg.get("gerrit") or {}
    for project, repo in (gc.get("projects") or {}).items():
        since = _since(store, f"gerrit_synced_at:{project}", incremental)

        def gr(project=project, repo=repo, since=since):
            n = cisources.gerrit_load(store, cisources.gerrit_fetch(gc["url"], project, since), repo, projects, gc["url"])
            store.set_meta(f"gerrit_synced_at:{project}", started)
            return n
        guard(f"gerrit:{project}", gr)
    for ch in (cfg.get("slack") or {}).get("channels", []):
        since = _since(store, f"slack_synced_at:{ch}", incremental)

        def sl(ch=ch, since=since):
            n = chat.load(store, chat.slack_fetch(ch, since), projects)
            store.set_meta(f"slack_synced_at:{ch}", started)
            return n
        guard(f"slack:{ch}", sl)
    for ch in (cfg.get("teams") or {}).get("channels", []):
        key = f"teams_synced_at:{ch['channel']}"
        since = _since(store, key, incremental)

        def tm(ch=ch, since=since, key=key):
            n = chat.load(store, chat.teams_fetch(ch["team"], ch["channel"], since), projects)
            store.set_meta(key, started)
            return n
        guard(f"teams:{ch['channel']}", tm)
    jc = cfg.get("jira") or {}
    if jc.get("dev_panel") and issues:
        guard("jira_dev_panel", lambda: dev_panel(store, cfg, [i for i in issues if i.get("id")]))
    store.commit()
    return report


def dev_panel(store: Store, cfg: dict, issues: list[dict], cap: int = 500) -> int:
    jc = cfg["jira"]
    repos = {r["name"] for r in cfg["repos"]}
    apps = tuple(jc["dev_panel"]) if isinstance(jc["dev_panel"], list) else ("GitHub",)
    made = 0
    for issue in issues[:cap]:  # ponytail: one call pair per issue; cap bounds a full sync's API use
        made += jira.load_dev(store, issue["key"], jira.dev_panel(jc["url"], str(issue["id"]), apps), repos)
    return made


# ------------------------------------------------------------------ single items (webhooks)
def jira_issue(store: Store, cfg: dict, key: str, deleted: bool = False) -> str:
    if deleted:
        store.delete_node(f"jira:{key}")
        store.commit()
        return f"deleted {key}"
    issue = jira.fetch_issue(cfg["jira"]["url"], key)
    if issue is None:
        store.delete_node(f"jira:{key}")
        store.commit()
        return f"{key} is gone or not visible: removed"
    jira.load(store, [issue], cfg["jira"]["url"])
    if cfg["jira"].get("dev_panel"):
        dev_panel(store, cfg, [issue])
    return f"updated {key}"


def confluence_page(store: Store, cfg: dict, page_id: str, deleted: bool = False) -> str:
    from .build import known_projects
    if deleted:
        store.delete_node(f"conf:{page_id}")
        store.commit()
        return f"deleted page {page_id}"
    url = (cfg.get("confluence") or {}).get("url") or cfg["jira"]["url"]
    page = confluence.fetch_page(url, page_id)
    if page is None:
        store.delete_node(f"conf:{page_id}")
        store.commit()
        return f"page {page_id} is gone or not visible: removed"
    spaces = (cfg.get("confluence") or {}).get("spaces")
    if spaces and page.get("spaceKey") not in spaces:
        return f"page {page_id} is in space {page.get('spaceKey')}, not a configured space: ignored"
    confluence.load(store, [page], url, known_projects(store, ",".join(cfg.get("project_keys", []))))
    return f"updated page {page_id}"


def github_pr(store: Store, cfg: dict, full_name: str, number: int, projects: set[str]) -> str:
    from .config import repo_by
    r = repo_by(cfg, github=full_name)
    if not r:
        return f"{full_name} is not a configured repo: ignored"
    github.load(store, [github.fetch_one(full_name, number)], r["name"], projects)
    return f"updated PR {full_name}#{number}"


def jenkins_build(store: Store, cfg: dict, job: str, number: int, projects: set[str]) -> str:
    jk = cfg.get("jenkins") or {}
    repo = (jk.get("jobs") or {}).get(job)
    if not repo:
        return f"Jenkins job {job!r} is not configured: ignored"
    cisources.jenkins_load(store, [cisources.jenkins_fetch_build(jk["url"], job, number)], job, repo, projects)
    return f"updated build {job}#{number}"


def gerrit_change(store: Store, cfg: dict, project: str, number: int, projects: set[str]) -> str:
    gc = cfg.get("gerrit") or {}
    repo = (gc.get("projects") or {}).get(project)
    if not repo:
        return f"Gerrit project {project!r} is not configured: ignored"
    cisources.gerrit_load(store, [cisources.gerrit_fetch_change(gc["url"], number)], repo, projects, gc["url"])
    return f"updated change {number}"


def chat_message(store: Store, msg: dict, projects: set[str]) -> str:
    return f"kept {chat.load(store, [msg], projects)} message(s)"


def dumps(x) -> str:
    return json.dumps(x, default=str)
