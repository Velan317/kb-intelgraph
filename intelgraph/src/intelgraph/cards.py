"""Feature cards: everything known about one feature, pre-computed, in ~500 tokens.

An agent reads one card instead of crawling Jira, Confluence and the code separately.
`facts()` is the structured form; `render()` is the compact text; drafting reuses `facts()`.
"""
from collections import Counter

from . import owners as owners_mod
from .code import is_test
from .link import issue_tree
from .query import CODE_RELS, allowed, clip, footprint
from .store import Store


def facts(store: Store, fid: str) -> dict:
    f = store.node(fid)
    if not allowed(f):
        raise KeyError(fid)
    anchor = store.node(f["attrs"].get("anchor", "")) or {}
    issues = []
    if anchor.get("kind") == "epic":
        issues = [n for n in (store.node(i) for i in issue_tree(store, anchor["id"])[1:]) if allowed(n)]
    pages = [store.node(e["dst"]) for e in store.edges(src=fid, rel="specified_by")]
    pages = [p for p in pages if allowed(p)]
    impl = store.edges(src=fid, rel="implemented_by")
    fp = footprint(store, fid)
    code = [n for n in (store.node(i) for i in fp) if allowed(n) and not is_test(n["attrs"].get("source_file", ""))]
    callers = Counter()
    deps = Counter()
    for n in code:
        for e in store.edges(dst=n["id"]):
            if e["rel"] in CODE_RELS and e["src"] not in fp:
                callers[n["id"]] += 1
        for e in store.edges(src=n["id"]):
            if e["rel"] in CODE_RELS and e["dst"] not in fp:
                d = store.node(e["dst"])
                if d and d["attrs"].get("community") is not None:
                    deps[f"community:{d['attrs']['repo']}:{d['attrs']['community']}"] += 1
    funcs = [n for n in code if n["kind"] == "function"]
    entry = sorted(funcs, key=lambda n: (-callers[n["id"]], n["label"]))[:8]
    commits = {e["src"] for i in ([anchor] if anchor else []) + issues
               for e in store.edges(dst=i["id"], rel="mentions") if e["src"].startswith("git:")}
    files = {n["attrs"]["source_file"]: f"file:{n['attrs']['repo']}:{n['attrs']['source_file']}"
             for n in code if n["attrs"].get("source_file")}
    commits |= {e["src"] for f_id in files.values() for e in store.edges(dst=f_id, rel="touches")}
    return {
        "id": fid, "label": f["label"], "draft": bool(f["attrs"].get("draft")), "anchor": anchor,
        "text": f["text"], "issues": issues, "pages": pages,
        "links": [(e["dst"], e["prov"], e["conf"], e["evidence"]) for e in impl],
        "files": Counter(n["attrs"]["source_file"] for n in code if n["attrs"].get("source_file")),
        "file_ids": files,
        "entry_points": entry,
        "rationale": [n["label"] for n in code if n["kind"] == "rationale"][:5],
        "depends_on": [c for c, _ in deps.most_common(5)],
        "commits": sorted(commits),
        "owners": owners_mod.for_files(store, files.values()),
    }


def gaps(fx: dict) -> list[str]:
    out = []
    if fx["draft"]:
        out.append("no Jira epic: derived from code only")
    if not fx["pages"]:
        out.append("no Confluence spec page")
    if not fx["issues"] and not fx["draft"]:
        out.append("epic has no child tickets")
    for p in fx["pages"]:
        if st := p["attrs"].get("stale"):
            out.append(f"spec page \"{p['label']}\" may be stale: {st['commits_since_edit']} commits to its code "
                       f"since it was edited {st['edited']}")
    if not fx["files"]:
        out.append("no code found")
    elif all(p == "INFERRED" for _, p, _, _ in fx["links"]):
        low = min((c for _, p, c, _ in fx["links"]), default=0)
        out.append(f"code link is INFERRED only (lowest confidence {low}): verify")
    return out


def render(store: Store, fx: dict, max_tokens: int = 600) -> str:
    a = fx["anchor"]
    src = (f"Jira epic {a['attrs'].get('key')} [{a['attrs'].get('status', '?')}]" if a.get("kind") == "epic"
           else f"DRAFT from code ({a.get('id', '?')})")
    lines = [f"# {fx['label']}  ({fx['id']})", f"Source: {src}"]
    if fx["pages"]:
        lines.append("Spec: " + "; ".join(f"\"{p['label']}\" ({p['id']})" for p in fx["pages"][:5]))
    if fx["issues"]:
        status = Counter(i["attrs"].get("status", "?") for i in fx["issues"])
        lines.append(f"Tickets: {len(fx['issues'])} (" + ", ".join(f"{k} {v}" for k, v in status.items()) + ")")
        lines += [f"  {i['attrs'].get('key', i['id'])} [{i['attrs'].get('status', '?')}] {i['label'][:70]}"
                  for i in fx["issues"][:8]]
    if fx["files"]:
        lines.append(f"Code: {sum(fx['files'].values())} symbols in {len(fx['files'])} files")
        lines += [f"  {path} ({k})" for path, k in fx["files"].most_common(6)]
        lines.append("Entry points: " + ", ".join(
            f"{n['label']} {n['attrs'].get('source_file', '')}:{n['attrs'].get('line', 0)}" for n in fx["entry_points"][:5]))
    if fx["rationale"]:
        lines.append("Why: " + " | ".join(r[:90] for r in fx["rationale"][:3]))
    if fx["depends_on"]:
        lines.append("Depends on: " + ", ".join(
            f"{(store.node(c) or {}).get('label', c)} ({c})" for c in fx["depends_on"]))
    own = fx.get("owners") or {}
    if own.get("owners") or own.get("contributors"):
        lines.append("Owners: " + ", ".join(own.get("owners", [])[:3] or ["no CODEOWNERS"]) +
                     ("; most commits: " + ", ".join(own["contributors"][:3]) if own.get("contributors") else ""))
    provs = Counter(p for _, p, _, _ in fx["links"])
    lines.append("Links: " + ", ".join(f"{k} {v}" for k, v in provs.items()) + f"; commits {len(fx['commits'])}")
    if g := gaps(fx):
        lines.append("Gaps: " + "; ".join(g))
    return clip("\n".join(lines), max_tokens)


def card_for(store: Store, fid: str) -> str:
    """The stored card, or (caller has an access list) one rendered live from what they may see."""
    from .query import restricted
    return render(store, facts(store, fid)) if restricted() else (store.card(fid) or "")


def build_all(store: Store) -> int:
    feats = store.nodes(kind="feature")
    for f in feats:
        store.set_card(f["id"], render(store, facts(store, f["id"])))
    store.commit()
    return len(feats)
