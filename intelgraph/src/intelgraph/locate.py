"""locate(question): which pages, tickets and code an answer should be read from, and why.

The first stage of retrieval-augmented answering. intelgraph does not answer: it hands a
reader (e.g. the KB RAG layer) a short, ranked list of sources to fetch live under the
user's own permission, so the reader no longer has to guess pages by keyword search.

    question -> text match (stemmed BM25, title weighted) -> one hop along the graph's links
             -> pages / issues / code, each with a score and the reasons it was picked

A code comment or docstring that matches counts for the code it explains. Every result passes
the caller's access list; the live fetch that follows is still the real permission check.
"""
import re
import threading
from collections import defaultdict
from urllib.parse import quote

from . import embed, query
from .store import Store

# Lucene's English stop words plus question and request filler: "how does the agent ..."
STOP = set("""a an and are as at be but by for if in into is it no not of on or such that the their then there these
they this to was will with how what which why when where who whom does do did can could should would we our us i
me my you your please need needs want wants let lets about from has have had any all some
add adds added adding feature features implement implements implemented implementing build builds building
create creates created creating make makes making new support supports supporting change changes changing
update updates updated updating improve improves improving like would also enable allow provide introduce
ability capability functionality""".split())  # request filler: says "a change is wanted", not what about
LABEL_WEIGHT = 4.0  # a match in a page title or symbol name counts four times a body match
HOP = {"names_code": 0.6, "specifies": 0.6, "specified_by": 0.6, "implemented_by": 0.5,
       "implemented_in": 0.5, "mentions": 0.4, "rationale_for": 1.0, "touches": 0.5, "includes": 0.5}
MEANING_FLOOR = 0.68  # ponytail: tuned on 8 requests over a 78-node sample (bge-small): right answers 0.69-0.80, unrelated nearest 0.52-0.65; re-tune on a real set
MEANING_TOP = 0.80
NEAREST = 40  # semantic seeds taken per lookup
FILES = 5  # files shown per commit or pull request
CODE_KINDS = {"function", "method", "class", "file", "module", "symbol", "doc"}


def terms(question: str, cap: int = 24) -> list[str]:
    out = []
    for t in re.findall(r"[A-Za-z0-9_]+", question.lower()):
        if len(t) > 1 and t not in STOP and t not in out:
            out.append(t)
    return out[:cap]


def _bucket(n: dict) -> str | None:
    if n["id"].startswith("conf:"):
        return "pages"
    if n["id"].startswith("jira:"):
        return "issues"
    if n["id"].startswith(("git:", "pr:")):
        return "changes"
    if n["id"].startswith(("code:", "file:")) and n["kind"] in CODE_KINDS:
        return "code"
    return None


def _name(n: dict) -> str:
    """How a reason names the node it came from: a commit or pull request by its subject, anything else by id."""
    return f"{n['kind']} '{n['label'][:70]}'" if n["id"].startswith(("git:", "pr:")) else n["id"]


def _hop(store: Store, seeds: list[str], rels: dict, scale: float, score: dict, why: dict) -> set[str]:
    """Add each seed's score to its linked nodes, with the reason. Returns the nodes reached.
    A seed the caller may not see never lends a score or a reason: it could not be named."""
    reached = set()
    for seed in seeds:
        node = store.node(seed)
        if not query.allowed(node):
            continue
        s = score[seed]
        for e in store.edges(src=seed) + store.edges(dst=seed):
            w = rels.get(e["rel"])
            if not w:
                continue
            fwd = e["src"] == seed
            other = e["dst"] if fwd else e["src"]
            score[other] += s * w * scale * (e["conf"] if e["prov"] == "INFERRED" else 1.0)
            how = f"{_name(node)} {e['rel']} this" if fwd else f"this {e['rel']} {_name(node)}"
            why[other].append(f"{how} [{e['prov']}]" + (f" (via {why[seed][0]})" if scale < 1 and why[seed] else ""))
            reached.add(other)
    return reached


def _date(n: dict | None) -> str:
    a = n["attrs"] if n else {}
    return a.get("date") or a.get("updated") or ""


def _change(store: Store, n: dict) -> dict:
    """A commit or pull request with the tickets it names and the files it touches (only those the caller may see)."""
    a = n["attrs"]
    seen = lambda rel, pre: [m for e in store.edges(src=n["id"], rel=rel) if e["dst"].startswith(pre)  # noqa: E731
                             if query.allowed(m := store.node(e["dst"]))]
    return {"kind": "commit" if n["id"].startswith("git:") else "pr", "repo": a.get("repo", ""),
            "date": _date(n), "author": a.get("author", ""), "url": a.get("url", ""),
            "state": a.get("state", ""),
            "tickets": [m["attrs"].get("key") or m["id"].split(":", 1)[1] for m in seen("mentions", "jira:")],
            "files": [m["attrs"].get("source_file") or m["label"] for m in seen("touches", "file:")][:FILES]}


_MEANING: dict[str, tuple] = {}
_MEANING_LOCK = threading.Lock()


def _index(store: Store):
    """(embedder, vector ids, unit matrix) of the graph's vectors, or None when it has none of the model this process can run."""
    stamp = store.get_meta("vec_stamp")
    if not stamp or store.get_meta("vec_model") != embed.MODEL or not (embedder := embed.meaning_embedder()):
        return None
    try:
        import numpy as np
    except ImportError:
        return None
    with _MEANING_LOCK:  # one matrix per graph file, shared by every connection and thread; loaded once per graph version
        cached = _MEANING.get(str(store.path))
        if not cached or cached[0] != stamp:
            rows = store.all_vectors()
            dim = int(store.get_meta("vec_dim") or 0)
            ok = [r for r in rows if len(r[1]) == dim * 4]
            # ponytail: brute-force cosine over every vector; fine to ~100k. Beyond that, a vector index (sqlite-vec / HNSW).
            cached = _MEANING[str(store.path)] = (stamp, [r[0] for r in ok], np.frombuffer(b"".join(r[1] for r in ok), dtype=np.float32).reshape(len(ok), dim))
    return (embedder, *cached[1:]) if cached[1] else None


def _sims(store: Store, text: str):
    """(vector ids, cosine of each to the text), or None."""
    if not (got := _index(store)):
        return None
    import numpy as np
    embedder, ids, matrix = got
    q = np.asarray(embedder([text], query=True)[0], dtype=np.float32)
    if matrix.shape[1] != q.shape[0] or not (norm := float(np.linalg.norm(q))):
        return None
    return ids, matrix @ (q / norm)


def _near(store: Store, ts: list[str]) -> list[tuple[str, float, int | None]]:
    """The visible nodes closest in meaning to the request: [(id, cosine, heading index or None)], best first. Empty unless the
    graph has vectors of the model this process can run: then the lookup is word-only, exactly as before. Titles, names and a
    page's headings (ids with "@h": they count for their page, with the heading that matched); body passages (ids with "#")
    are for near_pages."""
    if not (got := _sims(store, " ".join(ts))):
        return []
    ids, sims = got
    out, seen = [], set()
    for i in (-sims).argsort():
        if sims[i] < MEANING_FLOOR or len(out) >= NEAREST:
            break
        nid = embed.node_of(ids[i])
        if "#" not in ids[i] and nid not in seen and query.allowed(store.node(nid)):  # a hidden node is dropped here, before it can seed anything
            seen.add(nid)
            out.append((nid, float(sims[i]), embed.heading_of(ids[i])))
    return out


def _section(n: dict, ts: list[str], k: int | None = None) -> dict | None:
    """The stored heading of a page that matched the request: the one its heading vector picked (k), else the one sharing the
    most request words (5-letter stems, as the stand-in ranker compares words); None when no heading shares a word."""
    hs = n["attrs"].get("headings") or []
    if k is not None and k < len(hs):
        return hs[k]
    want = {t[:5] for t in ts}
    best = max(hs, key=lambda h: len(want & {w[:5] for w in terms(h["text"])}), default=None)
    return best if best and want & {w[:5] for w in terms(best["text"])} else None


def near_pages(store: Store, text: str, n: int = 30) -> list[str]:
    """Page ids (Confluence's) of the n pages closest in meaning to the text, best first, from the page title and body-passage
    vectors the build stored; [] without them. A page scores its best vector plus the mean of its vectors (kb.local_models'
    nearest_pages rule: the best alone misses a page worded unlike the question, the mean alone a detail deep in a long page).
    No floor: the caller merges these by rank with the graph's own pick, and the re-ranker and evidence gate decide."""
    if not text.strip() or not (got := _sims(store, text)):
        return []
    ids, sims = got
    best: dict[str, float] = {}
    total: dict[str, list] = defaultdict(lambda: [0.0, 0])
    for i, sim in zip(ids, sims.tolist()):  # ponytail: a Python pass over the vectors; group them in _index if pages reach ~100k passages
        if i.startswith("conf:"):
            nid = embed.node_of(i)
            best[nid] = max(best.get(nid, -1.0), sim)
            total[nid][0] += sim
            total[nid][1] += 1
    out = []
    for nid in sorted(best, key=lambda k: best[k] + total[k][0] / total[k][1], reverse=True):
        node = store.node(nid)
        if node and query.allowed(node):
            out.append(str(node["attrs"].get("page_id") or nid.split(":", 1)[1]))
            if len(out) >= n:
                break
    return out


def locate(store: Store, question: str, pages: int = 10, issues: int = 5, code: int = 6, changes: int = 6, live: dict | None = None) -> dict:
    """live: {node id: [score, reason, ...]} from searches run live at question time (query.weigh): they add to a node's score
    like a text match and hop the same way, in place of the page, ticket and comment text the map no longer stores."""
    ts = terms(question)
    if not ts:
        return {"terms": [], "pages": [], "issues": [], "code": [], "changes": []}
    hits = [h for h in store.search(" ".join(ts), limit=120, label_weight=LABEL_WEIGHT) if query.allowed(h)]
    score: dict[str, float] = defaultdict(float)
    why: dict[str, list[str]] = defaultdict(list)
    top = -hits[0]["score"] if hits and hits[0]["score"] < 0 else 1.0
    for h in hits:
        s = -h["score"] / top
        score[h["id"]] += s
        why[h["id"]].append(f"text match {s:.2f}")
    heading: dict[str, int] = {}
    for nid, sim, k in _near(store, ts):  # same scoring from here on; a word hit and a meaning hit on one node add up
        # At the floor it counts as half a top word hit, at MEANING_TOP and over as a whole one: bge-small puts a real paraphrase
        # ("pdf attachment" for "read uploaded files") only just over the floor, and scaled from zero it never survived the hop to its files.
        score[nid] += 0.5 + 0.5 * min(1.0, (sim - MEANING_FLOOR) / (MEANING_TOP - MEANING_FLOOR))
        why[nid].append(f"close in meaning ({sim:.2f})" + (" by a section heading" if k is not None else ""))
        if k is not None:
            heading[nid] = k
    for nid, (s, reason, *_) in (live or {}).items():
        if query.allowed(store.node(nid)):
            score[nid] += s
            why[nid].append(reason)
    # One hop from the strongest matches; then from the tickets that hop reached, on to the pages that specify them
    # (commit -> ticket it names -> page), at half weight.
    reached = _hop(store, sorted(score, key=score.get, reverse=True)[:30], HOP, 1.0, score, why)
    _hop(store, sorted(r for r in reached if r.startswith("jira:")), {k: HOP[k] for k in ("specifies", "specified_by")}, 0.5, score, why)
    out = {"terms": ts, "pages": [], "issues": [], "code": [], "changes": []}
    caps = {"pages": pages, "issues": issues, "code": code, "changes": changes}
    done = {b: [] for b in caps}
    when = lambda i: _date(store.node(i)) if i.startswith(("git:", "pr:")) else ""  # noqa: E731
    order = sorted(score, key=when, reverse=True)  # equal scores: newest first (the sorts below are stable)
    order.sort(key=lambda i: -round(score[i], 3))
    for nid in order:
        n = store.node(nid)
        b = _bucket(n) if n and query.allowed(n) else None
        if not b or len(done[b]) >= caps[b]:
            continue
        a = n["attrs"]
        item = {"id": nid, "label": n["label"], "score": round(score[nid], 3), "why": why[nid][:4]}
        if b == "pages":
            item |= {"page_id": a.get("page_id") or nid.split(":", 1)[1], "url": a.get("url", ""), "space": a.get("space", ""),
                     "stale": bool(a.get("stale"))}
            if sec := _section(n, ts, heading.get(nid)):  # the section to cite: heading text, its anchor and a link to it
                item["section"] = sec | ({"url": f"{item['url']}#{quote(sec['anchor'])}"} if item["url"] and sec["anchor"] else {})
        elif b == "issues":
            item |= {"key": a.get("key") or nid.split(":", 1)[1], "status": a.get("status", ""), "type": n["kind"], "url": a.get("url", "")}
        elif b == "changes":
            item |= _change(store, n)
        else:
            item |= {"repo": a.get("repo", ""), "file": a.get("source_file", ""), "line": a.get("line", 1)}
        done[b].append(item)
    return out | done


def demo() -> None:
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        s = Store(Path(d) / "g.db")
        s.add_node("conf:1", "page", "Retry policy", text="Retries use exponential backoff, capped at 30 seconds.", page_id="1")
        s.add_node("conf:2", "page", "Release notes", text="Nothing about that here.", page_id="2")
        s.add_node("code:r:backoff", "function", "backoff", repo="r", source_file="retry.py", line=3)
        s.add_edge("conf:1", "code:r:backoff", "names_code")
        r = locate(s, "How do we retry a failed call?")
        assert r["terms"] == ["retry", "failed", "call"]
        assert [p["page_id"] for p in r["pages"]] == ["1"], r  # "retry" matches "Retries" (stemmed)
        assert r["code"][0]["file"] == "retry.py" and "names_code" in r["code"][0]["why"][0]
        s.close()


if __name__ == "__main__":
    demo()
    print("ok")
