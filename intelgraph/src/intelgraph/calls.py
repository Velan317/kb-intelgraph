"""Function calls, checked two independent ways.

1. Static: Jedi (type-aware name resolution) resolves every call site in every Python file. Each
   Graphify call link is scored against it; inferred calls Jedi confirms become EXTRACTED, and calls
   Graphify missed are added (evidence "jedi").
2. Runtime: `intelgraph trace -- pytest` records which functions actually call which while the
   tests run. Loading a trace confirms links, adds the ones static analysis can't see (dynamic
   dispatch, callbacks), and counts links between executed functions that never fired.
"""
import ast
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .store import Store

SKIP = {"venv", ".venv", "node_modules", "__pycache__", "build", "dist", "site-packages"}


def _functions(store: Store, repo: str) -> dict[str, list[tuple[int, str]]]:
    """path -> sorted [(def line, node id)] for the callable nodes of one repo."""
    out: dict[str, list] = {}
    for n in store.nodes(prefix=f"code:{repo}:"):
        a = n["attrs"]
        if n["kind"] == "function" and a.get("source_file") and a.get("line"):
            out.setdefault(a["source_file"], []).append((a["line"], n["id"]))
    for v in out.values():
        v.sort()
    return out


def _at(funcs: dict, path: str, line: int, span: int = 0) -> str | None:
    """The function defined at `line`, or (span > 0) the first one within `span` lines below it,
    which is where a decorated function's def sits."""
    for ln, nid in funcs.get(path, []):
        if ln == line or 0 < ln - line <= span:
            return nid
    return None


def _repo_roots(store: Store) -> list[tuple[Path, str]]:
    roots = [(Path(r["attrs"]["path"]).resolve(), r["label"]) for r in store.nodes(kind="repo") if r["attrs"].get("path")]
    return sorted(roots, key=lambda t: -len(str(t[0])))


def _locate(roots, funcs_by_repo, store, path: Path, line: int, span: int = 0) -> str | None:
    p = path.resolve()
    for root, repo in roots:
        if p.is_relative_to(root):
            if repo not in funcs_by_repo:
                funcs_by_repo[repo] = _functions(store, repo)
            return _at(funcs_by_repo[repo], p.relative_to(root).as_posix(), line, span)
    return None


def _sys_paths(store: Store, name: str) -> list[str]:
    """Source roots of the repos (or pinned snapshots) this repo imports from, so Jedi can follow
    calls across repos to the version actually used."""
    used = {e["dst"].split(":")[1] for e in store.db.execute(
        "SELECT DISTINCT dst FROM edges WHERE src LIKE ? AND dst LIKE 'module:%:%'", (f"code:{name}:%",))}
    out = []
    for r in store.nodes(kind="repo"):
        if r["label"] in used and r["attrs"].get("path"):
            p = Path(r["attrs"]["path"])
            out.append(str(p / "src" if (p / "src").is_dir() else p))
    return out


def run(store: Store, name: str, root: Path, fill: bool = True, sample: int = 10) -> dict:
    """Resolve every call site in repo `name` with Jedi and score Graphify's call links."""
    try:
        import jedi
    except ImportError:
        return {"skipped": "install the 'calls' extra (jedi) to check calls"}
    root = root.resolve()
    project = jedi.Project(root, added_sys_path=[str(root / "src")] * (root / "src").is_dir() + _sys_paths(store, name))
    roots = _repo_roots(store)
    funcs = {name: _functions(store, name)}
    truth, sites, unresolved = set(), 0, 0
    parent: dict[str, str] = {}
    resolved: dict[str, dict[str, str]] = {}  # caller -> called name -> where Jedi says it goes
    for path in list(funcs[name]):
        f = root / path
        if not f.is_file() or any(p in SKIP for p in Path(path).parts):
            continue
        src = f.read_text(errors="replace")
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        script = jedi.Script(code=src, path=f, project=project)

        def visit(node, caller, in_func):
            """A call belongs to the innermost function that has a node; nested functions remember
            their enclosing one, because Graphify credits nested calls to either."""
            nonlocal sites, unresolved
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    inner = _at(funcs[name], path, child.lineno)
                    if inner and caller and in_func:
                        parent[inner] = caller
                    visit(child, inner or caller, in_func or not isinstance(child, ast.ClassDef))
                    continue
                if isinstance(child, ast.Call) and caller:
                    fn = child.func
                    sites += 1
                    try:
                        defs = script.goto(fn.end_lineno, max(fn.end_col_offset - 1, 0), follow_imports=True)
                    except Exception:  # jedi raises assorted internal errors on odd code; count, don't crash
                        defs = []
                    hit = None
                    called = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
                    if defs and called:
                        d0 = defs[0]
                        resolved.setdefault(caller, {})[called] = f"{d0.module_name}.{d0.name}"
                    for d in defs:
                        if d.module_path and d.line and d.type in ("function", "class"):
                            hit = _locate(roots, funcs, store, Path(d.module_path), d.line)
                            if hit:
                                break
                    if hit:
                        truth.add((caller, hit))
                    elif not defs:
                        unresolved += 1
                visit(child, caller, in_func)
        visit(tree, None, False)
    graph = {(e["src"], e["dst"]): e for e in store.db.execute(
        "SELECT * FROM edges WHERE rel='calls' AND src LIKE ? AND evidence NOT IN ('jedi', 'runtime trace')",
        (f"code:{name}:%",))}
    family: dict[str, set] = {}  # a function, its enclosing functions and the functions nested in it
    for child, par in parent.items():
        chain = [child]
        while chain[-1] in parent:
            chain.append(parent[chain[-1]])
        for x in chain:
            family.setdefault(x, {x}).update(chain)

    def ok(pair) -> bool:
        a, b = pair
        return any((x, b) in truth for x in family.get(a, {a}))
    extracted = {k for k, e in graph.items() if e["prov"] == "EXTRACTED"}
    inferred = {k for k, e in graph.items() if e["prov"] == "INFERRED"}
    confirmed_inf = {k for k in inferred if ok(k)}

    def contradicted(pair) -> str:
        """Jedi resolved this caller's call of that name somewhere else (e.g. importlib's version(),
        not a method that happens to share the name)."""
        a, b = pair
        n = store.node(b)
        short = (n or {}).get("label", "").strip(".").removesuffix("()")
        for x in family.get(a, {a}):
            if short in resolved.get(x, {}):
                return resolved[x][short]
        return ""
    wrong = {k: w for k in extracted if not ok(k) and (w := contradicted(k))}
    found = {(a, b) for a, b in truth if any((x, b) in graph for x in family.get(a, {a}))}
    missed = truth - found
    if fill:
        for a, b in confirmed_inf:
            store.add_edge(a, b, "calls", "EXTRACTED", 1.0, f"confirmed by jedi (was inferred {graph[(a, b)]['conf']})")
        for a, b in missed:
            store.add_edge(a, b, "calls", evidence="jedi")
        for (a, b), where in wrong.items():
            store.db.execute("UPDATE edges SET prov='INFERRED', conf=0.3, evidence=? WHERE src=? AND dst=? AND rel='calls'",
                             (f"contradicted by jedi: the call resolves to {where}"[:300], a, b))
    out = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "call_sites": sites, "jedi_unresolved": unresolved, "jedi_links": len(truth),
        "graphify_extracted": len(extracted),
        "precision_extracted": round(sum(map(ok, extracted)) / len(extracted), 4) if extracted else None,
        "graphify_inferred": len(inferred), "inferred_confirmed": len(confirmed_inf),
        "recall": round(len(found) / len(truth), 4) if truth else None,
        "filled": len(missed) if fill else 0,
        "contradicted": len(wrong), "contradicted_sample": sorted(f"{a} -> {b} (really {w})" for (a, b), w in wrong.items())[:sample],
        "unconfirmed_sample": sorted(f"{a} -> {b}" for a, b in extracted if not ok((a, b)))[:sample],
        "note": "an unconfirmed link is not proven wrong: Jedi cannot follow every dynamic call",
    }
    store.set_meta(f"calls_audit:{name}", json.dumps(out))
    store.commit()
    return {k: v for k, v in out.items() if not k.endswith("_sample")}


# ------------------------------------------------------------------ runtime traces
def record(root: Path, out: Path, argv: list[str], packages: list[str] | None = None) -> int:
    """Run `argv` (e.g. pytest -q) in this process with a profiler that records caller -> callee
    pairs for functions defined under `root` (and in the named installed packages)."""
    import runpy
    import threading
    root_s = str(root.resolve()) + "/"
    pkgs = [f"/site-packages/{p}/" for p in packages or []]
    pairs: Counter = Counter()

    def where(code) -> str | None:
        fn = code.co_filename
        if fn.startswith(root_s) and "/site-packages/" not in fn and "/.venv/" not in fn:
            return fn[len(root_s):]
        for p in pkgs:
            if p in fn:
                return "pkg:" + fn.split("/site-packages/", 1)[1]
        return None

    def prof(frame, event, arg):
        if event != "call" or frame.f_back is None:
            return
        callee = where(frame.f_code)
        caller = where(frame.f_back.f_code) if callee else None
        if callee and caller:
            pairs[(caller, frame.f_back.f_code.co_firstlineno, callee, frame.f_code.co_firstlineno)] += 1
    sys.argv = argv
    threading.setprofile(prof)
    sys.setprofile(prof)
    code = 0
    try:
        if argv[0] in ("pytest", "py.test"):
            import pytest
            code = int(pytest.main(argv[1:]))
        else:
            runpy.run_path(argv[0], run_name="__main__")
    except SystemExit as e:
        code = int(e.code or 0)
    finally:
        sys.setprofile(None)
        threading.setprofile(None)
    out.write_text(json.dumps({"root": str(root.resolve()), "repo": root.resolve().name,
                               "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "pairs": [[a, la, b, lb, n] for (a, la, b, lb), n in pairs.items()]}))
    return code


def load_trace(store: Store, trace: dict, repo: str | None = None) -> dict:
    """Apply a trace to the graph. Returns what it confirmed, added and never saw."""
    repo = repo or trace["repo"]
    funcs = {repo: _functions(store, repo)}
    pkg_repos = [r["label"] for r in store.nodes(kind="repo")]
    imported = {e["dst"].split(":")[1] for e in store.db.execute(
        "SELECT DISTINCT dst FROM edges WHERE src LIKE ? AND dst LIKE 'module:%:%'", (f"code:{repo}:%",))}

    def node(path: str, line: int) -> str | None:
        if not path.startswith("pkg:"):
            return _at(funcs[repo], path, line, span=15)
        rel = path[4:]
        for r in sorted(pkg_repos, key=lambda x: (x not in imported, "@" not in x)):  # the version this repo imports
            if r not in funcs:
                funcs[r] = _functions(store, r)
            for p in funcs[r]:
                if p == rel or p.endswith("/" + rel):
                    hit = _at(funcs[r], p, line, span=15)
                    if hit:
                        return hit
        return None
    observed, unmapped = set(), 0
    for a, la, b, lb, _n in trace["pairs"]:
        x, y = node(a, la), node(b, lb)
        if x and y and x != y:
            observed.add((x, y))
        else:
            unmapped += 1
    existing = {(e["src"], e["dst"]): e["prov"] for e in store.db.execute(
        "SELECT src, dst, prov FROM edges WHERE rel='calls' AND src LIKE ?", (f"code:{repo}:%",))}
    promoted = added = confirmed = 0
    for a, b in observed:
        prov = existing.get((a, b))
        if prov == "EXTRACTED":
            confirmed += 1
        else:
            store.add_edge(a, b, "calls", "EXTRACTED", 1.0, "seen at runtime" if prov else "runtime trace")
            promoted += prov == "INFERRED"
            added += prov is None
    executed = {a for a, _ in observed} | {b for _, b in observed}
    between = {k for k in existing if k[0] in executed and k[1] in executed}
    out = {"at": trace.get("at", ""), "observed_links": len(observed), "unmapped_pairs": unmapped,
           "confirmed": confirmed, "promoted_from_inferred": promoted, "added": added,
           "executed_functions": len(executed), "graph_links_between_executed": len(between),
           "never_seen": len(between - observed),
           "note": "never_seen links joined functions that both ran but never called each other in the tests: "
                   "untested branches, or wrong links"}
    store.set_meta(f"trace:{repo}", json.dumps(out))
    store.commit()
    return out
