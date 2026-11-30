"""Remote repos: map a GitHub repo through the API, with no clone and nothing written to disk.

For repos you may only read where they live. File contents are fetched into memory, parsed and
dropped; the graph keeps names, lines and links, never the source. `source` fetches lines from
GitHub on demand at the commit that was mapped.

Covers Python and JavaScript/TypeScript:
  - one file:<repo>:<path> and a file-level code:<repo>:<path> node per source file
  - functions, classes, methods, components, types as code:<repo>:<path>::<name>
  - imports between files (Python packages and relative imports; tsconfig `paths` aliases such as @/*),
    and Python imports of other repos as shared module:<pkg> nodes, like the local Graphify path
  - `uses` links from a file to the exact symbols it imports; Python `calls` to the repo's own functions
  - who wrote and last changed each file, function and class (GitHub blame)
  - one community per folder, commits with the files they touched, contributors per file

ponytail: symbols and imports come from regexes over comment-stripped source (same readers as
imports.py), not the TypeScript compiler; nested functions and re-export chains are not followed.
Python uses the ast module; calls are resolved by name only (no type inference, unlike the local Jedi check).
"""
import ast
import base64
import json
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath

from . import github, gitlog, owners
from .code import is_test, module_key
from .imports import JS_COMMENT, JS_EXT, SKIP, js_targets
from .net import get_json
from .store import Store

EVIDENCE = "import parser"
SYMBOL = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:declare\s+)?(?:async\s+)?"
    r"(function\*?|const|let|var|class|abstract\s+class|interface|type|enum)\s+([A-Za-z_$][\w$]*)(.*)$", re.M)
NAMED = re.compile(r"""\bimport\s+(?:type\s+)?([\w$]+)?\s*,?\s*(?:\{([^}]*)\})?\s*from\s*['"]([^'"\n]+)['"]""")
DEFAULT_EXPORT = re.compile(r"^export\s+default\s+(?:function\s+|class\s+)?([A-Za-z_$][\w$]*)", re.M)
MAX_FILE = 400_000


def _api(path: str, params: dict | None = None):
    return get_json(f"{github._api()}/repos/{path}", params, github._headers())


def fetch(full_name: str, branch: str = "main", max_commits: int = 100) -> dict:
    """Everything the map needs, in memory: the tree at HEAD, code file contents, recent commits."""
    head = _api(f"{full_name}/commits/{branch}")["sha"]
    tree = _api(f"{full_name}/git/trees/{head}", {"recursive": "1"})
    blobs = [t for t in tree["tree"] if t["type"] == "blob" and t.get("size", 0) <= MAX_FILE
             and not any(p in SKIP or p.startswith(".") for p in PurePosixPath(t["path"]).parts)]
    code = [t for t in blobs if t["path"].endswith(JS_EXT + (".py",))]
    extra = [t for t in blobs if t["path"] in ("tsconfig.json", "tsconfig.app.json", "package.json")
             or t["path"].endswith("CODEOWNERS")]

    def text(t):
        b = _api(f"{full_name}/git/blobs/{t['sha']}")
        return t["path"], base64.b64decode(b["content"]).decode("utf-8", "replace")

    def commit(c):
        d = _api(f"{full_name}/commits/{c['sha']}")
        msg = d["commit"]["message"].split("\n", 1)
        return {"sha": d["sha"], "author": (d.get("author") or {}).get("login") or d["commit"]["author"]["name"],
                "date": d["commit"]["author"]["date"], "subject": msg[0].strip(),
                "body": msg[1].strip() if len(msg) > 1 else "", "refs": "",
                "files": [f["filename"] for f in d.get("files", [])]}
    listed = github._pages(f"{github._api()}/repos/{full_name}/commits", {"sha": head}, cap=max_commits)
    with ThreadPoolExecutor(8) as pool:  # ponytail: one pass, ~1 call per file and commit; fine to a few thousand
        files = dict(pool.map(text, code + extra))
        commits = list(pool.map(commit, listed))
    return {"full_name": full_name, "branch": branch, "head": head, "truncated": tree.get("truncated", False),
            "files": files, "code": [t["path"] for t in code], "commits": commits}


def _aliases(files: dict) -> list[tuple[str, str]]:
    """tsconfig `paths` as (prefix, folder): {"@/*": ["./src/*"]} -> ("@/", "src/")."""
    out = []
    for name in ("tsconfig.json", "tsconfig.app.json"):
        raw = re.sub(r'(?<!:)//[^\n]*|/\*.*?\*/', "", files.get(name, ""), flags=re.S)
        try:
            paths = (json.loads(re.sub(r",\s*([}\]])", r"\1", raw) or "{}").get("compilerOptions") or {}).get("paths") or {}
        except ValueError:
            continue
        for k, v in paths.items():
            if k.endswith("/*") and v:
                out.append((k[:-1], v[0].removeprefix("./").removesuffix("*")))
    return sorted(set(out), key=lambda kv: -len(kv[0]))


def _resolve(text: str, aliases) -> str:
    """Rewrite alias imports to relative-from-root specs js_targets understands ("@/x" -> "/src/x")."""
    for pre, folder in aliases:
        text = re.sub(rf"""(['"]){re.escape(pre)}""", rf"\g<1>/{folder}", text)
    return text


def symbols(text: str) -> list[tuple[str, str, int]]:
    """(name, kind, line) for each top-level declaration."""
    clean = JS_COMMENT.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    out = []
    for m in SYMBOL.finditer(clean):
        decl, name, rest = m.group(1), m.group(2), m.group(3)
        callable_ = decl.startswith("function") or (
            decl in ("const", "let", "var") and re.search(r"=>|\bfunction\b|forwardRef|memo\(|React\.FC|: FC", rest))
        out.append((name, "function" if callable_ else "symbol", clean.count("\n", 0, m.start()) + 1))
    return out


def py_symbols(text: str) -> list[tuple[str, str, int, int]]:
    """(name, kind, line, end_line): top-level functions and classes, and methods as Class.method."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append((node.name, "function", node.lineno, node.end_lineno or 0))
        elif isinstance(node, ast.ClassDef):
            out.append((node.name, "symbol", node.lineno, node.end_lineno or 0))
            out += [(f"{node.name}.{m.name}", "function", m.lineno, m.end_lineno or 0) for m in node.body
                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return out


def _py_module(mod: str, own: set[str]) -> str:
    for root in ("", "src/"):
        for cand in (f"{root}{mod.replace('.', '/')}.py", f"{root}{mod.replace('.', '/')}/__init__.py"):
            if cand in own:
                return cand
    return ""


def _python(store: Store, name: str, files: dict, paths: list[str], syms: dict) -> dict:
    """Imports, symbol uses and calls for the Python files of a remote repo."""
    own, n = set(paths), {"imports": 0, "uses": 0, "calls": 0, "external": 0, "errors": 0}

    def edge(a, b, rel):
        store.add_edge(a, b, rel, evidence="python ast")
        n["uses" if rel == "uses" else "calls" if rel == "calls" else "imports"] += 1
    for path in paths:
        try:
            tree = ast.parse(files[path])
        except (SyntaxError, ValueError):
            n["errors"] += 1
            continue
        me, pkg = f"code:{name}:{path}", path.rsplit("/", 1)[0].replace("/", ".") if "/" in path else ""
        bound: dict[str, str] = {}  # local name -> symbol id or file-level node id
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    hit = _py_module(a.name, own)
                    if hit:
                        edge(me, f"code:{name}:{hit}", "imports")
                        bound[(a.asname or a.name).split(".")[0]] = f"code:{name}:{hit}"
                    else:
                        _external(store, me, a.name, "imports")
                        n["external"] += 1
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                if node.level:
                    parts = pkg.split(".") if pkg else []
                    parts = parts[:len(parts) - (node.level - 1)] if node.level > 1 else parts
                    base = ".".join(p for p in parts + ([node.module] if node.module else []) if p)
                    if parts and parts[0] == "src":
                        base = base.removeprefix("src.")
                target = _py_module(base, own) if base else ""
                for a in node.names:
                    sub = _py_module(f"{base}.{a.name}" if base else a.name, own)
                    if sub:  # `from pkg import module` (which also runs pkg/__init__.py)
                        edge(me, f"code:{name}:{sub}", "imports_from")
                        if target and target != sub and target != path:
                            edge(me, f"code:{name}:{target}", "imports_from")
                        bound[a.asname or a.name] = f"code:{name}:{sub}"
                    elif target:
                        edge(me, f"code:{name}:{target}", "imports_from")
                        if sid := syms.get(target, {}).get(a.name):
                            edge(me, sid, "uses")
                            bound[a.asname or a.name] = sid
                    elif not node.level:
                        _external(store, me, base, "imports_from")
                        n["external"] += 1
        local = syms.get(path, {})
        defs = [(x, None) for x in tree.body if isinstance(x, (ast.FunctionDef, ast.AsyncFunctionDef))]
        defs += [(m, c.name) for c in tree.body if isinstance(c, ast.ClassDef) for m in c.body
                 if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for fn, cls in defs:
            caller = local.get(f"{cls}.{fn.name}" if cls else fn.name)
            if not caller:
                continue
            for c in ast.walk(fn):
                if not isinstance(c, ast.Call):
                    continue
                f, dst = c.func, None
                if isinstance(f, ast.Name):
                    dst = local.get(f.id) or (bound.get(f.id) if "::" in bound.get(f.id, "") else None)
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in ("self", "cls") and cls:
                    dst = local.get(f"{cls}.{f.attr}")
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in bound:
                    mod_file = bound[f.value.id].split(":", 2)[2]
                    dst = syms.get(mod_file, {}).get(f.attr)
                if dst and dst != caller:
                    edge(caller, dst, "calls")
    return n


def _external(store: Store, src: str, module: str, rel: str) -> None:
    """An import of another package: the shared module:<key> node another loaded repo may define."""
    key = module.replace(".", "_")
    store.add_node(f"module:{key}", "module", key, stub=True)
    store.add_edge(src, f"module:{key}", rel)


def load(store: Store, data: dict, name: str, projects: set[str], providers: dict | None = None) -> dict:
    keep = store.incoming(f"code:{name}:", f"file:{name}:", f"git:{name}:",
                          own=(f"community:{name}:", "module:", "feature:"))
    for prefix in ("code", "file", "community", "git"):
        store.clear(f"{prefix}:{name}:")
    acl = f"code:{name}"
    full = data["full_name"]
    store.add_node(f"repo:{name}", "repo", name, acl=acl, remote=full, branch=data["branch"], head=data["head"],
                   url=f"https://github.com/{full}")
    files, own = data["files"], set(data["code"])
    aliases = _aliases(files)
    syms: dict[str, dict[str, str]] = {}
    folders: dict[str, list[str]] = {}
    for path in data["code"]:
        fid, cid = f"file:{name}:{path}", f"code:{name}:{path}"
        store.add_node(fid, "file", path, text=path, acl=acl, repo=name, source_file=path)
        store.add_node(cid, "symbol", PurePosixPath(path).name, text=path, acl=acl, repo=name, source_file=path, line=1)
        store.add_edge(fid, cid, "contains")
        syms[path] = {}
        found = py_symbols(files[path]) if path.endswith(".py") else [(n, k, ln, 0) for n, k, ln in symbols(files[path])]
        if path.endswith(".py") and (key := module_key(path)):  # so other repos' imports of it land here
            for mod in (f"module:{name}:{key}", f"module:{key}"):
                store.add_node(mod, "module", key, stub=True)
                store.add_edge(mod, fid, "defined_in")
        for sym, kind, line, end in found:
            sid = f"code:{name}:{path}::{sym}"
            store.add_node(sid, kind, sym, text=sym, acl=acl, repo=name, source_file=path, line=line,
                           **({"end_line": end} if end else {}))
            store.add_edge(fid, sid, "contains")
            store.add_edge(cid, sid, "contains")
            syms[path][sym] = sid
        if m := DEFAULT_EXPORT.search(files[path]):
            syms[path].setdefault("default", syms[path].get(m.group(1), cid))
        folders.setdefault(str(PurePosixPath(path).parent), []).append(path)

    def files_of(repo):
        return {n["id"].split(":", 2)[2] for n in store.nodes(prefix=f"file:{repo}:")}
    links = uses = 0
    py = _python(store, name, files, [p for p in data["code"] if p.endswith(".py")], syms)
    for path in [p for p in data["code"] if p.endswith(JS_EXT)]:
        text = _resolve(JS_COMMENT.sub("", files[path]), aliases)
        # js_targets resolves "./x" against the importing file; a "/src/x" alias spec is rooted at the repo
        rooted = re.sub(r"""(['"])/""", lambda m: m.group(1) + "./" + "../" * len(PurePosixPath(path).parts[:-1]), text)
        for repo, group in js_targets(path, rooted, own, providers or {}, files_of):
            for dst in group:
                store.add_edge(f"code:{name}:{path}", f"code:{repo or name}:{dst}", "imports_from", evidence=EVIDENCE)
                links += 1
        for default, named, spec in NAMED.findall(rooted):
            hits = [g for r, grp in js_targets(path, f"import '{spec}'", own, {}, files_of) if not r for g in grp]
            if not hits:
                continue
            target = syms.get(hits[0], {})
            wanted = [n.split(" as ")[0].replace("type ", "").strip() for n in named.split(",")] if named else []
            for sid in [target.get(w) for w in wanted] + ([target.get("default")] if default else []):
                if sid:
                    store.add_edge(f"code:{name}:{path}", sid, "uses", evidence=EVIDENCE)
                    uses += 1
    for folder, paths in folders.items():
        com = f"community:{name}:{folder}"
        counts = Counter({p: len(syms[p]) for p in paths})
        store.add_node(com, "community", "/".join(PurePosixPath(folder).parts[-2:]) or name, acl=acl, repo=name,
                       size=len(paths) + sum(counts.values()), main_file=counts.most_common(1)[0][0],
                       functions=sum(1 for p in paths if not is_test(p) for s in syms[p].values()
                                     if (store.node(s) or {}).get("kind") == "function"),
                       test_only=all(is_test(p) for p in paths))
        for p in paths:
            store.add_edge(f"code:{name}:{p}", com, "member_of")
            for sid in set(syms[p].values()):
                store.add_edge(sid, com, "member_of")
    gitlog.load(store, data["commits"], name, projects)
    owner_text = next((v for k, v in files.items() if k.endswith("CODEOWNERS")), "")
    store.restore(keep)
    store.commit()
    return {"files": len(own), "symbols": sum(len(set(v.values())) for v in syms.values()),
            "import_links": links + py["imports"], "symbol_links": uses + py["uses"], "call_links": py["calls"],
            "external_imports": py["external"], "python_parse_errors": py["errors"], "folders": len(folders), "commits": len(data["commits"]),
            "aliases": [f"{a}* -> {b}*" for a, b in aliases], "tree_truncated": data["truncated"],
            "owners": owners.load(store, None, name, codeowners=owner_text)}


def source(repo_node: dict, path: str, start: int, context: int) -> str:
    a = repo_node["attrs"]
    b = _api(f"{a['remote']}/contents/{path}", {"ref": a["head"]})
    lines = base64.b64decode(b["content"]).decode("utf-8", "replace").splitlines()
    body = lines[start:start + context]
    return "\n".join(f"{start + i + 1:>5} {line}" for i, line in enumerate(body))


def build(store: Store, name: str, full_name: str, branch: str, projects: set[str], providers: dict | None = None,
          prs: bool = True) -> dict:
    data = fetch(full_name, branch)
    report = load(store, data, name, projects, providers)
    report["authors"] = owners.blame_repo(store, name, lambda p: owners.blame_github(full_name, data["head"], p), data["code"])
    if prs:
        report["prs"] = github.load(store, github.fetch(full_name, limit=50), name, projects)
    return report
