"""GitHub pull requests: what changed, which tickets they name, and the review discussion (why).

Live: REST v3 with GITHUB_TOKEN (read access to pull requests is enough). GITHUB_API_URL for GHES.
Nodes: pr:<repo>:<n> (touches files, includes commits, mentions Jira keys) and
review:<repo>:<n>:<id> (a review comment, comments_on the file it was left on, part_of the PR).
"""
import os

from .gitlog import keys_in
from .net import get_json
from .store import Store


def _api() -> str:
    return os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")


def _headers() -> dict:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        raise RuntimeError("set GITHUB_TOKEN (read access to pull requests) to sync PRs")
    return {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}


def _pages(url: str, params: dict | None = None, cap: int = 300) -> list:
    out, page = [], 1
    while len(out) < cap:
        batch = get_json(url, {**(params or {}), "per_page": 100, "page": page}, _headers())
        out += batch
        if len(batch) < 100:
            break
        page += 1
    return out[:cap]


def fetch_one(full_name: str, number: int) -> dict:
    base = f"{_api()}/repos/{full_name}/pulls/{number}"
    pr = get_json(base, None, _headers())
    pr["files"] = [f["filename"] for f in _pages(base + "/files")]
    pr["review_comments"] = _pages(base + "/comments")
    pr["reviews"] = [r for r in _pages(base + "/reviews") if (r.get("body") or "").strip()]
    pr["commit_shas"] = [c["sha"] for c in _pages(base + "/commits", cap=250)]
    return pr


def fetch(full_name: str, since: str | None = None, limit: int = 50) -> list[dict]:
    """PRs updated since `since` (ISO), newest first, each with files, review comments and commits."""
    numbers, page = [], 1
    while len(numbers) < limit:
        batch = get_json(f"{_api()}/repos/{full_name}/pulls", {"state": "all", "sort": "updated", "direction": "desc",
                                                               "per_page": 50, "page": page}, _headers())
        fresh = [p for p in batch if not since or p["updated_at"] >= since]
        numbers += [p["number"] for p in fresh]
        if len(fresh) < len(batch) or len(batch) < 50:
            break
        page += 1
    return [fetch_one(full_name, n) for n in numbers[:limit]]


def load(store: Store, prs: list[dict], name: str, projects: set[str]) -> int:
    acl = f"code:{name}"
    for pr in prs:
        n = pr["number"]
        pid = f"pr:{name}:{n}"
        store.delete_node(pid)
        store.clear(f"review:{name}:{n}:")
        head = (pr.get("head") or {}).get("ref", "")
        store.add_node(pid, "pr", f"#{n} {pr.get('title', '')}", text=f"{pr.get('title', '')}\n{pr.get('body') or ''}",
                       acl=acl, repo=name, number=n, state="merged" if pr.get("merged_at") else pr.get("state", ""),
                       author=(pr.get("user") or {}).get("login", ""), branch=head, url=pr.get("html_url", ""),
                       updated=pr.get("updated_at", ""))
        for f in pr.get("files", []):
            if store.node(f"file:{name}:{f}"):
                store.add_edge(pid, f"file:{name}:{f}", "touches")
        for sha in pr.get("commit_shas", []):
            if store.node(f"git:{name}:{sha[:12]}"):
                store.add_edge(pid, f"git:{name}:{sha[:12]}", "includes")
        for key in keys_in(f"{pr.get('title', '')} {head.upper()} {pr.get('body') or ''}", projects):
            store.add_node(f"jira:{key}", "issue", key, stub=True)
            store.add_edge(pid, f"jira:{key}", "mentions", evidence=pr.get("title", ""))
        for c in pr.get("review_comments", []) + pr.get("reviews", []):
            body = (c.get("body") or "").strip()
            if not body:
                continue
            rid = f"review:{name}:{n}:{c['id']}"
            path = c.get("path", "")
            store.add_node(rid, "review", body[:90], text=body[:4000], acl=acl, repo=name, pr=n,
                           author=(c.get("user") or {}).get("login", ""), path=path, line=c.get("line") or 0,
                           url=c.get("html_url", ""), at=c.get("created_at") or c.get("submitted_at") or "")
            store.add_edge(rid, pid, "part_of")
            if path and store.node(f"file:{name}:{path}"):
                store.add_edge(rid, f"file:{name}:{path}", "comments_on", evidence="review comment")  # never the body
    store.commit()
    return len(prs)
