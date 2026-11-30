"""Ownership: CODEOWNERS (who must review) and git history (who actually works on it), per file.

Kept as attributes on file nodes, so they inherit the file's access rules; a feature's owners are
rolled up from its files.
"""
import re
from collections import Counter
from pathlib import Path

from .store import Store

LOCATIONS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


def _pattern(pat: str) -> re.Pattern:
    """gitignore-style CODEOWNERS pattern -> regex over repo-relative paths."""
    anchored = pat.startswith("/") or "/" in pat.rstrip("/")
    p, rx, i = pat.strip("/"), "", 0
    while i < len(p):
        if p.startswith("**/", i):
            rx, i = rx + "(?:.*/)?", i + 3
        elif p.startswith("**", i):
            rx, i = rx + ".*", i + 2
        elif p[i] == "*":
            rx, i = rx + "[^/]*", i + 1
        elif p[i] == "?":
            rx, i = rx + "[^/]", i + 1
        else:
            rx, i = rx + re.escape(p[i]), i + 1
    return re.compile(("^" if anchored else "^(?:.*/)?") + rx + "(?:/.*)?$")


def parse_codeowners(text: str) -> list[tuple[re.Pattern, list[str], int]]:
    rules = []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split(" #")[0].strip()
        if not line or line.startswith("#"):
            continue
        pat, *owners = line.split()
        rules.append((_pattern(pat), owners, n))
    return rules


def owners_of(rules, path: str) -> tuple[list[str], int]:
    """The last matching rule wins, as on GitHub and GitLab."""
    hit = ([], 0)
    for rx, owners, n in rules:
        if rx.match(path):
            hit = (owners, n)
    return hit


def load(store: Store, repo: Path | None, name: str, top: int = 3, codeowners: str = "") -> dict:
    """`repo` is a local checkout; for a remote repo pass None and the CODEOWNERS text."""
    rules = parse_codeowners(codeowners) if codeowners else []
    for loc in LOCATIONS if repo else ():
        f = repo / loc
        if f.is_file():
            rules = parse_codeowners(f.read_text(errors="replace"))
            break
    authors: dict[str, Counter] = {}
    for c in store.nodes(prefix=f"git:{name}:"):
        for t in store.edges(src=c["id"], rel="touches"):
            authors.setdefault(t["dst"], Counter())[c["attrs"].get("author", "?")] += 1
    owned = 0
    for f in store.nodes(prefix=f"file:{name}:"):
        path = f["id"].split(":", 2)[2]
        owners, line = owners_of(rules, path) if rules else ([], 0)
        contrib = authors.get(f["id"], Counter())
        store.set_attrs(f["id"], owners=owners, owners_rule=line,
                        contributors=[[a, k] for a, k in contrib.most_common(top)])
        owned += bool(owners)
    store.commit()
    return {"codeowners_rules": len(rules), "files_with_owners": owned}


def for_files(store: Store, file_ids) -> dict:
    owners, contrib = Counter(), Counter()
    for fid in file_ids:
        f = store.node(fid)
        if not f:
            continue
        owners.update(f["attrs"].get("owners", []))
        for a, k in f["attrs"].get("contributors", []):
            contrib[a] += k
    return {"owners": [o for o, _ in owners.most_common(5)], "contributors": [a for a, _ in contrib.most_common(5)]}


# ---- authors of each function, class and file, from blame ----------------------------------------
# Who wrote most of the lines that are there now (main_author) and who changed them last
# (last_changed_by/at). Blame tells who last touched each line, not who first created the symbol.
PEOPLE = ("created_by", "created_at", "main_author", "last_changed_by", "last_changed_at", "assignee",
          "author", "owners", "contributors")


def people(attrs: dict) -> dict:
    """The authorship facts kept on any node, under the same names for every source."""
    return {k: attrs[k] for k in PEOPLE if attrs.get(k)}


def blame_local(repo: Path, path: str) -> list[tuple[str, str]]:
    """(author, ISO time) per line of a file in a local checkout."""
    import subprocess
    from datetime import datetime, timezone
    p = subprocess.run(["git", "blame", "--line-porcelain", "HEAD", "--", path], cwd=repo,
                       capture_output=True, text=True, timeout=120)
    if p.returncode:
        return []
    out, author = [], ""
    for line in p.stdout.splitlines():
        if line.startswith("author "):
            author = line[7:]
        elif line.startswith("author-time "):
            when = datetime.fromtimestamp(int(line[12:]), timezone.utc).isoformat(timespec="seconds")
        elif line.startswith("\t"):
            out.append((author, when))
    return out


BLAME_QUERY = """query($owner:String!,$name:String!,$ref:String!,$path:String!){repository(owner:$owner,name:$name){
object(expression:$ref){... on Commit{blame(path:$path){ranges{startingLine endingLine
commit{committedDate author{name user{login}}}}}}}}}"""


def blame_github(full_name: str, ref: str, path: str) -> list[tuple[str, str]]:
    """The same per-line list, from GitHub's GraphQL blame (no checkout needed)."""
    from . import github
    from .net import post_json
    owner, name = full_name.split("/", 1)
    url = github._api().replace("/api/v3", "") + ("/api/graphql" if "/api/v3" in github._api() else "/graphql")
    r = post_json(url, {"query": BLAME_QUERY, "variables": {"owner": owner, "name": name, "ref": ref, "path": path}},
                  github._headers())
    obj = ((r.get("data") or {}).get("repository") or {}).get("object") or {}
    out: list[tuple[str, str]] = []
    for g in (obj.get("blame") or {}).get("ranges", []):
        c = g["commit"]
        who = ((c.get("author") or {}).get("user") or {}).get("login") or (c.get("author") or {}).get("name", "?")
        out += [(who, c["committedDate"])] * (g["endingLine"] - g["startingLine"] + 1)
    return out


def _summary(lines: list[tuple[str, str]]) -> dict:
    if not lines:
        return {}
    main = Counter(a for a, _ in lines).most_common(1)[0][0]
    who, when = max(lines, key=lambda x: x[1])
    return {"main_author": main, "last_changed_by": who, "last_changed_at": when}


def assign_authors(store: Store, name: str, path: str, lines: list[tuple[str, str]], syms: list | None = None) -> int:
    """Put blame-based authors on a file and every function/class defined in it."""
    if not lines:
        return 0
    store.set_attrs(f"file:{name}:{path}", **_summary(lines))
    if syms is None:
        syms = [n for n in store.nodes(prefix=f"code:{name}:") if n["attrs"].get("source_file") == path]
    syms = sorted((n for n in syms if n["attrs"].get("line")), key=lambda n: n["attrs"]["line"])
    starts = [n["attrs"]["line"] for n in syms]
    for i, n in enumerate(syms):
        start = n["attrs"]["line"]
        # ponytail: without an end line, a symbol runs to the next symbol's start; nested defs share lines
        nxt = next((s for s in starts[i + 1:] if s > start), len(lines) + 1)
        end = n["attrs"].get("end_line") or nxt - 1
        if start == 1 and n["label"] == Path(path).name:  # the file-level node: whole file
            end = len(lines)
        store.set_attrs(n["id"], **_summary(lines[start - 1:end]))
    return len(syms)


def blame_repo(store: Store, name: str, fetch_lines, paths, workers: int = 8) -> dict:
    """Blame every code file of a repo; `fetch_lines(path)` returns the per-line list."""
    from concurrent.futures import ThreadPoolExecutor
    paths = sorted(paths)
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(lambda p: (p, _safe(fetch_lines, p)), paths))
    by_file: dict[str, list] = {}
    for n in store.nodes(prefix=f"code:{name}:"):
        by_file.setdefault(n["attrs"].get("source_file", ""), []).append(n)
    done = sum(assign_authors(store, name, p, lines, by_file.get(p, [])) for p, lines in results)
    store.commit()
    return {"files": sum(1 for _, lines in results if lines), "symbols": done,
            "failed": [p for p, lines in results if lines is None][:10]}


def _safe(fn, p):
    try:
        return fn(p)
    except (RuntimeError, OSError, KeyError, ValueError):
        return None
