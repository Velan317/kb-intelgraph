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
from collections import defaultdict

from . import query
from .store import Store

# Lucene's English stop words plus question and request filler: "how does the agent ..."
STOP = set("""a an and are as at be but by for if in into is it no not of on or such that the their then there these
they this to was will with how what which why when where who whom does do did can could should would we our us i
me my you your please need needs want wants let lets about from has have had any all some""".split())
LABEL_WEIGHT = 4.0  # a match in a page title or symbol name counts four times a body match
HOP = {"names_code": 0.6, "specifies": 0.6, "specified_by": 0.6, "implemented_by": 0.5,
       "implemented_in": 0.5, "mentions": 0.4, "rationale_for": 1.0}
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
    if n["id"].startswith(("code:", "file:")) and n["kind"] in CODE_KINDS:
        return "code"
    return None


def locate(store: Store, question: str, pages: int = 10, issues: int = 5, code: int = 6) -> dict:
    ts = terms(question)
    if not ts:
        return {"terms": [], "pages": [], "issues": [], "code": []}
    hits = [h for h in store.search(" ".join(ts), limit=120, label_weight=LABEL_WEIGHT) if query.allowed(h)]
    score: dict[str, float] = defaultdict(float)
    why: dict[str, list[str]] = defaultdict(list)
    top = -hits[0]["score"] if hits and hits[0]["score"] < 0 else 1.0
    for h in hits:
        s = -h["score"] / top
        score[h["id"]] += s
        why[h["id"]].append(f"text match {s:.2f}")
    for seed in sorted(score, key=score.get, reverse=True)[:30]:  # one hop from the strongest matches
        s = score[seed]
        for e in store.edges(src=seed) + store.edges(dst=seed):
            w = HOP.get(e["rel"])
            if not w:
                continue
            other = e["dst"] if e["src"] == seed else e["src"]
            w *= e["conf"] if e["prov"] == "INFERRED" else 1.0
            score[other] += s * w
            why[other].append(f"{e['rel']} {seed} [{e['prov']}]")
    out = {"terms": ts, "pages": [], "issues": [], "code": []}
    caps = {"pages": pages, "issues": issues, "code": code}
    for nid in sorted(score, key=score.get, reverse=True):
        n = store.node(nid)
        b = _bucket(n) if n and query.allowed(n) else None
        if not b or len(out[b]) >= caps[b]:
            continue
        a = n["attrs"]
        item = {"id": nid, "label": n["label"], "score": round(score[nid], 3), "why": why[nid][:4]}
        if b == "pages":
            item |= {"page_id": a.get("page_id") or nid.split(":", 1)[1], "url": a.get("url", ""), "space": a.get("space", ""),
                     "stale": bool(a.get("stale"))}
        elif b == "issues":
            item |= {"key": a.get("key") or nid.split(":", 1)[1], "status": a.get("status", "")}
        else:
            item |= {"repo": a.get("repo", ""), "file": a.get("source_file", ""), "line": a.get("line", 1)}
        out[b].append(item)
    return out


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
