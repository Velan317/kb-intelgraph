"""CI helpers: the Jira-key PR check and the PR impact report.

pr_check makes every merged change carry a deterministic ticket -> code link.
pr_impact tells reviewers what a change reaches, which doubles as a free accuracy check.
"""
import subprocess
from pathlib import Path

from . import query
from .gitlog import KEY
from .store import Store

MARKER = "<!-- intelgraph-impact -->"


def pr_check(title: str, branch: str, projects: set[str] | None = None) -> tuple[bool, set[str], str]:
    """A PR passes when its title or branch names at least one Jira key (of a known project, if given)."""
    found = {m.group(0) for m in KEY.finditer(f"{title} {branch.upper()}")
             if not projects or m.group(1) in projects}
    if found:
        return True, found, f"Jira key(s) found: {', '.join(sorted(found))}"
    want = f" from project(s) {', '.join(sorted(projects))}" if projects else ""
    return False, set(), (f"No Jira key{want} in the PR title or branch name. Add one, e.g. "
                          f"'PAY-123: short summary' or branch 'feature/PAY-123-summary', so this change "
                          f"links to its ticket.")


def changed_files(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    """(status, path) for files changed between the merge base of base and head."""
    proc = subprocess.run(["git", "diff", "--name-status", "--no-renames", f"{base}...{head}"],
                          cwd=repo, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"git diff failed: {proc.stderr.strip()}")
    return [tuple(line.split("\t", 1)) for line in proc.stdout.splitlines() if "\t" in line]


def pr_impact(store: Store, repo: Path, name: str, base: str, head: str = "HEAD", limit: int = 15) -> str:
    """Markdown for a PR comment. The graph must already hold this repo at `head`."""
    changes = changed_files(repo, base, head)
    in_graph, outside = [], []
    for status, path in changes:
        fid = f"file:{name}:{path}"
        (in_graph if store.node(fid) else outside).append((status, path, fid))
    starts = [c["dst"] for _, _, fid in in_graph for c in store.edges(src=fid, rel="contains")]
    hit = query.impact(store, starts) if starts else {"repos": [], "features": [], "file_ids": [], "dependents": 0}
    touched = set()
    for row in store.db.execute("SELECT id FROM nodes WHERE kind='feature'"):
        if query.footprint(store, row["id"]) & set(starts):
            touched.add(row["id"])
    downstream = [f for f in hit["features"] if f not in touched]
    other_repos = [r for r in hit["repos"] if r != name]

    def feat(fid: str) -> str:
        f = store.node(fid) or {}
        anchor = store.node(f.get("attrs", {}).get("anchor", "")) or {}
        key = anchor.get("attrs", {}).get("key")
        tag = f" ({key}, {anchor['attrs'].get('status', '?')})" if key else " (draft, from code)"
        return f"`{f.get('label', fid)}`{tag}"

    def cap(items: list[str]) -> list[str]:
        return items[:limit] + ([f"…and {len(items) - limit} more"] if len(items) > limit else [])

    lines = [MARKER, "### intelgraph impact", "",
             f"**{len(changes)} file{'s' if len(changes) != 1 else ''} changed** · {len(touched)} features touched directly · "
             f"{len(downstream)} more features downstream · "
             f"{len(other_repos)} other repo{'s' if len(other_repos) != 1 else ''} affected", ""]
    if other_repos:
        lines += ["**Other repos that depend on this change:** " + ", ".join(f"`{r}`" for r in other_repos), ""]
    if touched:
        lines += ["**Features touched**"] + cap([f"- {feat(f)}" for f in sorted(touched)]) + [""]
    if downstream:
        lines += ["**Features reached through dependencies**"] + cap([f"- {feat(f)}" for f in downstream]) + [""]
    tickets = sorted({store.node(f)["attrs"].get("anchor", "")[5:] for f in touched | set(downstream)
                      if (store.node(f) or {}).get("attrs", {}).get("anchor", "").startswith("jira:")})
    if tickets:
        lines += ["**Jira epics:** " + ", ".join(tickets), ""]
    if outside:
        lines += [f"<details><summary>{len(outside)} changed files not in the graph (new, deleted, or not code)</summary>", ""]
        lines += cap([f"- `{p}` ({s})" for s, p, _ in outside]) + ["", "</details>", ""]
    lines += [f"<sub>{hit['dependents']} dependent symbols. Links are read from source unless marked inferred. "
              f"Wrong? Reject the link in the intelgraph map so the next build learns it.</sub>"]
    return "\n".join(lines)
