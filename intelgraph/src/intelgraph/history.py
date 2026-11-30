"""Change history: after every build, diff the graph against the previous build and log what changed.

Answers "what changed this week" and "when did repo X start depending on Y" without keeping full
copies of the graph: only the last snapshot (ids and edge keys) plus a log of adds and removes.
"""
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

from .store import Store

TRACKED_NODES = ("repo", "feature", "file", "epic", "story", "task", "bug", "issue", "page", "pr", "change",
                 "build", "function", "symbol", "module", "deploy")
STRUCTURE = {"contains", "member_of", "defined_in"}  # bookkeeping, not news


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def repo_of(node_id: str) -> str:
    """code:R:x, file:R:x, git:R:x, module:R:x -> R (module:x with no repo -> '')."""
    parts = node_id.split(":")
    if parts[0] in ("code", "file", "git", "community", "pr") and len(parts) > 2:
        return parts[1]
    if parts[0] == "module" and len(parts) > 2:
        return parts[1]
    return ""


def record(store: Store, at: str | None = None, retain_days: int = 365) -> dict:
    """Diff the graph against the last snapshot, log the changes, and make this the new snapshot."""
    at = at or _now()
    db = store.db
    marks = ",".join("?" * len(TRACKED_NODES))
    first = db.execute("SELECT count(*) FROM st.snap_nodes").fetchone()[0] == 0
    db.execute("CREATE TEMP TABLE IF NOT EXISTS cur_nodes (id TEXT PRIMARY KEY, kind TEXT, label TEXT)")
    db.execute("CREATE TEMP TABLE IF NOT EXISTS cur_edges (src TEXT, dst TEXT, rel TEXT, PRIMARY KEY (src, dst, rel))")
    db.execute("DELETE FROM cur_nodes")
    db.execute("DELETE FROM cur_edges")
    db.execute(f"INSERT INTO cur_nodes SELECT id, kind, label FROM nodes WHERE kind IN ({marks})", TRACKED_NODES)
    db.execute("INSERT INTO cur_edges SELECT src, dst, rel FROM edges WHERE rel NOT IN ('contains','member_of','defined_in')")
    counts = {"nodes_added": 0, "nodes_removed": 0, "edges_added": 0, "edges_removed": 0}
    if not first:  # the first build is the baseline, not ten thousand "adds"
        for op, sql in (("add", "SELECT c.* FROM cur_nodes c LEFT JOIN st.snap_nodes s ON s.id=c.id WHERE s.id IS NULL"),
                        ("remove", "SELECT s.* FROM st.snap_nodes s LEFT JOIN cur_nodes c ON s.id=c.id WHERE c.id IS NULL")):
            rows = db.execute(sql).fetchall()
            db.executemany("INSERT INTO st.changes VALUES (?,?,?,?,?,?,?)",
                           [(at, op, "node", r["id"], "", r["kind"], r["label"][:200]) for r in rows])
            counts[f"nodes_{'added' if op == 'add' else 'removed'}"] = len(rows)
        for op, sql in (("add", "SELECT c.* FROM cur_edges c LEFT JOIN st.snap_edges s USING (src, dst, rel) WHERE s.src IS NULL"),
                        ("remove", "SELECT s.* FROM st.snap_edges s LEFT JOIN cur_edges c USING (src, dst, rel) WHERE c.src IS NULL")):
            rows = db.execute(sql).fetchall()
            db.executemany("INSERT INTO st.changes VALUES (?,?,?,?,?,?,?)",
                           [(at, op, "edge", r["src"], r["dst"], r["rel"], "") for r in rows])
            counts[f"edges_{'added' if op == 'add' else 'removed'}"] = len(rows)
    db.execute("DELETE FROM st.snap_nodes")
    db.execute("DELETE FROM st.snap_edges")
    db.execute("INSERT INTO st.snap_nodes SELECT * FROM cur_nodes")
    db.execute("INSERT INTO st.snap_edges SELECT * FROM cur_edges")
    cutoff = (datetime.fromisoformat(at) - timedelta(days=retain_days)).isoformat(timespec="seconds")
    db.execute("DELETE FROM st.changes WHERE at < ?", (cutoff,))
    store.commit()
    return {"at": at, "baseline": first, **counts}


def _module_repo(store: Store, node_id: str) -> str:
    """The repo a node lives in, following module:x -> defined_in -> file:R:... for shared module ids."""
    r = repo_of(node_id)
    if r or not node_id.startswith("module:"):
        return r
    d = store.edges(src=node_id, rel="defined_in")
    return repo_of(d[0]["dst"]) if d else ""


def changes(store: Store, since: str = "", until: str = "", repo: str = "", src_repo: str = "", dst_repo: str = "",
            limit: int = 200) -> dict:
    """What changed in a window: a summary per repo, new and removed cross-repo dependencies,
    feature and ticket changes, and (capped) the raw change rows."""
    since = since or (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")
    until = until or "9999"
    rows = [dict(r) for r in store.db.execute(
        "SELECT * FROM st.changes WHERE at >= ? AND at <= ? ORDER BY at", (since, until))]
    per_repo: Counter = Counter()
    cross, features, tickets, raw = [], [], [], []
    for r in rows:
        ra = _module_repo(store, r["a"])
        rb = _module_repo(store, r["b"]) if r["b"] else ""
        if repo and repo not in (ra, rb):
            continue
        if src_repo and ra != src_repo or dst_repo and rb != dst_repo:
            continue
        if ra:
            per_repo[f"{ra} {r['op']} {r['what']}"] += 1
        if r["what"] == "edge" and ra and rb and ra != rb and r["rel"] in CODE_LINKS:
            cross.append({"at": r["at"], "op": r["op"], "from": r["a"], "to": r["b"], "rel": r["rel"],
                          "from_repo": ra, "to_repo": rb})
        if r["what"] == "node" and r["rel"] == "feature":
            features.append({"at": r["at"], "op": r["op"], "id": r["a"], "label": r["label"]})
        if r["what"] == "node" and r["a"].startswith("jira:"):
            tickets.append({"at": r["at"], "op": r["op"], "id": r["a"], "label": r["label"]})
        raw.append(r)
    now = repo_links(store)
    pairs: dict[tuple, dict] = {}
    for c in cross:
        p = pairs.setdefault((c["from_repo"], c["to_repo"]), {"added": 0, "removed": 0, "first_at": c["at"]})
        p["added" if c["op"] == "add" else "removed"] += 1
        p["first_at"] = min(p["first_at"], c["at"])
    cross_out = []
    for (a, b), p in sorted(pairs.items(), key=lambda kv: -(kv[1]["added"] + kv[1]["removed"])):
        current = now.get((a, b), 0)
        before = current - p["added"] + p["removed"]
        op = "add" if before <= 0 < current else "remove" if current == 0 < before else "change"
        cross_out.append({"from_repo": a, "to_repo": b, "op": op, "links": current, "links_before": max(before, 0),
                          "added": p["added"], "removed": p["removed"], "first_at": p["first_at"]})
    return {
        "since": since, "until": until if until != "9999" else "",
        "summary": dict(per_repo.most_common()),
        "cross_repo": cross_out,
        "features": features[:limit], "tickets": tickets[:limit],
        "rows": raw[:limit], "total_rows": len(raw),
    }


# A repo depends on another when it imports it. Calls are not used here: a framework calling an
# agent's handler (seen in runtime traces) is a callback, not a dependency.
CODE_LINKS = ("imports", "imports_from")


def repo_links(store: Store) -> Counter:
    """Current code links between each pair of repos (shared module ids resolved to their repo)."""
    defined = {e["src"]: repo_of(e["dst"]) for e in store.edges(rel="defined_in")}
    out: Counter = Counter()
    marks = ",".join("?" * len(CODE_LINKS))
    for r in store.db.execute(f"SELECT src, dst FROM edges WHERE rel IN ({marks}) AND src LIKE 'code:%'", CODE_LINKS):
        a = repo_of(r["src"])
        b = repo_of(r["dst"]) or defined.get(r["dst"], "")
        if a and b and a != b:
            out[(a, b)] += 1
    return out


def first_dependency(store: Store, src_repo: str, dst_repo: str) -> str | None:
    """When src_repo first got a code link into dst_repo (within the retained history)."""
    c = changes(store, since="0000", src_repo=src_repo, dst_repo=dst_repo, limit=0)
    hits = [x["first_at"] for x in c["cross_repo"] if x["op"] == "add"]
    if hits:
        return min(hits)
    return "before the recorded history began" if repo_links(store).get((src_repo, dst_repo)) else None


def dumps(d: dict) -> str:
    return json.dumps(d, default=str)
