"""Graph queries, all under a token budget: footprint, path, impact, source, neighbours.

Access control: if INTELGRAPH_ALLOW is set (comma list of acl prefixes, e.g.
"code:,jira:PAY,confluence:ENG"), nodes outside it are invisible to every query.
"""
import math
import os
import subprocess
from collections import Counter, deque
from contextvars import ContextVar
from pathlib import Path, PurePosixPath

from .store import Store

CODE_RELS = {"calls", "indirect_call", "imports", "imports_from", "inherits", "uses", "method", "references"}
IMPACT_RELS = CODE_RELS | {"contains", "defined_in"}  # symbol -> its file -> its module -> importers


# Per-request access list (central server: set from the caller's token). None = use INTELGRAPH_ALLOW.
ALLOW: ContextVar[tuple[str, ...] | None] = ContextVar("intelgraph_allow", default=None)
# Per-request item list (kb-service map, per person): None = off. A set = a Confluence page or Jira issue node is visible
# only when its id is in it (confirmed live under the caller's own token), on top of ALLOW.
ITEMS: ContextVar[frozenset | None] = ContextVar("intelgraph_items", default=None)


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
    items = ITEMS.get()
    if items is not None and str(node["id"]).startswith(("conf:", "jira:")) and node["id"] not in items:
        return False
    allow = _allow()
    if not allow:
        return True
    if not node["acl"]:  # a placeholder no source vouches for: never under a per-request list (one person's)
        return ALLOW.get() is None
    # An entry matches an acl exactly, or as a ":"-bounded prefix: "jira:PAY" must not admit "jira:PAYX".
    return any(node["acl"] == a or node["acl"].startswith(a if a.endswith(":") else a + ":") for a in allow)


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


SEEDS = 20  # live hits handed to locate per search


def weigh(hits: dict[str, set[str]], label: str, cap: int = SEEDS) -> dict:
    """locate seeds from one live search: {node id: words it matched} -> {node id: [score, reason, words]}. An item scores the
    rarity (idf over the items found) of the words it matched, normalised to the best item, as locate normalises text matches."""
    df = Counter(w for ws in hits.values() for w in ws)
    raw = {i: sum(math.log(1 + len(hits) / df[w]) for w in ws) for i, ws in hits.items()}
    top = max(raw.values(), default=0.0) or 1.0
    return {i: [round(raw[i] / top, 3), f"text match {raw[i] / top:.2f} ({label})", sorted(hits[i])]
            for i in sorted(raw, key=lambda i: (-raw[i], i))[:cap]}


def _enclosing(store: Store, repo: str, path: str, line: int, memo: dict) -> str | None:
    """The map node a matching line falls in: the nearest function, class or module symbol above it in that file, else the file."""
    fid = f"file:{repo}:{path}"
    if fid not in memo:
        kids = [store.node(e["dst"]) for e in store.edges(src=fid, rel="contains")] if store.node(fid) else None
        memo[fid] = kids and sorted(((k["attrs"].get("line", 1), k["id"]) for k in kids if k and k["kind"] != "rationale"), reverse=True)
    if memo[fid] is None:
        return None  # a file the map does not hold (docs, config): nothing to point at
    return next((i for n, i in memo[fid] if n <= line), fid)


def grep(store: Store, words: list[str]) -> tuple[dict, str | None]:
    """Live code search: each local checkout the map points at is grepped for the words at question time (git grep: no index,
    nothing written). The matching lines are not kept, only the map nodes they fall in, as locate seeds. -> (seeds, note).
    A repository mapped through the API is not searched (its code host's search is not built yet), nor a checkout that is not
    on this machine; the note says so."""
    words = [w for w in dict.fromkeys(w.lower() for w in words) if len(w) > 2][:24]
    hits: dict[str, set[str]] = {}
    memo: dict = {}
    skipped = []
    for repo in store.nodes(kind="repo"):
        a, name = repo["attrs"], repo["label"]
        if not allowed(repo) or not words:
            continue
        if a.get("remote") or not a.get("path") or not Path(a["path"]).is_dir():
            skipped.append(name)
            continue
        cmd = ["git", "-C", a["path"], "grep", "-n", "-o", "-i", "-I", "-F", *[x for w in words for x in ("-e", w)]]
        try:
            done = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
            if done.returncode > 1:  # not a git repository: the same search over the folder's files
                done = subprocess.run(cmd[:4] + ["--no-index"] + cmd[4:], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            skipped.append(name)
            continue
        for row in done.stdout.splitlines():
            path, n, match = row.rsplit(":", 2)  # the words carry no ":"; a path may
            node = _enclosing(store, name, path, int(n), memo) if n.isdigit() else None
            if node and allowed(store.node(node)):
                hits.setdefault(node, set()).add(match.lower())
    # a count, never names: the note reaches answers about other subjects
    note = f"code of {len(skipped)} repositories not searched live: no local checkout here (code host search not built yet)" if skipped else None
    return weigh(hits, "live code search"), note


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
