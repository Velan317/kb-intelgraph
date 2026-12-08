"""Jira module: issues (epics, stories, tasks, bugs, sub-tasks), their hierarchy and links.

Live: Jira Cloud REST v3 enhanced search (/rest/api/3/search/jql, nextPageToken paging).
Offline: a JSON file of issues in the same REST shape, for air-gapped or export-only setups.
"""
import json
from pathlib import Path

from .atlassian import adf_text, get_json
from .store import Store

FIELDS = "summary,description,issuetype,status,parent,issuelinks,labels,project,components,assignee,reporter,creator,created,updated"


def since_jql(jql: str, since: str | None) -> str:
    """Narrow a query to issues updated since an ISO time. Jira reads the time in the API user's own
    timezone, so callers pass a time that already includes a safety overlap."""
    if not since:
        return jql
    stamp = since[:16].replace("-", "/").replace("T", " ")
    return f'({jql}) AND updated >= "{stamp}"'


def fetch(base_url: str, jql: str, limit: int = 2000, since: str | None = None) -> list[dict]:
    jql = since_jql(jql, since)
    issues, token = [], None
    while len(issues) < limit:
        params = {"jql": jql, "fields": FIELDS, "maxResults": 100}
        if token:
            params["nextPageToken"] = token
        page = get_json(base_url.rstrip("/") + "/rest/api/3/search/jql", params)
        issues += page.get("issues", [])
        token = page.get("nextPageToken")
        if not token:
            break
    return issues[:limit]


def live_keys(base_url: str, jql: str) -> set[str]:
    """Keys of every issue the query matches right now (keys only), to find issues gone from the source."""
    keys, token = set(), None
    while True:
        params = {"jql": jql, "fields": "key", "maxResults": 1000}
        if token:
            params["nextPageToken"] = token
        page = get_json(base_url.rstrip("/") + "/rest/api/3/search/jql", params)
        keys |= {i["key"] for i in page.get("issues", [])}
        token = page.get("nextPageToken")
        if not token:
            return keys


def fetch_issue(base_url: str, key: str) -> dict | None:
    """One issue (webhook updates). None if it was deleted or is not visible to the service account."""
    try:
        return get_json(f"{base_url.rstrip('/')}/rest/api/3/issue/{key}", {"fields": FIELDS})
    except RuntimeError as e:
        if "HTTP 404" in str(e):
            return None
        raise


def dev_panel(base_url: str, issue_id: str, apps: tuple[str, ...] = ("GitHub",)) -> dict:
    """Commits and pull requests Jira's development panel shows for one issue (needs the Jira app
    for your code host connected). Undocumented-but-stable endpoint; read-only."""
    out = {"commits": [], "prs": []}
    for app in apps:
        for data_type, field in (("repository", "repositories"), ("pullrequest", "pullRequests")):
            d = get_json(f"{base_url.rstrip('/')}/rest/dev-status/latest/issue/detail",
                         {"issueId": issue_id, "applicationType": app, "dataType": data_type})
            for detail in d.get("detail", []):
                for item in detail.get(field, []):
                    if field == "repositories":
                        out["commits"] += [{"repo": item.get("name", ""), "url": item.get("url", ""), "sha": c.get("id", "")}
                                           for c in item.get("commits", [])]
                    else:
                        out["prs"].append({"repo": item.get("repositoryName", ""), "url": item.get("url", ""),
                                           "status": item.get("status", "")})
    return out


def load_dev(store: Store, key: str, panel: dict, repos: set[str]) -> int:
    """jira:KEY -implemented_in-> the commits and PRs the dev panel lists, when they are in the graph."""
    def repo_of(name: str, url: str) -> str:
        for r in repos:
            if name.split("/")[-1] == r or url.rstrip("/").split("/")[-1] == r or f"/{r}/" in url + "/":
                return r
        return ""
    made = 0
    for c in panel.get("commits", []):
        r = repo_of(c["repo"], c["url"])
        if r and c["sha"] and store.node(f"git:{r}:{c['sha'][:12]}"):
            store.add_edge(f"jira:{key}", f"git:{r}:{c['sha'][:12]}", "implemented_in", evidence="Jira development panel")
            made += 1
    for p in panel.get("prs", []):
        r = repo_of(p["repo"], p["url"])
        num = p["url"].rstrip("/").split("/")[-1]
        if r and num.isdigit() and store.node(f"pr:{r}:{num}"):
            store.add_edge(f"jira:{key}", f"pr:{r}:{num}", "implemented_in", evidence="Jira development panel")
            made += 1
    return made


def read_json(path: Path) -> list[dict]:
    data = json.loads(path.read_text())
    return data["issues"] if isinstance(data, dict) else data


def load(store: Store, issues: list[dict], base_url: str = "", index_body: bool = True) -> set[str]:
    """Load issues; returns the set of project keys seen (used to filter key mentions elsewhere).
    index_body=False keeps only the summary (data-residency sites)."""
    projects = set()
    for issue in issues:
        key, f = issue["key"], issue.get("fields", {})
        project = key.split("-")[0]
        projects.add(project)
        kind = (f.get("issuetype") or {}).get("name", "issue").lower().replace("-", "").replace(" ", "")
        desc = adf_text(f.get("description")) if f.get("description") else ""
        store.add_node(
            f"jira:{key}", kind, f.get("summary", key), text=f"{f.get('summary', '')}\n{desc}" if index_body else f.get('summary', ''),
            acl=f"jira:{project}", key=key, issue_id=str(issue.get("id", "")), status=(f.get("status") or {}).get("name", ""),
            labels=f.get("labels", []), assignee=(f.get("assignee") or {}).get("displayName", ""),
            created_by=(f.get("reporter") or f.get("creator") or {}).get("displayName", ""),
            created_at=f.get("created", ""), last_changed_at=f.get("updated", ""),
            url=f"{base_url.rstrip('/')}/browse/{key}" if base_url else "",
        )
        store.db.execute("DELETE FROM edges WHERE src=? AND rel='child_of'", (f"jira:{key}",))  # moved or un-parented
        parent = (f.get("parent") or {}).get("key")
        if parent:
            store.add_node(f"jira:{parent}", "issue", parent, stub=True)
            store.add_edge(f"jira:{key}", f"jira:{parent}", "child_of")
        for link in f.get("issuelinks", []):
            other = link.get("outwardIssue") or {}
            if other.get("key"):  # inward links arrive as the other issue's outward link
                rel = (link.get("type") or {}).get("outward", "relates to").replace(" ", "_")
                store.add_node(f"jira:{other['key']}", "issue", other["key"], stub=True)
                store.add_edge(f"jira:{key}", f"jira:{other['key']}", rel)
    store.commit()
    return projects
