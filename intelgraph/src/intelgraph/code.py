"""Code module: parse a repo with Graphify (tree-sitter, no LLM) and load it into the store.

Graphify writes its output under GRAPHIFY_OUT, which we point outside the target repo so the repo
is never modified. Nodes become code:<repo>:<id>, one file:<repo>:<path> per source file, and one
community:<repo>:<n> per detected subsystem.
"""
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

from .gitlog import KEY
from .store import Store

SKIP_KINDS = {"concept"}  # external imports like `os`: noise for features


def graphify_bin() -> str:
    local = Path(sys.executable).parent / "graphify"
    found = str(local) if local.exists() else shutil.which("graphify")
    if not found:
        raise RuntimeError("graphify not found; install the graphifyy package")
    return found


def extract(repo: Path, out_dir: Path) -> dict:
    """Run Graphify's code extraction and clustering; return the parsed graph.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    result = out_dir / "graph.json"
    result.unlink(missing_ok=True)  # never reuse a previous run's graph if this one finds nothing
    env = {**os.environ, "GRAPHIFY_OUT": str(out_dir.resolve())}
    for args in (["update", ".", "--force"], ["cluster-only", ".", "--no-viz", "--no-label"]):
        proc = subprocess.run([graphify_bin(), *args], cwd=repo, env=env,
                              capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0:
            raise RuntimeError(f"graphify {args[0]} failed: {proc.stderr.strip()[-500:]}")
    if not result.exists():
        return {"nodes": [], "links": []}
    return json.loads(result.read_text())


def load(store: Store, graph: dict, repo: Path, name: str, resolve: dict[str, str] | None = None, **repo_attrs) -> int:
    """Load a Graphify graph for one repo. Returns the number of code nodes loaded.

    `resolve` maps a top-level package (e.g. agent_kit) to the loaded repo that provides it, possibly
    a pinned version such as agent-kit@2.2.3, so imports land on the code this repo actually runs.
    """
    keep = store.incoming(f"code:{name}:", f"file:{name}:",  # other repos' links into this one
                          own=(f"community:{name}:", f"module:{name}:", "module:", "feature:"))
    store.clear(f"code:{name}:")
    store.clear(f"file:{name}:")
    store.clear(f"community:{name}:")
    acl = f"code:{name}"
    store.add_node(f"repo:{name}", "repo", name, acl=acl, path=str(repo.resolve()), **repo_attrs)
    by_len = sorted((resolve or {}).items(), key=lambda kv: -len(kv[0]))

    def provider_module(key: str) -> str:
        for pkg, prov in by_len:
            if key == pkg or key.startswith(pkg + "_"):
                return f"module:{prov}:{key}"
        return f"module:{key}"
    members: dict[int, list[dict]] = {}
    kept, external = set(), set()
    for n in graph["nodes"]:
        if n.get("file_type") in SKIP_KINDS or n.get("external"):
            external.add(n["id"])
            continue
        nid = f"code:{name}:{n['id']}"
        kept.add(n["id"])
        kind = "doc" if n.get("file_type") == "document" else n.get("file_type", "code")
        if kind == "code":
            kind = "function" if n.get("_callable") else "symbol"
        src = n.get("source_file", "")
        keys = {"mentions": sorted({m.group(0) for m in KEY.finditer(n.get("label", ""))})} if kind == "rationale" else {}
        store.add_node(nid, kind, n.get("label", n["id"]), text=n.get("label", ""), acl=acl,
                       repo=name, source_file=src, line=_line(n.get("source_location")),
                       community=n.get("community"), **keys)  # a comment's ticket keys: the link outlives its map-only label
        if src:
            fid = f"file:{name}:{src}"
            store.add_node(fid, "file", src, text=src, acl=acl, repo=name, source_file=src)
            store.add_edge(fid, nid, "contains")
            if key := module_key(src):
                store.add_node(f"module:{name}:{key}", "module", key, stub=True)
                store.add_edge(f"module:{name}:{key}", fid, "defined_in")
                if "@" not in name:  # unpinned importers resolve to the current source
                    store.add_node(f"module:{key}", "module", key, stub=True)
                    store.add_edge(f"module:{key}", fid, "defined_in")
        if n.get("community") is not None:
            members.setdefault(n["community"], []).append(n)
    for e in graph.get("links", []):
        if e["source"] in kept and e["target"] in kept:
            store.add_edge(f"code:{name}:{e['source']}", f"code:{name}:{e['target']}",
                           e.get("relation", "related"), e.get("confidence", "EXTRACTED"),
                           float(e.get("confidence_score") or (1.0 if e.get("confidence", "EXTRACTED") == "EXTRACTED" else 0.5)))
        elif e["source"] in kept and e["target"] in external and e.get("relation", "").startswith("import"):
            # Imports of other packages become shared module:<key> nodes; when another loaded repo
            # defines that module, this is the cross-repo dependency edge.
            mod = provider_module(e["target"])
            store.add_node(mod, "module", e["target"], stub=True)
            store.add_edge(f"code:{name}:{e['source']}", mod, e["relation"])
    for cid, nodes in members.items():
        cnode = f"community:{name}:{cid}"
        store.add_node(cnode, "community", community_label(nodes), acl=acl, repo=name,
                       size=len(nodes), main_file=main_file(nodes),
                       functions=sum(1 for n in nodes if n.get("_callable") and not is_test(n.get("source_file", ""))),
                       test_only=all(is_test(n.get("source_file", "")) for n in nodes))
        for n in nodes:
            store.add_edge(f"code:{name}:{n['id']}", cnode, "member_of")
    store.restore(keep)
    store.commit()
    return len(kept)


def module_key(path: str) -> str:
    """Python file path -> Graphify's external-import id: src/agent_kit/jobs.py -> agent_kit_jobs."""
    p = Path(path)
    if p.suffix != ".py":
        return ""
    parts = list(p.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return "_".join(parts)


def is_test(path: str) -> bool:
    parts = Path(path).parts
    return any(p in ("tests", "test", "__tests__") for p in parts) or Path(path).name.startswith("test_")


def main_file(nodes: list[dict]) -> str:
    """The community's dominant code file, preferring non-test code over tests, and code over docs."""
    code = [n for n in nodes if n.get("source_file") and n.get("file_type") == "code"] or \
        [n for n in nodes if n.get("source_file")]
    files = Counter(n["source_file"] for n in code if not is_test(n["source_file"]))
    files = files or Counter(n["source_file"] for n in code)
    return files.most_common(1)[0][0] if files else ""


def community_label(nodes: list[dict]) -> str:
    """LLM-free name: the dominant module path, e.g. 'store/repo.py'."""
    top = main_file(nodes)
    return "/".join(Path(top).parts[-2:]) if top else "misc"


def _line(loc: str | None) -> int:
    if loc and loc.startswith("L") and loc[1:].split("-")[0].isdigit():
        return int(loc[1:].split("-")[0])
    return 0
