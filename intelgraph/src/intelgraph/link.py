"""Linker: turns the per-source graphs into one feature-centred graph.

Order matters, deterministic first:
1. Issue keys written in code comments and docs -> mentions (EXTRACTED).
2. One feature per epic -> anchored_to (EXTRACTED). Its tickets, pages, commits, files and
   communities are found by walking EXTRACTED edges.
3. Epics with no code reached that way get a lexical match to a code community (INFERRED,
   with a confidence and the matched terms as evidence).
   Spec pages that name files or functions in their code blocks link to that code (names_code,
   EXTRACTED); an epic's pages pass those links on to its feature.
4. Human verdicts are applied: a rejected link is removed, a confirmed one becomes EXTRACTED with
   "confirmed by" evidence. Verdicts live in their own table, so they survive every rebuild.
5. Source folders whose code no feature claims become DRAFT features, built from code alone.
   Pinned dependency snapshots (repo names with @version) never become features.
"""
import json
import math
import random
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import PurePosixPath

from .code import is_test
from .embed import cosine, embedder
from .gitlog import keys_in
from .query import footprint
from .store import Store

STOP = set("""a an the and or of to in for on with by is are be as at from this that it its into via
use uses used using when then than should must can will not no all any each per new add update
feature epic story task page user users data system support""".split())
MIN_INFERRED = 0.25    # below this a lexical match is too weak to record
MIN_FUNCTIONS = 3      # a folder with fewer functions is glue, not a feature
MIN_SIMILARITY = 0.62  # embedding cosine below this is not a match (bge-small); tune on the gold set


def threshold(store: Store, method: str, default: float) -> float:
    """Tuned from reviewer verdicts when there are enough of them (see tune), else the default."""
    return json.loads(store.get_meta("thresholds", "{}") or "{}").get(method, {}).get("threshold", default)


def method_of(edge: dict) -> str:
    ev = edge.get("evidence") or ""
    if ev.startswith("terms:"):
        return "lexical"
    if ev.startswith("embedding similarity"):
        return "embedding"
    return f"graphify:{edge['rel']}"


def run(store: Store, projects: set[str]) -> dict:
    store.clear("feature:")
    mentions = _code_mentions(store, projects)
    named = _doc_code_refs(store)
    anchored = _epic_features(store)
    inferred = _infer_code(store)
    verdicts = apply_feedback(store)
    drafts = _code_only_features(store)
    store.commit()
    return {"mentions": mentions, "page_code_refs": named, "epic_features": anchored, "inferred_links": inferred,
            "feedback_applied": verdicts, "draft_features": drafts}


def apply_feedback(store: Store) -> int:
    applied = 0
    for fb in store.feedback():
        old = store.db.execute("SELECT * FROM edges WHERE src=? AND dst=? AND rel=?",
                               (fb["src"], fb["dst"], fb["rel"])).fetchone()
        if fb["verdict"] == "reject":
            if old:
                store.db.execute("DELETE FROM edges WHERE src=? AND dst=? AND rel=?", (fb["src"], fb["dst"], fb["rel"]))
                applied += 1
        elif store.node(fb["src"]) and store.node(fb["dst"]):
            was = f" (was inferred {old['conf']})" if old and old["prov"] == "INFERRED" else ""
            store.add_edge(fb["src"], fb["dst"], fb["rel"], "EXTRACTED", 1.0,
                           f"confirmed by {fb['by']} on {fb['at'][:10]}{was}")
            applied += 1
    return applied


def record_feedback(store: Store, src: str, dst: str, rel: str, verdict: str, by: str, note: str = "",
                    mode: str = "manual") -> None:
    """mode: 'sample' (picked at random: counts toward the unbiased precision figure), 'boundary'
    (picked for being uncertain: used for tuning), or 'manual'."""
    old = store.db.execute("SELECT * FROM edges WHERE src=? AND dst=? AND rel=?", (src, dst, rel)).fetchone()
    conf = old["conf"] if old and old["prov"] == "INFERRED" else None
    method = method_of(dict(old)) if old and old["prov"] == "INFERRED" else ""
    store.add_feedback(src, dst, rel, verdict, by, datetime.now(timezone.utc).isoformat(timespec="seconds"), note,
                       conf, method, mode)
    apply_feedback(store)
    store.commit()


def review_queue(store: Store, mode: str = "boundary", limit: int = 30, seed: int | None = None) -> list[dict]:
    """Unreviewed inferred links to check. 'boundary': closest to the acceptance threshold first
    (most informative for tuning). 'sample': uniformly random (gives an unbiased precision)."""
    reviewed = {(f["src"], f["dst"], f["rel"]) for f in store.feedback()}
    rows = [dict(r) for r in store.db.execute("SELECT * FROM edges WHERE prov='INFERRED'")
            if (r["src"], r["dst"], r["rel"]) not in reviewed]
    if mode == "sample":
        random.Random(seed).shuffle(rows)
    else:
        limits = {"lexical": threshold(store, "lexical", MIN_INFERRED), "embedding": threshold(store, "embedding", MIN_SIMILARITY)}
        rows.sort(key=lambda e: abs(e["conf"] - limits.get(method_of(e), 0.75)))
    return [dict(e, method=method_of(e)) for e in rows[:limit]]


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% interval for a proportion from n reviews; honest about small samples."""
    if not n:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(max(0.0, c - h), 4), round(min(1.0, c + h), 4))


def tune(store: Store, target: float = 0.9, min_reviews: int = 20) -> dict:
    """Per method, the lowest confidence cut-off whose reviewed links meet the target precision.
    Methods with too few reviews keep their defaults. Saved to meta and used by the next link run."""
    by: dict[str, list] = {}
    for f in store.feedback():
        if f["conf"] is not None and f["method"]:
            by.setdefault(f["method"], []).append((f["conf"], f["verdict"] == "confirm"))
    out = json.loads(store.get_meta("thresholds", "{}") or "{}")
    for method, rows in by.items():
        rows.sort()
        result = {"reviews": len(rows), "precision_all": round(sum(ok for _, ok in rows) / len(rows), 4)}
        if len(rows) >= min_reviews:
            for i, (c, _) in enumerate(rows):
                kept = rows[i:]
                if sum(ok for _, ok in kept) / len(kept) >= target:
                    result.update(threshold=c, precision_kept=round(sum(ok for _, ok in kept) / len(kept), 4), kept=len(kept))
                    break
            else:
                result.update(threshold=1.01, note="no cut-off reaches the target; links of this kind are hidden")
        out[method] = result
    store.set_meta("thresholds", json.dumps(out))
    store.commit()
    return out


def _code_mentions(store: Store, projects: set[str]) -> int:
    count = 0
    for n in store.nodes(prefix="code:"):
        for key in keys_in(n["text"], projects) | {k for k in n["attrs"].get("mentions", []) if k.split("-")[0] in projects}:
            store.add_node(f"jira:{key}", "issue", key, stub=True)
            store.add_edge(n["id"], f"jira:{key}", "mentions", evidence=n["label"][:200])
            count += 1
    return count


def issue_tree(store: Store, epic_id: str) -> list[str]:
    """The epic plus every descendant issue (child_of edges point child -> parent)."""
    seen, todo = [epic_id], [epic_id]
    while todo:
        for e in store.edges(dst=todo.pop(), rel="child_of"):
            if e["src"].startswith("jira:") and e["src"] not in seen:
                seen.append(e["src"])
                todo.append(e["src"])
    return seen


def _doc_code_refs(store: Store) -> int:
    """Pages that name a file or a function in their code blocks -> names_code (EXTRACTED).
    Only unambiguous names link; a name that matches several places is skipped."""
    store.db.execute("DELETE FROM edges WHERE rel='names_code' AND src LIKE 'conf:%'")
    pages = [p for p in store.nodes(kind="page") if p["attrs"].get("code_refs")]
    if not pages:
        return 0
    files = [f["id"] for f in store.nodes(kind="file") if "@" not in f["attrs"].get("repo", "")]
    names: dict[str, list[str]] = {}
    for n in store.db.execute("SELECT id, label FROM nodes WHERE id LIKE 'code:%' AND kind IN ('function','symbol')"):
        if "@" in n["id"].split(":")[1]:
            continue
        names.setdefault(n["label"].strip(".").removesuffix("()"), []).append(n["id"])
    made = 0
    for p in pages:
        refs = p["attrs"]["code_refs"]
        for path in refs.get("paths", []):
            hits = [f for f in files if f.endswith(":" + path) or f.endswith("/" + path)]
            if len(hits) == 1:
                store.add_edge(p["id"], hits[0], "names_code", evidence=f"page names {path}")
                made += 1
        for name in refs.get("names", []):
            hits = names.get(name, [])
            if len(hits) == 1:
                store.add_edge(p["id"], hits[0], "names_code", evidence=f"page names {name}()")
                made += 1
    return made


def _epic_features(store: Store) -> int:
    epics = store.nodes(kind="epic")
    owner = {i: e["id"] for e in epics for i in issue_tree(store, e["id"])}  # ticket -> its epic
    for epic in epics:
        fid = f"feature:{epic['attrs']['key']}"
        store.add_node(fid, "feature", epic["label"], text=epic["text"], acl=epic["acl"],
                       anchor=epic["id"], draft=False)
        store.add_edge(fid, epic["id"], "anchored_to")
        for issue in issue_tree(store, epic["id"]):
            for e in store.edges(dst=issue):
                src = e["src"]
                if src.startswith("conf:"):
                    store.add_edge(fid, src, "specified_by", evidence=f"{src} -> {issue}")
                    # a page specifying tickets of several epics is an overview: it names every epic's code
                    own = {owner.get(s["dst"]) for s in store.edges(src=src, rel="specifies")} - {None}
                    for n in store.edges(src=src, rel="names_code") if len(own) < 2 else []:
                        store.add_edge(fid, n["dst"], "implemented_by", evidence=f"spec page {src} {n['evidence']}")
                elif src.startswith(("git:", "pr:", "change:")):  # commit, GitHub PR or Gerrit change naming the ticket
                    for t in store.edges(src=src, rel="touches"):
                        store.add_edge(fid, t["dst"], "implemented_by", evidence=f"{src} {issue}")
                elif src.startswith("code:"):
                    store.add_edge(fid, src, "implemented_by", evidence=f"comment mentions {issue}")
            for e in store.edges(src=issue, rel="implemented_in"):  # Jira's development panel
                for t in store.edges(src=e["dst"], rel="touches"):
                    store.add_edge(fid, t["dst"], "implemented_by", evidence=f"{issue} dev panel {e['dst']}")
    return len(epics)


def terms(text: str, limit: int = 12) -> list[str]:
    words = [w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", text)]
    words = [p for w in words for p in w.split("_") if len(p) > 2 and p not in STOP]
    return [w for w, _ in Counter(words).most_common(limit)]


def _infer_code(store: Store) -> int:
    """Lexical match of a feature's text to code communities. Zero LLM tokens.

    ponytail: BM25 over symbol names and comments; swap in embeddings if precision on the
    gold set says this misses too much.
    """
    pending = [f for f in store.nodes(kind="feature")
               if not any(e["prov"] == "EXTRACTED" for e in store.edges(src=f["id"], rel="implemented_by"))]
    embed = embedder() if pending else None
    if embed:
        return _infer_by_embedding(store, pending, embed)
    count = 0
    for f in pending:
        words = terms(f["text"])
        if not words:
            continue
        hits: Counter = Counter()
        matched: dict[str, set] = {}
        for n in store.search(" ".join(words), limit=200):
            if not n["id"].startswith("code:") or n["attrs"].get("community") is None:
                continue
            cid = f"community:{n['attrs']['repo']}:{n['attrs']['community']}"
            hits[cid] += 1
            matched.setdefault(cid, set()).update(w for w in words if w in n["text"].lower())
        for cid, h in hits.most_common(3):
            c = store.node(cid)
            if not c or c["attrs"].get("test_only") or "@" in c["attrs"].get("repo", ""):
                continue
            conf = round(min(1.0, len(matched[cid]) / max(3, len(words) / 2)) * min(1.0, h / 5), 2)
            if conf >= threshold(store, "lexical", MIN_INFERRED):
                store.add_edge(f["id"], cid, "implemented_by", "INFERRED", conf,
                               "terms: " + ", ".join(sorted(matched[cid])))
                count += 1
    return count


def _infer_by_embedding(store: Store, features: list[dict], embed) -> int:
    comms = [c for c in store.nodes(kind="community")
             if not c["attrs"].get("test_only") and "@" not in c["attrs"].get("repo", "")]
    texts = []
    for c in comms:
        names = [store.node(m["src"]) for m in store.edges(dst=c["id"], rel="member_of")][:60]
        texts.append(c["label"] + ": " + " ".join(n["label"] for n in names if n))
    cvec = embed(texts) if texts else []
    fvec = embed([f["text"][:2000] for f in features])
    count = 0
    for f, fv in zip(features, fvec):
        scored = sorted(((cosine(fv, cv), c) for c, cv in zip(comms, cvec)), key=lambda t: -t[0])[:3]
        for sim, c in scored:
            if sim >= threshold(store, "embedding", MIN_SIMILARITY):
                store.add_edge(f["id"], c["id"], "implemented_by", "INFERRED", round(sim, 2),
                               f"embedding similarity {sim:.2f} to {c['label']}")
                count += 1
    return count


def _code_only_features(store: Store) -> int:
    """One DRAFT feature per source folder whose code no other feature already covers.

    Folders, not Graphify clusters: clusters follow coupling (a module that reuses another's helpers
    lands in its cluster), which hides real features. Clusters still drive dependencies on cards.
    """
    claimed = {nid for f in store.nodes(kind="feature") for nid in footprint(store, f["id"])}
    groups: dict[tuple[str, str], Counter] = {}
    for n in store.nodes(kind="function"):
        src = n["attrs"].get("source_file", "")
        if n["id"] in claimed or not src or is_test(src) or "@" in n["attrs"].get("repo", ""):
            continue
        key = (n["attrs"]["repo"], str(PurePosixPath(src).parent))
        groups.setdefault(key, Counter())[f"file:{key[0]}:{src}"] += 1
    made = 0
    for (repo, folder), files in groups.items():
        if sum(files.values()) < MIN_FUNCTIONS:
            continue
        fid = f"feature:code:{repo}:{folder}"
        label = "/".join(PurePosixPath(folder).parts[-2:]) if folder != "." else repo
        first = files.most_common(1)[0][0]
        store.add_node(fid, "feature", f"{repo}: {label}", acl=f"code:{repo}", draft=True, anchor=first, folder=folder)
        for file_id in files:
            store.add_edge(fid, file_id, "implemented_by", evidence=f"source folder {folder}")
        made += 1
    return made
