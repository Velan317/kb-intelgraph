"""Jenkins builds and Gerrit changes, linked to the commits, files and tickets they touch.

Jenkins: JSON API with JENKINS_USER + JENKINS_TOKEN. Each configured job maps to one repo.
  build:<job>#<n> (result, time) -built-> commit, -touches-> files, -mentions-> Jira keys.
Gerrit: REST with GERRIT_USER + GERRIT_HTTP_PASSWORD (authenticated /a/ endpoints). Each project
maps to one repo. change:<repo>:<n> -touches-> files, -includes-> commit, -mentions-> keys; inline
comments become review:<repo>:g<n>:<id> nodes, like GitHub review comments.
"""
import os
import urllib.parse
from datetime import datetime, timezone

from .gitlog import keys_in
from .net import basic, get_json
from .store import Store

KEEP_BUILDS = 50  # per job; older build nodes are dropped
TREE = ("builds[number,url,result,timestamp,duration,building,"
        "changeSets[items[commitId,msg,affectedPaths,author[fullName]]],"
        "changeSet[items[commitId,msg,affectedPaths,author[fullName]]],"
        "actions[lastBuiltRevision[SHA1]]]{0,%d}")


# ------------------------------------------------------------------ Jenkins
def _jenkins_headers() -> dict:
    user, token = os.environ.get("JENKINS_USER"), os.environ.get("JENKINS_TOKEN")
    return basic(user, token) if user and token else {}


def job_path(job: str) -> str:
    return "".join(f"/job/{urllib.parse.quote(p, safe='')}" for p in job.strip("/").split("/"))


def jenkins_fetch(base: str, job: str, limit: int = 20) -> list[dict]:
    data = get_json(base.rstrip("/") + job_path(job) + "/api/json", {"tree": TREE % limit}, _jenkins_headers())
    return [b for b in data.get("builds", []) if not b.get("building")]


def jenkins_fetch_build(base: str, job: str, number: int) -> dict:
    tree = TREE.split("[", 1)[1].rsplit("]", 1)[0]
    return get_json(f"{base.rstrip('/')}{job_path(job)}/{int(number)}/api/json", {"tree": tree}, _jenkins_headers())


def jenkins_load(store: Store, builds: list[dict], job: str, repo: str, projects: set[str]) -> int:
    acl = f"code:{repo}"
    for b in builds:
        bid = f"build:{job}#{b['number']}"
        store.delete_node(bid)
        at = datetime.fromtimestamp(b.get("timestamp", 0) / 1000, timezone.utc).isoformat(timespec="seconds")
        store.add_node(bid, "build", f"{job} #{b['number']} {b.get('result') or '?'}", acl=acl, repo=repo, job=job,
                       number=b["number"], result=b.get("result") or "", url=b.get("url", ""), at=at,
                       duration_s=round((b.get("duration") or 0) / 1000))
        items = [i for cs in (b.get("changeSets") or []) + ([b["changeSet"]] if b.get("changeSet") else [])
                 for i in cs.get("items", [])]
        shas = {i.get("commitId", "") for i in items}
        shas |= {(a.get("lastBuiltRevision") or {}).get("SHA1", "") for a in b.get("actions") or [] if a}
        for sha in filter(None, shas):
            if store.node(f"git:{repo}:{sha[:12]}"):
                store.add_edge(bid, f"git:{repo}:{sha[:12]}", "built")
        for i in items:
            for path in i.get("affectedPaths", []):
                if store.node(f"file:{repo}:{path}"):
                    store.add_edge(bid, f"file:{repo}:{path}", "touches")
            for key in keys_in(i.get("msg", ""), projects):
                store.add_node(f"jira:{key}", "issue", key, stub=True)
                store.add_edge(bid, f"jira:{key}", "mentions", evidence=i.get("msg", "")[:120])
    old = sorted(store.nodes(prefix=f"build:{job}#"), key=lambda n: -n["attrs"].get("number", 0))[KEEP_BUILDS:]
    for n in old:
        store.delete_node(n["id"])
    store.commit()
    return len(builds)


# ------------------------------------------------------------------ Gerrit
GERRIT_OPTS = ["CURRENT_REVISION", "CURRENT_FILES", "CURRENT_COMMIT", "DETAILED_ACCOUNTS"]


def _gerrit(base: str, path: str, params: dict | None = None):
    user, pw = os.environ.get("GERRIT_USER"), os.environ.get("GERRIT_HTTP_PASSWORD")
    prefix = "/a" if user and pw else ""
    return get_json(base.rstrip("/") + prefix + path, params, basic(user, pw) if user and pw else {}, strip_xssi=True)


def gerrit_fetch(base: str, project: str, since: str | None = None, limit: int = 100) -> list[dict]:
    q = f"project:{project}"
    if since:
        q += f' after:"{since[:19].replace("T", " ")}"'
    changes = _gerrit(base, "/changes/", {"q": q, "o": GERRIT_OPTS, "n": limit})
    for c in changes:
        c["inline_comments"] = _gerrit(base, f"/changes/{c['_number']}/comments")
    return changes


def gerrit_fetch_change(base: str, number: int) -> dict:
    c = _gerrit(base, f"/changes/{int(number)}", {"o": GERRIT_OPTS})
    c["inline_comments"] = _gerrit(base, f"/changes/{int(number)}/comments")
    return c


def gerrit_load(store: Store, changes: list[dict], repo: str, projects: set[str], base: str = "") -> int:
    acl = f"code:{repo}"
    for c in changes:
        n = c["_number"]
        cid = f"change:{repo}:{n}"
        store.delete_node(cid)
        store.clear(f"review:{repo}:g{n}:")
        rev = (c.get("revisions") or {}).get(c.get("current_revision", ""), {})
        msg = (rev.get("commit") or {}).get("message", "")
        store.add_node(cid, "change", f"{n} {c.get('subject', '')}", text=msg or c.get("subject", ""), acl=acl, repo=repo,
                       number=n, status=c.get("status", ""), branch=c.get("branch", ""),
                       owner=(c.get("owner") or {}).get("name", ""), created_by=(c.get("owner") or {}).get("name", ""), updated=c.get("updated", ""),
                       url=f"{base.rstrip('/')}/c/{c.get('project', '')}/+/{n}" if base else "")
        for path in rev.get("files", {}):
            if path != "/COMMIT_MSG" and store.node(f"file:{repo}:{path}"):
                store.add_edge(cid, f"file:{repo}:{path}", "touches")
        sha = c.get("current_revision", "")
        if sha and store.node(f"git:{repo}:{sha[:12]}"):
            store.add_edge(cid, f"git:{repo}:{sha[:12]}", "includes")
        for key in keys_in(f"{c.get('subject', '')} {msg} {c.get('topic', '')}", projects):
            store.add_node(f"jira:{key}", "issue", key, stub=True)
            store.add_edge(cid, f"jira:{key}", "mentions", evidence=c.get("subject", ""))
        for path, comments in (c.get("inline_comments") or {}).items():
            for cm in comments:
                rid = f"review:{repo}:g{n}:{cm['id']}"
                body = cm.get("message", "")
                store.add_node(rid, "review", body[:90], text=body[:4000], acl=acl, repo=repo, change=n, path=path,
                               line=cm.get("line", 0), author=(cm.get("author") or {}).get("name", ""), at=cm.get("updated", ""))
                store.add_edge(rid, cid, "part_of")
                if store.node(f"file:{repo}:{path}"):
                    store.add_edge(rid, f"file:{repo}:{path}", "comments_on", evidence="review comment")  # never the body
    store.commit()
    return len(changes)
