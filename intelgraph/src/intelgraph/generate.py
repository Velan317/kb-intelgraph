"""Draft Jira epics, stories and a Confluence page for a feature, from the graph alone.

Output is a structured skeleton with evidence (node ids) on every item. The calling agent turns it
into prose, a person approves it, and only then is anything written to Jira or Confluence (through
the agent's own Atlassian connector). This module never writes to Atlassian.
"""
from collections import defaultdict

from .cards import facts, gaps
from .store import Store


def draft(store: Store, fid: str) -> dict:
    fx = facts(store, fid)
    tracked = _tracked_files(store, fx)
    by_file = defaultdict(list)
    for n in fx["entry_points"]:
        by_file[n["attrs"].get("source_file", "")].append(n["label"])
    stories = []
    for path, k in fx["files"].most_common(12):
        if path in tracked:
            continue
        stories.append({
            "summary": path if path in fx["label"] else f"{fx['label']}: {path}",
            "scope": f"{k} symbols in {path}",
            "entry_points": by_file.get(path, []),
            "evidence": [fx["file_ids"][path]],
        })
    epic = None
    if fx["draft"]:
        epic = {"summary": fx["label"], "evidence": sorted(fx["file_ids"].values())[:8],
                "components": [p for p, _ in fx["files"].most_common(8)]}
    return {
        "feature": fid,
        "epic": epic,
        "existing_epic": None if fx["draft"] else fx["anchor"]["attrs"].get("key"),
        "stories": stories,
        "already_tracked": sorted(tracked.items()),
        "page": _page(store, fx) if not fx["pages"] else None,
        "existing_pages": [p["id"] for p in fx["pages"]],
        "gaps": gaps(fx),
        "instructions": "Rewrite as prose for the team. Keep every evidence id. Do not create anything "
                        "in Jira or Confluence until a person has approved the drafts.",
    }


def _tracked_files(store: Store, fx: dict) -> dict:
    """Files already covered by an existing ticket (a commit mentioning it touched the file)."""
    out = {}
    for issue in fx["issues"]:
        for m in store.edges(dst=issue["id"], rel="mentions"):
            for t in store.edges(src=m["src"], rel="touches"):
                out[t["dst"].split(":", 2)[2]] = issue["attrs"].get("key", issue["id"])
    return out


def _page(store: Store, fx: dict) -> dict:
    deps = [(store.node(c) or {}).get("label", c) for c in fx["depends_on"]]
    body = [f"# {fx['label']}", "", "## Overview", fx["text"].strip() or "_Derived from code; no written spec yet._",
            "", "## Components"]
    body += [f"- `{p}` ({k} symbols)" for p, k in fx["files"].most_common(10)]
    body += ["", "## Entry points"]
    body += [f"- `{n['label']}` in `{n['attrs'].get('source_file', '')}` line {n['attrs'].get('line', 0)}"
             for n in fx["entry_points"]]
    if fx["rationale"]:
        body += ["", "## Design notes (from code comments)"] + [f"- {r}" for r in fx["rationale"]]
    if deps:
        body += ["", "## Depends on"] + [f"- {d}" for d in deps]
    body += ["", "## Open questions"] + [f"- {g}" for g in gaps(fx)]
    return {"title": fx["label"], "body_markdown": "\n".join(body)}
