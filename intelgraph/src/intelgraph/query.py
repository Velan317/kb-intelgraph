"""Graph queries, all under a token budget: footprint, path, impact, source, neighbours.

Access control: if INTELGRAPH_ALLOW is set (comma list of acl prefixes, e.g.
"code:,jira:PAY,confluence:ENG"), nodes outside it are invisible to every query.
"""
import os
from collections import deque
from contextvars import ContextVar
from pathlib import Path, PurePosixPath

from .store import Store

CODE_RELS = {"calls", "indirect_call", "imports", "imports_from", "inherits", "uses", "method", "references"}
IMPACT_RELS = CODE_RELS | {"contains", "defined_in"}  # symbol -> its file -> its module -> importers


# Per-request access list (central server: set from the caller's token). None = use INTELGRAPH_ALLOW.
ALLOW: ContextVar[tuple[str, ...] | None] = ContextVar("intelgraph_allow", default=None)


def _allow() -> list[str]:
    allow = ALLOW.get()
    if allow is None:
        allow = [a.strip() for a in os.environ.get("INTELGRAPH_ALLOW", "").split(",") if a.strip()]
    return list(allow)


def restricted() -> bool:
    """True when the current caller has an access list (stored, unfiltered text must not be served)."""
    return bool(_allow())


def allowed(node: dict | None) -> bool:
    if node is None:
        return False
    allow = _allow()
    # An entry matches an acl exactly, or as a ":"-bounded prefix: "jira:PAY" must not admit "jira:PAYX".
    return not allow or not node["acl"] or any(node["acl"] == a or node["acl"].startswith(a if a.endswith(":") else a + ":")
                                               for a in allow)


def visible(store: Store, ids) -> list[dict]:
    return [n for n in (store.node(i) for i in ids) if allowed(n)]


def footprint(store: Store, feature_id: str) -> set[str]:
    """Every code node a feature reaches: directly, via files, or via communities."""
    out = set()
    for e in store.edges(src=feature_id, rel="implemented_by"):
        dst = e["dst"]
        if dst.startswith("code:"):
            out.add(dst)
        elif dst.startswith("file:"):
            out |= {c["dst"] for c in store.edges(src=dst, rel="contains")}
        elif dst.startswith("community:"):
            out |= {m["src"] for m in store.edges(dst=dst, rel="member_of")}
    return out


def path(store: Store, a: str, b: str, max_hops: int = 6) -> list[dict]:
    """Shortest path ignoring direction; returns the edges along it (empty if none)."""
    prev: dict[str, dict | None] = {a: None}
    q = deque([(a, 0)])
    while q:
        cur, d = q.popleft()
        if cur == b:
            break
        if d >= max_hops:
            continue
        for e in store.edges(src=cur) + store.edges(dst=cur):
            nxt = e["dst"] if e["src"] == cur else e["src"]
            if nxt not in prev and allowed(store.node(nxt)):
                prev[nxt] = e
                q.append((nxt, d + 1))
    if b not in prev:
        return []
    hops, cur = [], b
    while prev[cur] is not None:
        e = prev[cur]
        hops.append(e)
        cur = e["src"] if e["dst"] == cur else e["dst"]
    return hops[::-1]


def impact(store: Store, node_ids: str | list[str], depth: int = 8) -> dict:
    """What breaks if these change: code that depends on them, its files, repos and features.

    Walks dependency edges backwards (callers, importers, subclasses), plus symbol -> file -> module
    so imports from other repos are followed. No truncation: every reachable node is counted.
    """
    starts = [node_ids] if isinstance(node_ids, str) else list(node_ids)
    seen, frontier = set(starts), list(starts)
    for _ in range(depth):
        nxt = []
        for cur in frontier:
            for e in store.edges(dst=cur):
                if e["rel"] in IMPACT_RELS and e["src"] not in seen:
                    seen.add(e["src"])
                    nxt.append(e["src"])
        frontier = nxt
    code = [n for n in visible(store, seen - set(starts)) if n["id"].startswith("code:")]
    repos = sorted({n["attrs"]["repo"] for n in code})
    file_ids = sorted({f"file:{n['attrs']['repo']}:{n['attrs']['source_file']}"
                       for n in code if n["attrs"].get("source_file")})
    files = sorted({f.split(":", 2)[2] for f in file_ids})
    features = sorted(row["id"] for row in store.db.execute("SELECT id FROM nodes WHERE kind='feature'")
                      if footprint(store, row["id"]) & seen and allowed(store.node(row["id"])))
    return {"dependents": len(code), "repos": repos, "files": files, "file_ids": file_ids, "features": features}


def source(store: Store, node_id: str, context: int = 30) -> str:
    """The source lines for one code node, fetched on demand instead of shipped in every answer."""
    n = store.node(node_id)
    if not allowed(n) or not n["id"].startswith(("code:", "file:")):
        return ""
    repo = store.node(f"repo:{n['attrs'].get('repo')}")
    if not repo or not n["attrs"].get("source_file"):
        return ""
    if repo["attrs"].get("remote"):  # mapped through the API: fetch the lines from GitHub at the mapped commit
        from .remote import source as remote_source
        path = n["attrs"]["source_file"]
        if ".." in PurePosixPath(path).parts:
            return ""
        return remote_source(repo, path, max(0, n["attrs"].get("line", 1) - 1), context)
    root = Path(repo["attrs"]["path"]).resolve()
    f = (root / n["attrs"]["source_file"]).resolve()
    if not f.is_relative_to(root) or not f.is_file():
        return ""
    lines = f.read_text(errors="replace").splitlines()
    start = max(0, n["attrs"].get("line", 1) - 1)
    body = lines[start:start + context]
    return "\n".join(f"{start + i + 1:>5} {line}" for i, line in enumerate(body))


def neighbours(store: Store, node_id: str, limit: int = 40) -> list[str]:
    out = []
    for e in (store.edges(src=node_id) + store.edges(dst=node_id))[: limit * 2]:
        other = e["dst"] if e["src"] == node_id else e["src"]
        n = store.node(other)
        if allowed(n):
            arrow = "->" if e["src"] == node_id else "<-"
            out.append(f"{arrow} {e['rel']} {other} ({n['label'][:60]}) [{e['prov']}]")
    return out[:limit]


def clip(text: str, max_tokens: int) -> str:
    """Hard response budget. ~4 characters per token is close enough for English and code."""
    cap = max_tokens * 4
    return text if len(text) <= cap else text[: cap - 40] + f"\n… [clipped to ~{max_tokens} tokens]"
