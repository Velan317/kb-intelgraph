"""Stale specs: a Confluence page whose code kept changing after the page was last edited.

The page's code is what it names in code blocks plus the footprint of every feature it specifies.
Flagged when, since the page's last edit, at least STALE_COMMITS commits touched that code or at
least STALE_SHARE of its files changed. The flag and the numbers sit on the page node.
"""
from datetime import datetime, timezone

from .query import footprint
from .store import Store

STALE_COMMITS = 5
STALE_SHARE = 0.3


def page_files(store: Store, page_id: str) -> set[str]:
    files = set()
    for e in store.edges(src=page_id, rel="names_code"):
        if e["dst"].startswith("file:"):
            files.add(e["dst"])
        else:
            n = store.node(e["dst"])
            if n and n["attrs"].get("source_file"):
                files.add(f"file:{n['attrs']['repo']}:{n['attrs']['source_file']}")
    for e in store.edges(dst=page_id, rel="specified_by"):
        for cid in footprint(store, e["src"]):
            n = store.node(cid)
            if n and n["attrs"].get("source_file"):
                files.add(f"file:{n['attrs']['repo']}:{n['attrs']['source_file']}")
    return files


def utc(stamp: str) -> datetime | None:
    """Git (+05:30) and Confluence (Z) times on one clock, so they compare correctly."""
    try:
        d = datetime.fromisoformat(stamp)
    except (ValueError, TypeError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def run(store: Store) -> dict:
    flagged = []
    for p in store.nodes(kind="page"):
        modified = p["attrs"].get("modified", "")
        edited = utc(modified)
        files = page_files(store, p["id"]) if edited else set()
        stale = None
        if files:
            commits, changed = set(), set()
            for f in files:
                for t in store.edges(dst=f, rel="touches"):
                    c = store.node(t["src"])
                    when = utc(c["attrs"].get("date", "")) if c else None
                    if when and when > edited:
                        commits.add(t["src"])
                        changed.add(f)
            share = len(changed) / len(files)
            if len(commits) >= STALE_COMMITS or (share >= STALE_SHARE and len(changed) >= 2):
                stale = {"commits_since_edit": len(commits), "files_changed": len(changed), "files": len(files),
                         "edited": modified[:10]}
                flagged.append(p["id"])
        if stale or p["attrs"].get("stale"):
            store.set_attrs(p["id"], stale=stale)
    store.commit()
    return {"pages_checked": len(store.nodes(kind="page")), "stale": flagged}


def list_stale(store: Store) -> list[dict]:
    from .query import allowed
    return [{"id": p["id"], "title": p["label"], "url": p["attrs"].get("url", ""), **p["attrs"]["stale"]}
            for p in store.nodes(kind="page") if p["attrs"].get("stale") and allowed(p)]
