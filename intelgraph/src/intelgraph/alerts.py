"""Alerts to Slack or Microsoft Teams through an incoming webhook URL (kept in an env variable).

Rules, checked after every build or update:
  - a repo started (or stopped) depending on another repo
  - a spec page newly looks stale
  - import or call accuracy dropped, or a gold-set check failed
  - a Jenkins build failed
And from CI: a pull request reaches other repos, or touches a feature with an open epic.
"""
import json
import os

from .net import post_json
from .store import Store


def send(text: str, url: str | None = None) -> bool:
    url = url or os.environ.get("INTELGRAPH_ALERT_WEBHOOK", "")
    if not url or not text.strip():
        return False
    # Slack and Teams incoming webhooks both accept {"text": ...}; Teams renders markdown in it.
    post_json(url, {"text": text[:3500]})
    return True


def after_build(store: Store, report: dict, previous: dict) -> list[str]:
    """Messages worth sending after a build; `previous` is the accuracy state before it."""
    msgs = []
    hist = report.get("history") or {}
    if hist.get("at") and not hist.get("baseline"):
        from .history import changes
        c = changes(store, since=hist["at"], limit=0)
        for x in c["cross_repo"]:
            if x["op"] == "add":
                msgs.append(f"*{x['from_repo']}* now depends on *{x['to_repo']}* ({x['links']} code links)")
            elif x["op"] == "remove":
                msgs.append(f"*{x['from_repo']}* no longer depends on *{x['to_repo']}*")
    before = set(previous.get("stale", []))
    for pid in (report.get("stale") or {}).get("stale", []):
        if pid not in before:
            p = store.node(pid) or {}
            st = p.get("attrs", {}).get("stale") or {}
            msgs.append(f"Spec page *{p.get('label', pid)}* may be stale: {st.get('commits_since_edit', '?')} commits "
                        f"to its code since it was edited {st.get('edited', '?')} {p.get('attrs', {}).get('url', '')}".strip())
    acc = json.loads(store.get_meta("audit", "null") or "null") or {}
    for k in ("precision", "recall"):
        old, new = previous.get(f"import_{k}"), acc.get(k)
        if old is not None and new is not None and new < old - 0.02:
            msgs.append(f"Import-link {k} dropped from {old:.1%} to {new:.1%}: check the build notes")
    return msgs


def snapshot(store: Store) -> dict:
    """The state `after_build` compares against."""
    acc = json.loads(store.get_meta("audit", "null") or "null") or {}
    return {"stale": [p["id"] for p in store.nodes(kind="page") if p["attrs"].get("stale")],
            "import_precision": acc.get("precision"), "import_recall": acc.get("recall")}


def failed_build(store: Store, build_id: str) -> str:
    b = store.node(build_id)
    if not b or b["attrs"].get("result") not in ("FAILURE", "UNSTABLE"):
        return ""
    files = [e["dst"].split(":", 2)[2] for e in store.edges(src=build_id, rel="touches")]
    feats = sorted({f["src"] for fid in [e["dst"] for e in store.edges(src=build_id, rel="touches")]
                    for f in store.edges(dst=fid, rel="implemented_by") if f["src"].startswith("feature:")})
    return (f"Build *{b['label']}* {b['attrs']['result'].lower()}"
            + (f"; changed {', '.join(files[:5])}" if files else "")
            + (f"; features: {', '.join(feats[:5])}" if feats else "")
            + (f" {b['attrs'].get('url', '')}" if b["attrs"].get("url") else ""))


def pr_alert(markdown: str, repo: str, pr: str = "") -> str:
    """From a PR impact report: worth an alert if the change reaches other repos or open epics."""
    lines = markdown.splitlines()
    other = next((ln for ln in lines if ln.startswith("**Other repos that depend on this change:**")), "")
    epics = next((ln for ln in lines if ln.startswith("**Jira epics:**")), "")
    if not other and not epics:
        return ""
    head = f"PR {pr} in *{repo}*" if pr else f"A change in *{repo}*"
    return " ".join(x for x in (head + " reaches beyond its repo.", other.replace("**", "*"), epics.replace("**", "*")) if x)
