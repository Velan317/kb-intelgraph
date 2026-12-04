"""The one implementation of every read and write the graph offers. The map's local server, the
central HTTP API and the MCP tools all call this, so they can never disagree.

Each call runs as a user: {"name", "allow": [acl prefixes], "roles": [...]}. None means the local
single-person setup (everything allowed). Access lists filter every result; roles gate writes.
"""
import json
import threading
from pathlib import Path

from . import audit, cards, generate, history, link, locate, owners, query, stale, writeback
from .store import Store
from .ui import View

LOCAL = {"name": "local", "allow": [], "roles": ["read", "review", "approve", "admin"]}

# (method, path, params, role, summary): drives routing docs and /openapi.json
ROUTES = [
    ("GET", "/api/features", [], "read", "Every feature: id, label, whether it is a draft derived from code."),
    ("GET", "/api/card", ["id"], "read", "The ~350-token feature card: spec, tickets, code, entry points, owners, gaps."),
    ("GET", "/api/search", ["q", "repo?"], "read", "Files, features, tickets and pages matching text."),
    ("GET", "/api/locate", ["q", "pages?", "issues?", "code?"], "read",
     "Which pages, tickets and code an answer should be read from, ranked, each with the reasons."),
    ("GET", "/api/node", ["id", "repo?"], "read", "One node: attributes, neighbours by relation, card or symbols."),
    ("GET", "/api/neighbours", ["id"], "read", "Direct connections of any node with each edge's provenance."),
    ("GET", "/api/impact", ["id", "repo?"], "read", "What a change to a file, symbol or feature reaches: files, features, repos."),
    ("GET", "/api/path", ["a", "b", "repo?"], "read", "How two nodes connect."),
    ("GET", "/api/source", ["id", "lines?"], "read", "Source lines of a code node."),
    ("GET", "/api/draft", ["id"], "read", "Draft epic, stories and spec page for a feature, with evidence ids."),
    ("GET", "/api/owners", ["id"], "read", "Who created and last changed any node; CODEOWNERS and committers for files and features."),
    ("GET", "/api/changes", ["since?", "until?", "repo?", "src_repo?", "dst_repo?"], "read",
     "What changed in a time window: per repo, new/removed cross-repo dependencies, features, tickets."),
    ("GET", "/api/stale", [], "read", "Spec pages whose code changed a lot since they were edited."),
    ("GET", "/api/accuracy", [], "read", "Measured accuracy: import and call audits, runtime traces, gold set, reviews."),
    ("GET", "/api/review", ["mode?", "limit?"], "review", "Inferred links to check: mode=boundary (most uncertain) or sample (random)."),
    ("GET", "/api/drafts", ["status?"], "read", "Drafts proposed for Jira/Confluence and their status."),
    ("GET", "/api/graph", ["repo?"], "read", "The file-level map (large); repo= gives one repository's own graph."),
    ("GET", "/api/repos", [], "read", "Every repository in the graph with its node count; pinned snapshots flagged."),
    ("GET", "/api/expand", ["id", "repo?"], "read", "A file's symbols and their links (map)."),
    ("GET", "/api/me", [], "read", "Who you are and what you may do."),
    ("POST", "/api/feedback", ["src", "dst", "rel", "verdict", "mode?", "note?"], "review",
     "Confirm or reject a link. Survives rebuilds; mode=sample counts toward the unbiased precision."),
    ("POST", "/api/tune", ["target?", "min_reviews?"], "admin", "Re-derive matching thresholds from verdicts."),
    ("POST", "/api/drafts", ["feature | kind+payload"], "read", "Propose drafts (nothing is written until approved)."),
    ("POST", "/api/drafts/decide", ["id", "verdict"], "approve", "Approve (publish if write-back is on) or reject a draft."),
    ("POST", "/api/sync", ["what", "repo?"], "admin", "Queue a sync: full, poll, or one repo."),
    ("POST", "/api/traces", ["trace"], "admin", "Upload a runtime trace (intelgraph trace) for one repo."),
]


class App:
    def __init__(self, db: str | Path, cfg: dict | None = None, jobs=None, store: Store | None = None):
        self.db = Path(db)
        self.cfg = cfg or {}
        self.jobs = jobs
        self.lock = threading.RLock()  # one SQLite connection; requests take turns
        self.store = store or Store(self.db)
        self._views: dict[tuple, View] = {}
        self._version = None

    def close(self) -> None:
        self.store.close()

    def view(self) -> View:
        """The map for the current access list, rebuilt when the graph has changed since."""
        v = self.store.data_version()
        if v != self._version:
            self._views, self._version = {}, v
        key = query.ALLOW.get()
        key = tuple(key) if key is not None else ("<env>",)
        if key not in self._views:
            self._views[key] = View(self.store)
        return self._views[key]

    def call(self, method: str, path: str, args: dict, user: dict | None):
        user = user or LOCAL
        route = next((r for r in ROUTES if r[0] == method and r[1] == path), None)
        if not route:
            raise LookupError(path)
        if route[3] not in user["roles"]:
            raise PermissionError(f"{path} needs the {route[3]!r} role")
        token = query.ALLOW.set(tuple(user["allow"]) if user is not LOCAL else None)
        try:
            with self.lock:
                return getattr(self, "_" + method.lower() + path.replace("/api", "").replace("/", "_"))(args, user)
        finally:
            query.ALLOW.reset(token)

    # ---------------------------------------------------------------- reads
    def _get_features(self, a, u):
        return [{"id": f["id"], "label": f["label"], "draft": bool(f["attrs"].get("draft")),
                 "anchor": f["attrs"].get("anchor", "")} for f in self.store.nodes(kind="feature") if query.allowed(f)]

    def _get_card(self, a, u):
        f = self.store.node(a["id"])
        if not query.allowed(f) or f["kind"] != "feature":
            raise KeyError(a["id"])
        return {"id": a["id"], "card": cards.card_for(self.store, a["id"])}

    def _get_search(self, a, u):
        return self.view().search(a.get("q", ""), a.get("repo") or None)

    def _get_locate(self, a, u):
        return locate.locate(self.store, a.get("q", ""), int(a.get("pages", 10)), int(a.get("issues", 5)), int(a.get("code", 6)))

    def _get_node(self, a, u):
        return self.view().node(a["id"], a.get("repo") or None)

    def _get_neighbours(self, a, u):
        if not query.allowed(self.store.node(a["id"])):
            raise KeyError(a["id"])
        return {"id": a["id"], "neighbours": query.neighbours(self.store, a["id"])}

    def _get_impact(self, a, u):
        if not query.allowed(self.store.node(a["id"])):
            raise KeyError(a["id"])
        return self.view().impact(a["id"], a.get("repo") or None)

    def _get_path(self, a, u):
        return {"path": self.view().path(a["a"], a["b"], a.get("repo") or None)}

    def _get_source(self, a, u):
        return {"id": a["id"], "source": query.source(self.store, a["id"], int(a.get("lines", 60)))}

    def _get_draft(self, a, u):
        return generate.draft(self.store, a["id"])

    def _get_owners(self, a, u):
        n = self.store.node(a["id"])
        if not query.allowed(n):
            raise KeyError(a["id"])
        out = {"id": a["id"], "label": n["label"], **owners.people(n["attrs"])}
        if a["id"].startswith("feature:"):
            out.update(owners.for_files(self.store, cards.facts(self.store, a["id"])["file_ids"].values()))
        elif a["id"].startswith("file:"):
            out.update(owners.for_files(self.store, [a["id"]]))
            out["functions"] = [{"id": s["id"], "label": s["label"], **owners.people(s["attrs"])}
                                for s in (self.store.node(e["dst"]) for e in self.store.edges(src=a["id"], rel="contains"))
                                if s and query.allowed(s)][:60]
        return out

    def _get_changes(self, a, u):
        out = history.changes(self.store, a.get("since", ""), a.get("until", ""), a.get("repo", ""),
                              a.get("src_repo", ""), a.get("dst_repo", ""), int(a.get("limit", 200)))
        keep = lambda i: query.allowed(self.store.node(i)) or not self.store.node(i)  # noqa: E731 (removed nodes)
        out["rows"] = [r for r in out["rows"] if keep(r["a"])]
        out["features"] = [f for f in out["features"] if keep(f["id"])]
        out["tickets"] = [t for t in out["tickets"] if keep(t["id"])]
        if a.get("src_repo") and a.get("dst_repo"):
            out["first_dependency"] = history.first_dependency(self.store, a["src_repo"], a["dst_repo"])
        return out

    def _get_stale(self, a, u):
        return stale.list_stale(self.store)

    def _get_accuracy(self, a, u):
        return audit.report(self.store)

    def _get_review(self, a, u):
        q = link.review_queue(self.store, a.get("mode", "boundary"), min(int(a.get("limit", 30)), 200))
        out = []
        for e in q:
            s, d = self.store.node(e["src"]), self.store.node(e["dst"])
            if query.allowed(s) and query.allowed(d):
                out.append({**e, "src_label": s["label"], "dst_label": d["label"],
                            "src_file": s["attrs"].get("source_file", ""), "dst_file": d["attrs"].get("source_file", "")})
        return out

    def _get_drafts(self, a, u):
        return [d for d in writeback.drafts(self.store, a.get("status", ""))
                if not d["feature"] or query.allowed(self.store.node(d["feature"]))]

    def _get_graph(self, a, u):
        return self.view().graph(a.get("repo") or None)

    def _get_repos(self, a, u):
        return self.view().repos()

    def _get_expand(self, a, u):
        return self.view().expand(a["id"], a.get("repo") or None)

    def _get_me(self, a, u):
        return {"name": u["name"], "allow": u["allow"], "roles": u["roles"],
                "writeback": writeback.enabled(self.cfg), "built_at": self.store.get_meta("built_at")}

    # ---------------------------------------------------------------- writes
    def _post_feedback(self, a, u):
        if a.get("verdict") not in ("confirm", "reject") or not all(isinstance(a.get(k), str) and a[k] for k in ("src", "dst", "rel")):
            raise ValueError("need src, dst, rel and verdict confirm|reject")
        s, d = self.store.node(a["src"]), self.store.node(a["dst"])
        if not (query.allowed(s) and query.allowed(d)):
            raise KeyError("unknown node")
        mode = a.get("mode", "manual") if a.get("mode") in ("manual", "sample", "boundary") else "manual"
        link.record_feedback(self.store, a["src"], a["dst"], a["rel"], a["verdict"], u["name"],
                             str(a.get("note", ""))[:300], mode)
        cards.build_all(self.store)
        return {"ok": True}

    def _post_tune(self, a, u):
        return link.tune(self.store, float(a.get("target", 0.9)), int(a.get("min_reviews", 20)))

    def _post_drafts(self, a, u):
        if a.get("feature") and not a.get("kind"):
            if not query.allowed(self.store.node(a["feature"])):
                raise KeyError(a["feature"])
            return {"proposed": writeback.propose_feature(self.store, a["feature"], u["name"])}
        return {"proposed": [writeback.propose(self.store, a.get("kind", ""), a.get("payload") or {}, u["name"],
                                               a.get("feature", ""))]}

    def _post_drafts_decide(self, a, u):
        return writeback.decide(self.store, int(a["id"]), a.get("verdict", ""), u["name"], self.cfg)

    def _post_sync(self, a, u):
        if not self.jobs:
            raise ValueError("syncs need the central server (intelgraph central)")
        what = a.get("what", "poll")
        if what not in ("full", "poll", "repo"):
            raise ValueError("what: full, poll or repo")
        return {"queued": self.jobs.put((what, a.get("repo", "")) if what == "repo" else (what,))}

    def _post_traces(self, a, u):
        trace = a.get("trace")
        if not isinstance(trace, dict) or not isinstance(trace.get("pairs"), list) or not trace.get("repo"):
            raise ValueError("trace: the JSON written by `intelgraph trace`")
        if self.jobs:
            return {"queued": self.jobs.put(("trace", json.dumps(trace)))}
        from .calls import load_trace
        return load_trace(self.store, trace)


def openapi(base_url: str = "") -> dict:
    paths = {}
    for method, path, params, role, summary in ROUTES:
        op = {"summary": summary, "description": f"Requires the '{role}' role.", "operationId": (method.lower() + path.replace("/api", "").replace("/", "_")),
              "responses": {"200": {"description": "JSON"}, "401": {"description": "missing or bad token"},
                            "403": {"description": "role or access list"}, "404": {"description": "unknown id"}}}
        if method == "GET":
            op["parameters"] = [{"name": p.rstrip("?"), "in": "query", "required": not p.endswith("?"), "schema": {"type": "string"}}
                                for p in params]
        else:
            op["requestBody"] = {"required": True, "content": {"application/json": {"schema": {
                "type": "object", "properties": {p.split()[0].rstrip("?"): {} for p in params}}}}}
        paths.setdefault(path, {})[method.lower()] = op
    return {"openapi": "3.1.0", "info": {"title": "intelgraph", "version": "0.2.0",
                                         "description": "One graph over code, Jira, Confluence, PRs, CI and chat."},
            "servers": [{"url": base_url}] if base_url else [],
            "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
            "security": [{"bearer": []}], "paths": paths}
