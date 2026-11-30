"""JavaScript/TypeScript and Go imports, read independently of Graphify.

Graphify links these languages' imports of other packages only to a package name, and misses
`require()` inside functions. This module resolves every import to files: relative paths, the
repo's own Go module, and other loaded repos (by package.json name or Go module path, through the
same pins as Python). It is used to score Graphify (audit) and to add the links it missed.

ponytail: JS/TS imports are found with regexes over comment-stripped source, not a full parser;
string literals that look like imports can produce a false link. Upgrade to tree-sitter queries if
the audit ever shows it.
"""
import re
from pathlib import Path, PurePosixPath

from .store import Store

JS_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
JS_IMPORT = re.compile(
    r"""(?:\bimport\s+(?:type\s+)?(?:[\w*{}\s,$]+?\s+from\s+)?|\bexport\s+(?:type\s+)?[\w*{}\s,$]*?\s+from\s+|"""
    r"""\brequire\s*\(\s*|\bimport\s*\(\s*)['"]([^'"\n]+)['"]""")
JS_COMMENT = re.compile(r"/\*.*?\*/|^\s*//[^\n]*", re.S | re.M)
GO_IMPORT_BLOCK = re.compile(r"^import\s*\((.*?)\)", re.S | re.M)
GO_IMPORT_LINE = re.compile(r'^import\s+(?:[\w.]+\s+)?"([^"]+)"', re.M)
GO_SPEC = re.compile(r'(?:[\w.]+\s+)?"([^"]+)"')
SKIP = {"node_modules", "vendor", "dist", "build", ".git", "venv", "__pycache__"}


def _files(store: Store, repo: str) -> set[str]:
    return {n["id"].split(":", 2)[2] for n in store.nodes(prefix=f"file:{repo}:")}


def _js_candidates(sub: str) -> list[str]:
    sub = str(PurePosixPath(sub))
    if sub.endswith(JS_EXT):
        return [sub]
    return [sub + e for e in JS_EXT] + [f"{sub}/index{e}" for e in JS_EXT]


def _norm(path: PurePosixPath) -> str:
    parts = []
    for p in path.parts:
        if p == "..":
            if parts:
                parts.pop()
        elif p != ".":
            parts.append(p)
    return "/".join(parts)


def js_targets(src: str, text: str, own: set[str], providers: dict, files_of) -> list[tuple[str, frozenset]]:
    out = []
    for spec in JS_IMPORT.findall(JS_COMMENT.sub("", text)):
        if spec.startswith("."):
            base = _norm(PurePosixPath(src).parent / spec)
            hit = next((c for c in _js_candidates(base) if c in own), None)
            if hit:
                out.append(("", frozenset([hit])))
            continue
        for key in sorted((k for k in providers if k.startswith("npm:")), key=len, reverse=True):
            name = key[4:]
            if spec == name or spec.startswith(name + "/"):
                repo, sub = providers[key], spec[len(name):].lstrip("/") or "index"
                files = files_of(repo)
                for prefix in ("", "src/", "lib/"):
                    hit = next((c for c in _js_candidates(prefix + sub) if c in files), None)
                    if hit:
                        out.append((repo, frozenset([hit])))
                        break
                break
    return out


def go_targets(text: str, module: str, own: set[str], providers: dict, files_of) -> list[tuple[str, frozenset]]:
    specs = GO_IMPORT_LINE.findall(text)
    for block in GO_IMPORT_BLOCK.findall(text):
        specs += GO_SPEC.findall(block)

    def package(files: set[str], d: str) -> frozenset:
        return frozenset(f for f in files if str(PurePosixPath(f).parent) == (d or ".") and f.endswith(".go")
                         and not f.endswith("_test.go"))
    out = []
    for spec in specs:
        if module and (spec == module or spec.startswith(module + "/")):
            group = package(own, spec[len(module):].lstrip("/"))
            if group:
                out.append(("", group))
            continue
        for key in sorted((k for k in providers if k.startswith("go:")), key=len, reverse=True):
            mod = key[3:]
            if spec == mod or spec.startswith(mod + "/"):
                repo = providers[key]
                group = package(files_of(repo), spec[len(mod):].lstrip("/"))
                if group:
                    out.append((repo, group))
                break
    return out


def truth(store: Store, name: str, root: Path, providers: dict) -> list[tuple[str, str, frozenset]]:
    """(src_path, dst_repo or '' for the same repo, files the import may land on) for JS/TS and Go."""
    own = _files(store, name)
    cache: dict[str, set[str]] = {}

    def files_of(repo: str) -> set[str]:
        if repo not in cache:
            cache[repo] = _files(store, repo)
        return cache[repo]
    gomod = root / "go.mod"
    m = re.search(r"^module\s+(\S+)", gomod.read_text(errors="replace"), re.M) if gomod.is_file() else None
    module = m.group(1) if m else ""
    out = []
    for path in sorted(own):
        if any(p in SKIP for p in PurePosixPath(path).parts):
            continue
        f = root / path
        if not f.is_file():
            continue
        if path.endswith(JS_EXT):
            found = js_targets(path, f.read_text(errors="replace"), own, providers, files_of)
        elif path.endswith(".go"):
            found = go_targets(f.read_text(errors="replace"), module, own, providers, files_of)
        else:
            continue
        out += [(path, repo, group - ({path} if not repo else set())) for repo, group in found]
    return [t for t in out if t[2]]


def file_node(store: Store, repo: str, path: str, cache: dict) -> str | None:
    """The Graphify node for a file itself (its label is the file name or a path suffix)."""
    if repo not in cache:
        cache[repo] = {n["attrs"]["source_file"]: n["id"] for n in store.nodes(prefix=f"code:{repo}:")
                       if n["attrs"].get("source_file")
                       and ("/" + n["attrs"]["source_file"]).endswith("/" + n["label"])}
    return cache[repo].get(path)


def fill(store: Store, name: str, root: Path, providers: dict) -> dict:
    """Add JS/TS/Go import links Graphify missed, including links into other loaded repos."""
    from .audit import AST_EVIDENCE, _graphify_pairs
    have = _graphify_pairs(store, name)
    nodes: dict = {}
    added = {"same_repo": 0, "cross_repo": 0}
    for src, repo, group in truth(store, name, root, providers):
        if not repo and any((src, g) in have or (g, src) in have for g in group):
            continue
        a = file_node(store, name, src, nodes)
        for g in group:
            b = file_node(store, repo or name, g, nodes)
            if a and b:
                store.add_edge(a, b, "imports_from", evidence=AST_EVIDENCE)
                added["cross_repo" if repo else "same_repo"] += 1
    store.commit()
    return added
