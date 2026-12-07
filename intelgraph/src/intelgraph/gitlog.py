"""Git module: commits, the files they touched, and the Jira keys they mention.

The issue key in a commit message or branch is the one deterministic join between tickets and code.
"""
import re
import subprocess
from pathlib import Path

from .store import Store

KEY = re.compile(r"\b([A-Z][A-Z0-9]{1,9})-(\d+)\b")
SEP, REC = "\x1f", "\x1e"


def read(repo: Path, max_commits: int = 5000) -> list[dict]:
    fmt = SEP.join(["%H", "%an", "%aI", "%s", "%b", "%D"])
    proc = subprocess.run(
        ["git", "log", f"-n{max_commits}", "--name-only", f"--format={REC}{fmt}{SEP}"],
        cwd=repo, capture_output=True, text=True, timeout=300,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git log failed in {repo}: {proc.stderr.strip()}")
    commits = parse(proc.stdout)
    for c in commits:  # files still in the checkout: load() gives the ones with no node (YAML, config) a node
        c["exists"] = [f for f in c["files"] if (repo / f).is_file() and b"\0" not in (repo / f).open("rb").read(1024)]  # text files only: no nodes for binaries
    return commits


def parse(out: str) -> list[dict]:
    commits = []
    for rec in out.split(REC)[1:]:
        sha, author, date, subject, body, refs, files = rec.split(SEP, 6)
        commits.append({
            "sha": sha, "author": author, "date": date, "subject": subject.strip(),
            "body": body.strip(), "refs": refs.strip(),
            "files": [f for f in files.strip().splitlines() if f.strip()],
        })
    return commits


def keys_in(text: str, projects: set[str]) -> set[str]:
    """Issue keys in text, limited to known Jira projects (stops UTF-8 / SHA-256 false hits)."""
    return {m.group(0) for m in KEY.finditer(text) if m.group(1) in projects}


def load(store: Store, commits: list[dict], name: str, projects: set[str]) -> int:
    keep = store.incoming(f"git:{name}:")  # e.g. Jira dev-panel and PR links to commits
    store.clear(f"git:{name}:")
    acl = f"code:{name}"
    for c in commits:
        cid = f"git:{name}:{c['sha'][:12]}"
        store.add_node(cid, "commit", c["subject"], text=f"{c['subject']}\n{c['body']}", acl=acl,
                       repo=name, sha=c["sha"], author=c["author"], date=c["date"])
        for f in c["files"]:
            if not store.node(f"file:{name}:{f}") and f in c.get("exists", ()):
                store.add_node(f"file:{name}:{f}", "file", f, text=f, acl=acl, repo=name, source_file=f)
            if store.node(f"file:{name}:{f}"):
                store.add_edge(cid, f"file:{name}:{f}", "touches")
        for key in keys_in(f"{c['subject']} {c['body']} {c['refs']}", projects):
            store.add_node(f"jira:{key}", "issue", key, stub=True)
            store.add_edge(cid, f"jira:{key}", "mentions", evidence=c["subject"])
    store.restore(keep)
    store.commit()
    return len(commits)
