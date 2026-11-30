"""Map UI: an Obsidian-style graph of the store. `View` is the file-level map; the local server
here serves it on 127.0.0.1. The team server with tokens, webhooks and MCP is server.py.

The overview is file-level: every symbol-level edge is folded onto the files at both ends, with
the relation names, the number of underlying edges, and the weakest provenance kept, so nothing
shown is invented and nothing is dropped silently. A file can be expanded into its symbols.
"""
import json
import mimetypes
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import owners, query
from .code import is_test
from .store import Store

STATIC = Path(__file__).parent / "static"
ASSETS = {"/": "index.html", "/app.js": "app.js", "/app.css": "app.css", "/panel.js": "panel.js", "/force-graph.min.js": "force-graph.min.js"}
HIDDEN_RELS = {"contains", "member_of", "defined_in"}
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".go", ".rs", ".rb", ".cs", ".kt", ".scala", ".php",
            ".swift", ".c", ".cc", ".cpp", ".h", ".hpp", ".lua", ".sh", ".sql", ".tf", ".groovy"}


class View:
    """The file-level graph, built once from the store (call again after a rebuild)."""

    def __init__(self, store: Store):
        self.store = store
        rows = {r["id"]: r for r in (dict(x) for x in store.db.execute("SELECT id, kind, label, acl, attrs FROM nodes"))}
        for r in rows.values():
            r["attrs"] = json.loads(r["attrs"] or "{}")
        self.raw = rows
        defined = {e["src"]: e["dst"] for e in store.edges(rel="defined_in")}
        members = defaultdict(set)
        for e in store.edges(rel="member_of"):
            members[e["dst"]].add(e["src"])
        self.nodes: dict[str, dict] = {}
        self.adj: dict[str, dict[str, dict]] = defaultdict(dict)
        agg: dict[tuple[str, str], dict] = {}

        def disp(nid: str) -> str | None:
            n = rows.get(nid)
            if not n or not query.allowed(n):
                return None
            if nid.startswith("code:"):
                src = n["attrs"].get("source_file")
                return f"file:{n['attrs']['repo']}:{src}" if src else nid  # no file: a library name
            if nid.startswith("module:"):
                return disp(defined[nid]) if nid in defined else nid
            if nid.startswith("community:"):
                return None
            return nid

        self.within, self.unplaced = 0, 0

        def link(a: str | None, b: str | None, e: dict) -> None:
            if not a or not b:
                self.unplaced += 1
                return
            if a == b:  # both ends in one file: visible when the file is expanded
                self.within += 1
                return
            key = (a, b)
            cur = agg.setdefault(key, {"source": a, "target": b, "detail": {}, "count": 0, "evidence": ""})
            d = cur["detail"].setdefault(e["rel"], {"count": 0, "extracted": 0, "conf": 0.0})
            d["count"] += 1
            cur["count"] += 1
            if e["prov"] == "EXTRACTED":
                d["extracted"] += 1
            else:
                d["conf"] = max(d["conf"], e["conf"])  # strongest inferred support
            if e.get("evidence") and not cur["evidence"]:
                cur["evidence"] = e["evidence"]

        for e in (dict(r) for r in store.db.execute("SELECT * FROM edges")):
            if e["rel"] in HIDDEN_RELS:
                continue
            if e["dst"].startswith("community:"):  # feature -> cluster: point at the cluster's files
                for m in members[e["dst"]]:
                    link(disp(e["src"]), disp(m), e)
                continue
            link(disp(e["src"]), disp(e["dst"]), e)

        for (a, b) in list(agg):
            for nid in (a, b):
                self._add_node(nid)
        for r in rows.values():  # every visible repo, feature, file, issue and page, even unlinked
            if r["kind"] in ("repo", "feature", "file", "page", "commit", "deploy") or r["id"].startswith("jira:"):
                if query.allowed(r):
                    self._add_node(r["id"])
        for f in [n for n in self.nodes.values() if n["kind"] == "feature" and n.get("repo")]:
            link(f"repo:{f['repo']}", f["id"], {"rel": "has_feature", "prov": "EXTRACTED", "conf": 1.0})
        featured = {b for (a, b) in agg if a.startswith("feature:")}
        for n in list(self.nodes.values()):
            if n["kind"] in ("file", "doc", "test") and n["id"] not in featured and n.get("repo"):
                link(f"repo:{n['repo']}", n["id"], {"rel": "in_repo", "prov": "EXTRACTED", "conf": 1.0})
        self.synthetic = sum(1 for (a, b) in agg if a.startswith("repo:"))  # has_feature / in_repo: layout only
        self.links = []
        for l in agg.values():
            # A relation is EXTRACTED if any underlying edge was read from source; a link is drawn
            # dashed only when none of its relations has direct support.
            for d in l["detail"].values():
                d["prov"] = "EXTRACTED" if d["extracted"] else "INFERRED"
                d["conf"] = 1.0 if d["extracted"] else round(d["conf"], 2)
            l["rels"] = sorted(l["detail"])
            extracted = any(d["prov"] == "EXTRACTED" for d in l["detail"].values())
            l["prov"] = "EXTRACTED" if extracted else "INFERRED"
            l["conf"] = 1.0 if extracted else max(d["conf"] for d in l["detail"].values())
            l["cross"] = self.nodes[l["source"]].get("repo") != self.nodes[l["target"]].get("repo") \
                and bool(self.nodes[l["source"]].get("repo")) and bool(self.nodes[l["target"]].get("repo"))
            self.links.append(l)
            self.adj[l["source"]][l["target"]] = l
            self.adj[l["target"]][l["source"]] = l
        for nid, n in self.nodes.items():
            n["deg"] = len(self.adj[nid])

    def _add_node(self, nid: str) -> None:
        if nid in self.nodes or nid not in self.raw:
            return
        r = self.raw[nid]
        a, kind = r["attrs"], r["kind"]
        out = {"id": nid, "label": r["label"], "kind": kind}
        if nid.startswith("file:"):
            src = a.get("source_file", "")
            out["kind"] = "test" if is_test(src) else ("file" if Path(src).suffix in CODE_EXT else "doc")
            out["label"] = Path(src).name
            out["path"] = src
            out["repo"] = a.get("repo")
            out["symbols"] = 0
        elif nid.startswith("feature:"):
            out["draft"] = bool(a.get("draft"))
            out["repo"] = nid.split(":")[2] if nid.startswith("feature:code:") else None
            out["label"] = r["label"].split(": ", 1)[-1] if out["repo"] else r["label"]
        elif nid.startswith("jira:"):
            out["kind"] = "jira"
            out["issuetype"] = kind
            out["stub"] = bool(a.get("stub"))
            out["label"] = a.get("key", r["label"]) if a.get("stub") else f"{a.get('key', '')} {r['label']}"
            out["status"] = a.get("status", "")
        elif nid.startswith("conf:"):
            out["stub"] = bool(a.get("stub"))
        elif nid.startswith("git:"):
            out["repo"] = a.get("repo")
        elif nid.startswith("module:") or (nid.startswith("code:") and not a.get("source_file")):
            out["kind"] = "library"
            out["repo"] = a.get("repo")
        elif r["kind"] == "deploy":
            out["repo"] = a.get("repo") or None
            out["dbx"] = a.get("dbx", "")
            out["status"] = a.get("state", "")
        elif r["kind"] in ("pr", "review", "build", "change", "message"):
            out["repo"] = a.get("repo")
            out["status"] = a.get("state") or a.get("result") or a.get("status") or ""
        elif nid.startswith("repo:"):
            out["repo"] = r["label"]
            out["pinned"] = bool(a.get("pinned"))
            out["head"] = a.get("head", "")[:12]
            out["built_at"] = a.get("built_at", "")
        self.nodes[nid] = out

    # ---------------------------------------------------------------- API
    def graph(self) -> dict:
        counts = defaultdict(int)
        for n in self.nodes.values():
            counts[n["kind"]] += 1
        sym = defaultdict(int)
        for r in self.raw.values():
            if r["id"].startswith("code:") and r["attrs"].get("source_file"):
                sym[f"file:{r['attrs']['repo']}:{r['attrs']['source_file']}"] += 1
        nodes = [dict(n, symbols=sym.get(n["id"], 0)) if n["kind"] in ("file", "doc", "test") else n
                 for n in self.nodes.values()]
        return {"nodes": nodes, "links": self.links, "counts": counts,
                "built_at": self.store.get_meta("built_at"), "notes": json.loads(self.store.get_meta("notes", "[]")),
                "edges_underlying": sum(l["count"] for l in self.links) - self.synthetic,
                "edges_within_file": self.within, "edges_unplaced": self.unplaced}

    def node(self, nid: str) -> dict:
        n = self.nodes.get(nid)
        raw = self.raw.get(nid)
        if not n or not raw or not query.allowed(raw):
            raise KeyError(nid)
        groups = defaultdict(list)
        for other, l in sorted(self.adj[nid].items(), key=lambda kv: -kv[1]["count"]):
            out = l["source"] == nid
            for rel, d in l["detail"].items():
                groups[("→ " if out else "← ") + rel].append(
                    {"id": other, "label": self.nodes[other]["label"], "kind": self.nodes[other]["kind"],
                     "count": d["count"], "prov": d["prov"], "conf": d["conf"]})
        info = {"node": n, "attrs": {k: v for k, v in raw["attrs"].items() if k not in ("stub",)},
                "neighbours": {k: v for k, v in sorted(groups.items())}}
        if nid.startswith("feature:"):
            info["card"] = self.store.card(nid) or ""
            review = []
            for e in self.store.edges(src=nid):
                if e["prov"] == "INFERRED" or e["evidence"].startswith("confirmed by"):
                    dst = self.raw.get(e["dst"])
                    review.append({"src": nid, "dst": e["dst"], "rel": e["rel"], "conf": e["conf"],
                                   "prov": e["prov"], "evidence": e["evidence"],
                                   "label": dst["label"] if dst else e["dst"]})
            rejected = [dict(f) for f in self.store.feedback() if f["src"] == nid and f["verdict"] == "reject"]
            info["review"] = review
            info["rejected"] = rejected
        if nid.startswith("file:"):
            info["symbols"] = [
                {"id": c["dst"], "label": self.raw[c["dst"]]["label"], "kind": self.raw[c["dst"]]["kind"],
                 "line": self.raw[c["dst"]]["attrs"].get("line", 0)}
                for c in self.store.edges(src=nid, rel="contains") if c["dst"] in self.raw]
            info["symbols"].sort(key=lambda s: s["line"])
        if nid.startswith(("jira:", "conf:")):
            info["text"] = (self.store.node(nid) or {}).get("text", "")[:1500]
        return info

    def expand(self, file_id: str) -> dict:
        """A file's symbols and the edges between them and to other files' symbols' files."""
        if file_id not in self.nodes:
            raise KeyError(file_id)
        syms = [c["dst"] for c in self.store.edges(src=file_id, rel="contains") if c["dst"] in self.raw]
        own = set(syms)
        nodes = [{"id": s, "label": self.raw[s]["label"],
                  "kind": "note" if self.raw[s]["kind"] == "rationale" else "symbol", "symkind": self.raw[s]["kind"],
                  "parent": file_id, "line": self.raw[s]["attrs"].get("line", 0),
                  **owners.people(self.raw[s]["attrs"])} for s in syms]
        links, seen = [], set()
        for s in syms:
            links.append({"source": file_id, "target": s, "rels": ["contains"], "count": 1, "prov": "EXTRACTED", "conf": 1.0,
                          "detail": {"contains": {"count": 1, "prov": "EXTRACTED", "conf": 1.0}}})
            for e in self.store.edges(src=s):
                if e["rel"] in HIDDEN_RELS:
                    continue
                dst = e["dst"] if e["dst"] in own else self._file_of(e["dst"])
                if dst and dst != s and (s, dst, e["rel"]) not in seen and dst in (own | set(self.nodes)):
                    seen.add((s, dst, e["rel"]))
                    links.append({"source": s, "target": dst, "rels": [e["rel"]], "count": 1, "prov": e["prov"], "conf": e["conf"],
                                  "detail": {e["rel"]: {"count": 1, "prov": e["prov"], "conf": e["conf"]}}})
        return {"nodes": nodes, "links": links}

    def _file_of(self, nid: str) -> str | None:
        r = self.raw.get(nid)
        if r and nid.startswith("code:") and r["attrs"].get("source_file"):
            return f"file:{r['attrs']['repo']}:{r['attrs']['source_file']}"
        return None

    def impact(self, nid: str) -> dict:
        """Display nodes affected by a change to a file, symbol or feature."""
        if nid.startswith("file:"):
            starts = [c["dst"] for c in self.store.edges(src=nid, rel="contains")]
        elif nid.startswith("feature:"):
            starts = sorted(query.footprint(self.store, nid))
        else:
            starts = [nid]
        r = query.impact(self.store, starts)
        files = [f for f in r["file_ids"] if f in self.nodes and f != nid]
        return {"files": files, "features": [f for f in r["features"] if f != nid],
                "repos": r["repos"], "dependents": r["dependents"]}

    def path(self, a: str, b: str) -> list[str]:
        prev, q = {a: None}, deque([a])
        while q:
            cur = q.popleft()
            if cur == b:
                break
            for nxt in self.adj[cur]:
                if nxt not in prev:
                    prev[nxt] = cur
                    q.append(nxt)
        if b not in prev:
            return []
        out = [b]
        while prev[out[-1]] is not None:
            out.append(prev[out[-1]])
        return out[::-1]

    def search(self, text: str) -> list[dict]:
        out, seen = [], set()
        t = text.lower()
        for n in self.nodes.values():  # exact label hits first
            if t and t in n["label"].lower():
                out.append({"id": n["id"], "label": n["label"], "kind": n["kind"], "via": "", "repo": n.get("repo")})
                seen.add(n["id"])
        for r in self.store.search(text, limit=60):
            d = self._file_of(r["id"]) or (r["id"] if r["id"] in self.nodes else None)
            if d and d not in seen and query.allowed(r):
                seen.add(d)
                out.append({"id": d, "label": self.nodes[d]["label"], "kind": self.nodes[d]["kind"],
                            "via": r["label"] if d != r["id"] else "", "repo": self.nodes[d].get("repo")})
        return out[:25]


def make_handler(app):
    """Local map server (127.0.0.1 only): static files plus the shared API, as the local user."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; img-src 'self' data:")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, data) -> None:
            self._send(code, json.dumps(data, default=str).encode(), "application/json")

        def _local(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")  # blocks DNS-rebinding reads of the graph

        def _call(self, method: str, path: str, args: dict) -> None:
            try:
                self._json(200, app.call(method, path, args, None))
            except LookupError as e:  # KeyError is a LookupError: unknown id or route
                self._json(404, {"error": f"unknown {e}"})
            except PermissionError as e:
                self._json(403, {"error": str(e)})
            except (ValueError, TypeError) as e:
                self._json(400, {"error": str(e)})

        def do_POST(self):
            # The custom header forces a CORS preflight, which this server never answers, so other
            # sites cannot post here; Origin, when sent, must be this page.
            origin = self.headers.get("Origin", "")
            if (not self._local() or self.headers.get("X-Intelgraph") != "1"
                    or (origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost"))):
                return self._send(403, b"forbidden", "text/plain")
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= 65536:
                return self._send(400, b"bad request", "text/plain")
            try:
                body = json.loads(self.rfile.read(size))
            except json.JSONDecodeError:
                return self._json(400, {"error": "body must be JSON"})
            if not isinstance(body, dict):
                return self._json(400, {"error": "body must be a JSON object"})
            self._call("POST", urlparse(self.path).path, body)

        def do_GET(self):
            if not self._local():
                return self._send(403, b"forbidden host", "text/plain")
            url = urlparse(self.path)
            if url.path in ASSETS:
                f = STATIC / ASSETS[url.path]
                ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
                return self._send(200, f.read_bytes(), ctype + ("; charset=utf-8" if "text" in ctype or "javascript" in ctype else ""))
            self._call("GET", url.path, {k: v[0] for k, v in parse_qs(url.query).items()})

    return Handler


def serve(db: Path, port: int = 8740, open_browser: bool = True) -> None:
    from .api import App
    app = App(db)
    # ponytail: one thread for the local map; the central server (intelgraph central) is the multi-user one.
    httpd = HTTPServer(("127.0.0.1", port), make_handler(app))
    url = f"http://127.0.0.1:{port}/"
    v = app.view()
    print(f"intelgraph map: {url}  ({len(v.nodes)} nodes, {len(v.links)} links)  Ctrl+C to stop")
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        app.close()
