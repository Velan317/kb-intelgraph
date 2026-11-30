"""Independent accuracy audit: re-derive every file -> file import inside each repo with a second
parser (Python's own ast; the JS/TS and Go readers in imports.py) and score Graphify against it.

Every file, not a hand-picked sample. Imports are the backbone of impact; calls are scored by
calls.py (Jedi) and runtime traces, inferred links by reviewer verdicts and the gold set.
"""
import ast
import json
from pathlib import Path

from .store import Store

IMPORT_RELS = {"imports", "imports_from"}


def _module_file(bases: list[Path], dotted: str) -> Path | None:
    for base in bases:
        p = base.joinpath(*dotted.split("."))
        for cand in (p.with_suffix(".py"), p / "__init__.py"):
            if cand.is_file():
                return cand
    return None


def _imports(root: Path, f: Path) -> set[Path]:
    """Files inside `root` that `f` imports, resolved the way Python would from the repo root or src/."""
    bases = [root / "src", root] if (root / "src").is_dir() else [root]
    try:
        tree = ast.parse(f.read_bytes())
    except (SyntaxError, ValueError):
        return set()
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if t := _module_file(bases, a.name):
                    out.add(t)
        elif isinstance(node, ast.ImportFrom):
            if node.level:  # relative: from the file's package, up level-1 dirs
                pkg = f.parent
                for _ in range(node.level - 1):
                    pkg = pkg.parent
                mod_bases, dotted = [pkg], node.module or ""
            else:
                mod_bases, dotted = bases, node.module or ""
            target = _module_file(mod_bases, dotted) if dotted else (
                mod_bases[0] / "__init__.py" if node.level and (mod_bases[0] / "__init__.py").is_file() else None)
            if target:
                out.add(target)
            for a in node.names:  # `from pkg import sub` imports the submodule file
                sub = f"{dotted}.{a.name}" if dotted else a.name
                if t := _module_file(mod_bases, sub):
                    out.add(t)
    out.discard(f)
    return out


SKIP = {"venv", "node_modules", "__pycache__", "build", "dist", "vendor"}
AST_EVIDENCE = "import parser"
FILL_EVIDENCE = {AST_EVIDENCE, "python ast"}  # "python ast": graphs built before JS/Go support
LANGS = {"python": (".py",), "javascript": (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"), "go": (".go",)}


def _ast(root: Path, keep: set[str]) -> tuple[set, set]:
    """(imports, re-exported imports) between repo-relative paths in `keep`, from Python's parser."""
    truth, reexport = set(), set()
    for f in root.rglob("*.py"):
        rel = f.relative_to(root)
        if rel.as_posix() not in keep or any(p.startswith(".") or p in SKIP for p in rel.parts):
            continue
        for t in _imports(root, f):
            tp = t.relative_to(root).as_posix()
            if tp in keep:
                truth.add((rel.as_posix(), tp))
            if t.name == "__init__.py":  # `from pkg import x` may be drawn straight to where pkg re-exports x from
                reexport |= {(rel.as_posix(), r.relative_to(root).as_posix()) for r in _imports(root, t)}
    return truth, reexport - truth


def _graphify_pairs(store: Store, name: str) -> set:
    """File -> file imports inside repo `name` as Graphify extracted them (our fill-ins excluded)."""
    files = {}
    for e in store.edges(rel="defined_in"):
        files[e["src"]] = e["dst"]
    pairs = set()
    for rel in IMPORT_RELS:
        for e in store.edges(rel=rel):
            if e["evidence"] in FILL_EVIDENCE or not e["src"].startswith(f"code:{name}:"):
                continue
            a, b = store.node(e["src"]), store.node(e["dst"]) if not e["dst"].startswith("module:") else None
            pa = (a or {}).get("attrs", {}).get("source_file")
            if b:
                pb = b["attrs"].get("source_file") if b["attrs"].get("repo") == name else None
            else:
                fb = files.get(e["dst"], "")
                pb = fb.split(":", 2)[2] if fb.startswith(f"file:{name}:") else None
            if pa and pb and pa != pb:
                pairs.add((pa, pb))
    return pairs


def _file_nodes(store: Store, name: str) -> dict[str, str]:
    """Repo-relative path -> the Graphify node for the file itself (labelled with the file name, or with
    enough of its path to tell same-named files apart, e.g. gates/__init__.py)."""
    return {n["attrs"]["source_file"]: n["id"] for n in store.nodes(prefix=f"code:{name}:")
            if n["attrs"].get("source_file") and ("/" + n["attrs"]["source_file"]).endswith("/" + n["label"])}


def fill(store: Store, name: str, root: Path) -> int:
    """Add the Python imports Graphify missed (mostly imports inside functions, `from pkg import submodule`)."""
    nodes = _file_nodes(store, name)
    truth, _ = _ast(root, {n["id"].split(":", 2)[2] for n in store.nodes(prefix=f"file:{name}:")})
    have = _graphify_pairs(store, name)
    added = 0
    for a, b in truth - have - {(y, x) for x, y in have}:
        if a not in nodes or b not in nodes:
            continue
        store.add_edge(nodes[a], nodes[b], "imports_from", evidence=AST_EVIDENCE)
        added += 1
    return added


def _lang(path: str) -> str | None:
    return next((lang for lang, ext in LANGS.items() if path.endswith(ext)), None)


def _filled(store: Store, name: str) -> set:
    out = set()
    for e in store.edges(rel="imports_from"):
        if e["evidence"] in FILL_EVIDENCE and e["src"].startswith(f"code:{name}:"):
            a, b = store.node(e["src"]), store.node(e["dst"])
            if a and b and b["attrs"].get("repo") == name:
                out.add((a["attrs"]["source_file"], b["attrs"]["source_file"]))
    return out


def run(store: Store, sample: int = 10) -> dict:
    """Score Graphify's import links against the second parser, per language, every file."""
    from . import imports
    zero = {"graph": 0, "truth": 0, "correct": 0, "found": 0, "via": 0, "still": 0, "filled": 0, "on_disk": 0, "in_graph": 0}
    tot = {lang: dict(zero) for lang in LANGS}
    wrong, missed = [], []
    providers = {}
    for k, v in json.loads(store.get_meta("providers", "{}") or "{}").items():
        providers[k if ":" in k else f"py:{k}"] = v["repo"]
    for repo in store.nodes(kind="repo"):
        name, root = repo["label"], Path(repo["attrs"].get("path") or "/nonexistent")
        if not repo["attrs"].get("path") or not root.is_dir():  # remote repos have no checkout
            continue
        nodes = {n["id"].split(":", 2)[2] for n in store.nodes(prefix=f"file:{name}:")}
        for f in root.rglob("*"):
            rel = f.relative_to(root)
            lang = _lang(f.name)
            if lang and f.is_file() and not any(p.startswith(".") or p in SKIP for p in rel.parts):
                tot[lang]["on_disk"] += 1
                tot[lang]["in_graph"] += rel.as_posix() in nodes
        py, via = _ast(root, nodes)
        groups = [(a, frozenset([b])) for a, b in py]
        groups += [(a, g) for a, r, g in imports.truth(store, name, root, providers) if not r]
        graph = _graphify_pairs(store, name)
        filled = _filled(store, name)
        by_src: dict[str, list[frozenset]] = {}
        for a, g in groups:
            by_src.setdefault(a, []).append(g)
        for a, b in graph:
            lang = _lang(a)
            if not lang:
                continue
            t = tot[lang]
            t["graph"] += 1
            ok = any(b in g for g in by_src.get(a, [])) or any(a in g for g in by_src.get(b, [])) or (a, b) in via
            t["correct"] += ok
            t["via"] += (a, b) in via and not any(b in g for g in by_src.get(a, []))
            if not ok:
                wrong.append(f"{name}: {a} -> {b}")
        for a, g in groups:
            lang = _lang(a)
            if not lang:
                continue
            t = tot[lang]
            t["truth"] += 1
            hit = any((a, x) in graph or (x, a) in graph for x in g)
            t["found"] += hit
            if not hit:
                missed.append(f"{name}: {a} -> {sorted(g)[0]}{' (+%d)' % (len(g) - 1) if len(g) > 1 else ''}")
                if any((a, x) in filled for x in g):
                    t["filled"] += 1
                else:
                    t["still"] += 1

    def score(t: dict) -> dict:
        return {"files_on_disk": t["on_disk"], "files_in_graph": t["in_graph"], "graphify_links": t["graph"],
                "parser_links": t["truth"],
                "precision": round(t["correct"] / t["graph"], 4) if t["graph"] else None,
                "recall": round(t["found"] / t["truth"], 4) if t["truth"] else None,
                "via_reexport": t["via"], "filled": t["filled"],
                "final_recall": round(1 - t["still"] / t["truth"], 4) if t["truth"] else None}
    all_t = {k: sum(t[k] for t in tot.values()) for k in zero}
    out = score(all_t)
    out = {"scope": "file-to-file imports inside each repo, every file: Graphify vs a second parser "
                    "(Python ast; JS/TS and Go import readers)", **out,
           "filled_from_ast": all_t["filled"], "by_language": {lang: score(t) for lang, t in tot.items() if t["on_disk"]},
           "wrong_count": len(wrong), "graphify_missed_count": len(missed),
           "wrong_sample": wrong[:sample], "graphify_missed_sample": missed[:sample]}
    out["ast_links"] = out["parser_links"]
    return out


def report(store: Store) -> dict:
    """Everything known about accuracy, each figure labelled with what it measures and how big the sample is."""
    from .link import wilson
    fb = store.feedback()
    inferred_fb = [f for f in fb if f["conf"] is not None]
    sample = [f for f in inferred_fb if f["mode"] == "sample"]
    ok = sum(f["verdict"] == "confirm" for f in sample)
    by_method: dict[str, list] = {}
    for f in inferred_fb:
        by_method.setdefault(f["method"], []).append(f["verdict"] == "confirm")
    prov = {r["prov"]: r["n"] for r in store.db.execute(
        "SELECT prov, count(*) n FROM edges WHERE rel NOT IN ('contains','member_of','defined_in') GROUP BY prov")}
    gold = json.loads(store.get_meta("gold_eval", "null") or "null")
    calls = {k[len("calls_audit:"):]: json.loads(v) for k, v in
             store.db.execute("SELECT key, value FROM meta WHERE key LIKE 'calls_audit:%'")}
    traces = {k[len("trace:"):]: json.loads(v) for k, v in store.db.execute("SELECT key, value FROM meta WHERE key LIKE 'trace:%'")}
    conf, rej = sum(f["verdict"] == "confirm" for f in fb), sum(f["verdict"] == "reject" for f in fb)
    return {
        "built_at": store.get_meta("built_at", ""),
        "import_links": json.loads(store.get_meta("audit", "null") or "null"),
        "call_links": calls or None,
        "runtime_traces": traces or None,
        "gold_set": gold and {k: gold.get(k) for k in ("gold", "at", "passed", "total", "precision", "recall", "failures")},
        "reviewed_inferred_links": {
            "confirmed": conf, "rejected": rej,
            "precision": round(conf / (conf + rej), 4) if conf + rej else None,
            "random_sample": {"reviews": len(sample), "precision": round(ok / len(sample), 4) if sample else None,
                              "interval_95": wilson(ok, len(sample)) if sample else None,
                              "note": "unbiased estimate: only links picked at random (Review > Random sample) count"},
            "by_method": {m: {"reviews": len(v), "precision": round(sum(v) / len(v), 4)} for m, v in by_method.items()},
            "thresholds": json.loads(store.get_meta("thresholds", "{}") or "{}"),
        },
        "links": {"from_source": prov.get("EXTRACTED", 0), "inferred": prov.get("INFERRED", 0),
                  "inferred_share": round(prov.get("INFERRED", 0) / sum(prov.values()), 4) if prov else None,
                  "inferred_unreviewed_share": round(prov.get("INFERRED", 0) / sum(prov.values()), 4) if prov else None},
        "stale_pages": sum(1 for p in store.nodes(kind="page") if p["attrs"].get("stale")),
    }
