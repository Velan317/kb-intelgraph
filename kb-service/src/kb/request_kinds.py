"""One answer shape per kind of request: what the graph says, as lists built by code (never written by a model).

    gather(store, allow, question, kind, topic, subject)  ->  one locate, then
        related   code / changes / tickets that match (commits and pull requests newest first for dev and locate)
        graph_pages
        touches   dev_request: dependents, files and features of the top located files (bounded, with the rest counted)
        owners    dev_request: people recorded on those files
    choices(store, allow, topic) -> the clarifying question for a vague request, from repositories and features

Everything runs under the asking person's rule: `allow` is their app.state.graph_allow_for(...)(store) (None = everything, locally).
Owners come from file nodes, which carry the code acl; the map shows the same people on a symbol, so a file the
rule hides contributes nobody and a source the map hides contributes no ticket, page or feature here either.
"""
from __future__ import annotations

import re
from collections import Counter
from contextlib import contextmanager

from kb.grounding import EVIDENCE_GATE
from kb.intelgraph_fetch import FLOOR
from kb.question import _VERBS, _terms, no_topic, on_subject

SHOW = 5  # items listed per group; the rest are counted
TOP = 3   # located files whose impact and people are looked up
CHOICES = 5
OPEN_QUESTION = "Which product, service or component is this about?"


@contextmanager
def visible(allow):
    from intelgraph import query
    token = query.ALLOW.set(allow)
    try:
        yield
    finally:
        query.ALLOW.reset(token)


_REL = {  # relation -> (this item is the target of it, this item is the source of it): what a person reads
    "touches": ("changed by {}", "changes {}"), "mentions": ("mentioned by {}", "mentions {}"),
    "rationale_for": ("has a design note", "is the design note for {}"), "names_code": ("named in {}", "names {}"),
    "specifies": ("specified by {}", "specifies {}"), "specified_by": ("specifies {}", "specified by {}"),
    "implemented_by": ("implements {}", "implemented by {}"), "implemented_in": ("has {} implemented in it", "implemented in {}"),
    "includes": ("included in {}", "includes {}")}
_FWD = re.compile(rf"^(.+?) ({'|'.join(_REL)}) this\b")
_REV = re.compile(rf"^this ({'|'.join(_REL)}) (.+?)(?: \[|\s*\(via|$)")


def _noun(name: str) -> str:
    """A node as locate names it (a commit by its subject, anything else by id) in words a person uses."""
    if name.startswith(("commit '", "pr '")):
        return name.replace("pr '", "pull request '", 1)
    kind, _, rest = name.partition(":")
    return {"jira": f"ticket {rest}", "file": f"file {rest.rsplit(':', 1)[-1].rsplit('/', 1)[-1]}", "code": f"code {rest.rsplit(':', 1)[-1].rsplit('/', 1)[-1]}",
            "conf": "a documentation page", "feature": "a feature"}.get(kind, "another item")


def plain_why(why: str) -> str:
    """One reason from locate in plain words: never a raw id, a provenance tag or a bare score. The raw text stays in `why` for agents."""
    if why.startswith("text match"):
        return "matches your words"
    if why.startswith("close in meaning"):
        return "close in meaning"
    if m := _FWD.match(why):
        return _REL[m.group(2)][0].format(_noun(m.group(1)))
    if m := _REV.match(why):
        return _REL[m.group(1)][1].format(_noun(m.group(2)))
    return "linked to this in the graph"


def reasons(item: dict) -> list[str]:
    return list(dict.fromkeys(plain_why(w) for w in item["why"][:2]))


def trim(item: dict) -> dict:
    """What a person is shown of a located code, change or ticket: a few fields, https links only. `why` is the raw reason (agents);
    `reasons` the same in plain words (the console)."""
    keep = ("label", "repo", "file", "line", "kind", "date", "author", "tickets", "files", "key", "status", "type")
    return {k: item[k] for k in keep if item.get(k)} | {"why": item["why"][:2], "reasons": reasons(item)} | (
        {"url": item["url"]} if str(item.get("url", "")).startswith("https:") else {})


def _files(store, code: list[dict]) -> list[str]:
    from intelgraph import query
    ids = [c["id"] if c["id"].startswith("file:") else f"file:{c['repo']}:{c['file']}" for c in code[:TOP]]
    return list(dict.fromkeys(i for i in ids if query.allowed(store.node(i))))


def names(store, allow, terms: tuple[str, ...]) -> bool:
    """Does anything the graph holds carry this name: a repository, or the title, file or space of something its words find?
    "my exisitng code base" names nothing, and a subject that names nothing would set every page and every file aside."""
    from intelgraph import query
    with visible(allow):
        return any(on_subject(terms, n["label"]) for n in store.nodes(kind="repo") if query.allowed(n)) or any(
            query.allowed(h) and h["kind"] == "page" and on_subject(terms, h["label"], str(h["attrs"].get("space", "")))
            for h in store.search(" ".join(terms), limit=60, label_weight=4.0))


def repos(store, allow) -> list[str]:
    """Names of the repositories this person's rule shows."""
    from intelgraph import query
    with visible(allow):
        return [n["label"] for n in store.nodes(kind="repo") if query.allowed(n)]


def spaces(store, allow) -> list[tuple[str, str]]:
    """(key, name) of the documentation spaces this person's rule shows."""
    from intelgraph import query
    with visible(allow):
        return [(n["attrs"].get("key", ""), n["label"]) for n in store.nodes(kind="space") if query.allowed(n)]


def about(terms: tuple[str, ...], item: dict) -> bool:
    """Is this located code, change or ticket about the subject? The evidence's own rule (question.on_subject) over what
    identifies the item: its label, repository, file path, ticket key, and the reasons it was found (they name the code or
    commit that led to it: a ticket the subject's code implements is about the subject). A commit in repo `intake-agent` is
    about "intake agent" through its repo even if its message never says so."""
    return on_subject(terms, item.get("label", ""), item.get("repo", ""), item.get("file", ""), item.get("key", ""), " ".join(item.get("why", [])))


# Words that say what KIND of thing is wanted, not what it is about: "which file handles invoices" is about invoices.
_GENERIC = {"file", "files", "module", "modules", "class", "classes", "function", "functions", "package", "code", "handle", "handles",
            "handled", "handling", "define", "defines", "defined", "contain", "contains", "responsible", "implementation", "located", "where"}


def on_topic(store, question: str, subject_terms: tuple[str, ...], live: dict | None = None) -> set[str] | None:
    """Ids of the nodes that match the TOPIC on their own: a hit on what the request says besides its subject and its filler,
    or a node close to such a hit; never one that is only near the subject. "invoices" for the intake agent finds nothing there, and the agent's
    upload files, which are about the subject but not the topic, are not listed for it. The words come from the request itself
    (the analysis's topic drops words like "user"). None: nothing besides the subject and filler was said, so nothing to match."""
    from intelgraph.locate import locate, terms
    own = {t.rstrip("s") for t in subject_terms} | {"subject"}
    words = [w for w in terms(re.sub(r"\(subject:[^)]*\)", " ", question)) if w.rstrip("s") not in own and w not in _GENERIC]
    if not words:
        return None
    # a live hit counts for the topic only through a word that is not the subject's (or "orbit" would put every file on topic)
    seeds = {i: s for i, s in (live or {}).items() if any(w.rstrip("s") not in own and w not in _GENERIC for w in s[2])}
    found = locate(store, " ".join(words), pages=0, issues=100, code=200, changes=200, live=seeds)
    # a word or meaning hit on the topic, or one step from a strong hit (a file the ticket for the topic is implemented in: FLOOR)
    return {i["id"] for k in ("issues", "code", "changes") for i in found[k]
            if i["score"] >= FLOOR or any(w.startswith(("text match", "close in meaning")) for w in i["why"])}


def linked(store, node_id: str, ids: set[str]) -> bool:
    """Is this node tied to one of those nodes through the graph, directly or through one page or feature between them?
    A ticket carries no product name; the code it is implemented in, or the page that specifies it and names that code, does."""
    from intelgraph import query
    first = {e["dst"] if e["src"] == node_id else e["src"] for e in store.edges(src=node_id) + store.edges(dst=node_id)}
    if first & ids:
        return True
    return any(query.allowed(store.node(mid)) and any((e["dst"] if e["src"] == mid else e["src"]) in ids
                                                       for e in store.edges(src=mid) + store.edges(dst=mid)) for mid in first)


def touches(store, code: list[dict]) -> dict | None:
    """What a change to the top located code reaches: code that depends on it, its files, the features that include it.
    One lookup per located file: the others are located too, and a file that imports another must be listed, not hidden."""
    from intelgraph import query
    got = [query.impact(store, [c["id"]] + ([e["dst"] for e in store.edges(src=c["id"], rel="contains")][:50]
                                            if c["id"].startswith("file:") else [])) for c in code[:TOP]]
    if not got:
        return None
    files = sorted({f for g in got for f in g["files"]})
    names = sorted({store.node(f)["label"] for g in got for f in g["features"]})
    # ponytail: summed, so a node reached from two files counts twice
    return {"dependents": sum(g["dependents"] for g in got), "files": files[:SHOW], "more_files": max(0, len(files) - SHOW),
            "features": names[:SHOW], "more_features": max(0, len(names) - SHOW)}


def people(store, code: list[dict]) -> list[str]:
    from intelgraph import owners
    got = owners.for_files(store, _files(store, code))
    return list(dict.fromkeys(got["owners"] + got["contributors"]))[:SHOW]


def gather(store, allow, question: str, kind: str, topic: str = "", subject: str = "", live: dict | None = None) -> dict:
    """The one graph lookup of a request, shaped for its kind. With a subject only items about it are kept (`about`);
    without one, items under FLOOR are dropped: an empty list is better than a misleading one."""
    from intelgraph.locate import locate
    terms = tuple(subject.split())
    with visible(allow):
        # live: the read's live search hits (map ids, kb.intelgraph_fetch), weighed like text matches
        found = locate(store, question, pages=3, issues=40, code=60, changes=60, live=live)  # wide, then filtered: off-subject items must not fill the caps
        direct = on_topic(store, question, terms, live) if terms else None  # with a subject an item must be about it AND about the topic
        keep = (lambda i: about(terms, i) and (direct is None or i["id"] in direct)) if terms else (lambda i: i["score"] >= FLOOR)
        found["changes"] = [i for i in found["changes"] if keep(i)]
        named = {k for c in found["changes"] for k in c.get("tickets", [])} if terms else set()  # a ticket an on-subject commit names
        found["code"] = [i for i in found["code"] if keep(i)]
        mine = {i["id"] for i in found["code"] + found["changes"]} if terms else set()
        found["issues"] = [i for i in found["issues"] if keep(i) or i.get("key") in named or (direct is None or i["id"] in direct) and linked(store, i["id"], mine)]
        for k, cap in (("code", 6), ("changes", 6), ("issues", 5)):
            found[k] = found[k][:cap]
        if kind in ("dev_request", "locate"):
            found["changes"].sort(key=lambda c: c.get("date", ""), reverse=True)
        related = {k: [trim(i) for i in found[k]] for k in ("code", "changes", "issues")}
        out = {"graph_pages": [{"title": p["label"], "why": p["why"][:2], "reasons": reasons(p)} for p in found["pages"]], "related": related}
        if kind == "dev_request":
            out |= {"touches": touches(store, found["code"]), "owners": people(store, found["code"])}
        if kind in ("dev_request", "locate"):
            if not (related["code"] or related["changes"] or related["issues"] and kind == "locate"):
                out["nothing"] = f"Nothing in the code or its history matches {topic or 'this request'}" + (f" for {subject}" if subject else "")
    return out


def choices(store, allow, topic: str) -> dict:
    """The repositories and features whose names or contents match the topic. A page has no product name in the
    graph (its space key never appears in the text), so pages count towards a feature's choice, never as one."""
    from intelgraph import query
    from intelgraph.locate import terms
    with visible(allow):
        repos: Counter = Counter()
        files: dict[str, set] = {}
        feats: dict[str, int] = {}
        ts = terms(topic)
        for h in (store.search(" ".join(ts), limit=120) if ts else []):
            if not query.allowed(h):
                continue
            a = h["attrs"]
            if h["kind"] == "feature":
                feats[h["label"]] = sum(1 for e in store.edges(src=h["id"], rel="specified_by") if query.allowed(store.node(e["dst"])))
            elif a.get("repo") and h["id"].startswith(("code:", "file:", "git:", "pr:")):
                repos[a["repo"]] += 1
                if a.get("source_file"):
                    files.setdefault(a["repo"], set()).add(a["source_file"])
        picks = [{"subject": r, "label": r, "weight": n,
                  "detail": f"code, {len(files.get(r, ()))} matching files" if files.get(r) else f"{n} matching changes"}
                 for r, n in repos.items()]
        picks += [{"subject": f, "label": f, "weight": 1 + n, "detail": f"feature, {n} pages"} for f, n in feats.items()]
        if not ts:  # nothing to match: offer the repositories
            picks = [{"subject": n["label"], "label": n["label"], "weight": 1, "detail": "code repository"}
                     for n in (store.node(r["id"]) for r in store.db.execute("SELECT id FROM nodes WHERE kind='repo'")) if query.allowed(n)]
    picks.sort(key=lambda c: -c["weight"])
    picks = [{k: v for k, v in c.items() if k != "weight"} for c in picks[:CHOICES]]
    return {"question": "Which one do you mean?" if picks else OPEN_QUESTION, "choices": picks}


def page_names(sources) -> list[dict]:
    """The products the documentation pages that passed the evidence gate belong to, as far as their titles say.
    The graph keeps no product name for a page (only a space key), so a name is read from the title: the part before
    "<Name>: ", or the first two words when at least two pages open with them ("Orbit Notify Overview", "Orbit
    Notify Retries"). Limits: a page with neither shape names no product and is ignored; a name is a guess from
    wording, which is why it is only ever offered as a choice for a person to pick, never used to filter silently."""
    titles = list(dict.fromkeys(s.title for s in sources if s.url and (s.relevance or 0) >= EVIDENCE_GATE))
    lead = Counter(" ".join(t.split()[:2]) for t in titles if ": " not in t)
    names: dict[str, int] = {}
    for t in titles:
        name = t.split(": ", 1)[0] if ": " in t else " ".join(t.split()[:2])
        ok = ": " in t and len(name.split()) <= 4 or ": " not in t and len(name.split()) == 2 and lead[name] > 1 and not re.fullmatch(_VERBS, name.split()[0].lower())
        if ok:
            names[name] = names.get(name, 0) + 1
    return [{"subject": n, "label": n, "detail": f"documentation, {k} page{'s' * (k > 1)}"} for n, k in names.items()]


def clarify(store, allow, ctx, related: dict | None = None) -> dict | None:
    """The question to ask back, decided AFTER the search from what it returned, or None when the request can be answered
    (or plainly not found) as asked.
    Nothing found and the request names a system nothing here is called: ask which one, offering the repositories.
    Refused (no evidence): ask, offering what the graph holds for the topic. Evidence passed the gate: ask only when the
    candidates (those graph choices plus the products of the passing pages) are two or more DISTINCT subjects, since the
    answer would then pick one product for the person. Two names are one subject when either one is about the other
    (question.on_subject), so the repository `intake-agent` and its feature `intake-agent: knowledge` count once."""
    if getattr(ctx, "products", None):  # kb.products: the evidence came from two or more products and the request named none
        return {"question": "Which product do you mean?",
                "choices": [{"subject": p, "label": p, "detail": "documentation space"} for p in ctx.products[:CHOICES]]}
    if ctx.kind != "vague" and not ctx.subject_terms and ctx.status == "ok":
        # No subject and the passages that passed come from two or more named products: an answer would mix them or pick one.
        # A name the question itself says is the person's choice already.
        picks = [c for c in page_names(ctx.sources) if not on_subject(_terms(c["subject"]), ctx.question)]
        return _distinct(picks) if len(picks) == len(page_names(ctx.sources)) else None
    if ctx.kind != "vague":
        said = ctx.unnamed or ctx.subject_terms
        if store and ctx.status != "ok" and said and not any((related or {}).values()) and (ctx.unnamed or not names(store, allow, said)):
            repos = choices(store, allow, "")["choices"]
            return {"question": f"Nothing here is called {' '.join(said)}. Which system do you mean?", "choices": repos} if repos else None
        return None
    found = choices(store, allow, ctx.topic) if store else {"question": OPEN_QUESTION, "choices": []}
    if ctx.status != "ok" or no_topic(ctx.topic):  # a request that names no topic has no answer to give: ask
        return found
    return _distinct(found["choices"] + page_names(ctx.sources))


def _distinct(candidates: list[dict]) -> dict | None:
    """Two or more distinct subjects -> the question to ask; two names are one subject when either one is about the other."""
    picks: list[dict] = []
    for c in candidates:
        t = _terms(c["subject"])
        if not any(on_subject(t, c2["subject"]) or on_subject(_terms(c2["subject"]), c["subject"]) for c2 in picks):
            picks.append(c)
    return {"question": "Which one do you mean?", "choices": picks[:CHOICES]} if len(picks) > 1 else None


def outcome(kind: str, status: str | None, related: dict, clarify: dict | None) -> str:
    """The console's label. status: the guarded answer's (answered | partial | refused) or None when no answer was written."""
    if clarify:
        return "needs_clarification"
    if status in ("answered", "partial"):
        return status
    if kind in ("dev_request", "locate"):
        found = any(related.get(k) for k in ("code", "changes", "issues"))
        return ("existing_work_found" if kind == "dev_request" else "located") if found else "nothing_found"
    return status or "evidence_only"


def doc_line(subject: str, topic: str) -> str:
    return f"No page about {subject} covers {topic or 'this request'}" if subject else f"No page covers {topic or 'this request'}"


def api_extras(store, allow, ctx) -> dict:
    """The optional fields /api/read returns beside the sealed context: related lists, and a clarifying question for a vague request."""
    view = gather(store, allow, ctx.question, ctx.kind, ctx.topic, " ".join(ctx.subject_terms), ctx.live.get("seeds"))
    out = {"related": view["related"] | {k: view[k] for k in ("touches", "owners") if view.get(k)}}
    if ctx.live.get("notes"):  # a live search that could not run for this person (no Jira in their sign-in, no checkout here)
        out["live"] = ctx.live["notes"]
    if asked := clarify(store, allow, ctx, view["related"]):
        out["clarify"] = asked
    return out
