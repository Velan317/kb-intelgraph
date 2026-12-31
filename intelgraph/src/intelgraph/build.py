"""Build orchestration: sources -> pinned versions -> code -> git -> owners -> CI/review/chat -> link ->
stale specs -> cards -> accuracy audit -> change history, with a guard.

`run` takes CLI-style args (`Args`) and optionally the central config, whose extra sources (pull
requests, Jenkins, Gerrit, chat, Jira's development panel) are synced after code is loaded.
A run with a single repo is the incremental update: other repos are left as they are.
The guard builds into a copy and only publishes it if no source lost more than `max_drop` of its
nodes, so a broken checkout or a failed API call can't publish a gutted graph.
"""
import json
import os
import re
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from . import audit, calls, cards, code, confluence, embed, gitlog, history, imports, jira, link, owners, remote, stale, versions
from .store import Store, state_path

OVERLAP = timedelta(days=1)  # ponytail: re-fetch a day of updates each run; Jira reads times in the user's timezone


class GuardError(RuntimeError):
    pass


def Args(**kw) -> SimpleNamespace:
    """Build arguments with the CLI's defaults, for callers that are not the CLI (server, jobs)."""
    base = dict(repo=[], jira_url=os.environ.get("ATLASSIAN_URL", ""), jql=None, jira_json=None, space=None,
                confluence_json=None, project_keys="", incremental=False, feedback=None, prune=False,
                guard=False, max_drop=0.3, force=False, check_calls=None, traces=[], sources=True,
                all_config_repos=False, remote=[], authors=True)
    return SimpleNamespace(**{**base, **kw})


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def known_projects(store: Store, extra: str = "") -> set[str]:
    projects = {n["acl"].split(":", 1)[1] for n in store.nodes(prefix="jira:")
                if n["acl"].startswith("jira:") and not n["attrs"].get("stub")}
    return projects | {p.strip() for p in extra.split(",") if p.strip()}


def counts(store: Store) -> dict[str, int]:
    """Nodes per source: code per repo, plus Jira and Confluence."""
    out = {}
    for row in store.db.execute("SELECT id FROM nodes WHERE id LIKE 'code:%' OR id LIKE 'jira:%' OR id LIKE 'conf:%'"):
        parts = row["id"].split(":")
        key = f"code:{parts[1]}" if parts[0] == "code" else parts[0]
        out[key] = out.get(key, 0) + 1
    return out


def edge_counts(store: Store) -> dict[str, int]:
    """Edges per relation type, keyed rel:<rel>, so the guard also catches links lost while nodes stay."""
    return {f"rel:{r['rel']}": r["n"] for r in store.db.execute("SELECT rel, COUNT(*) n FROM edges GROUP BY rel")}


def _since(store: Store, key: str, incremental: bool) -> str | None:
    last = store.get_meta(key) if incremental else ""
    return (datetime.fromisoformat(last) - OVERLAP).isoformat(timespec="seconds") if last else None


def _head(repo: Path) -> str:
    proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _repos(a, cfg: dict | None) -> list[tuple[Path, str]]:
    """--repo PATH or --repo NAME=PATH, plus every configured repo when building from the config."""
    from .config import repo_dir
    out = []
    for r in a.repo or []:
        name, path = r.split("=", 1) if "=" in r and not Path(r).exists() else ("", r)
        p = Path(path).resolve()
        out.append((p, name or p.name))
    if cfg and getattr(a, "all_config_repos", False):
        out += [(repo_dir(cfg, r).resolve(), r["name"]) for r in cfg["repos"] if not r.get("remote")]
    return out


def _remotes(a, cfg: dict | None) -> list[tuple[str, str, str]]:
    """(name, owner/repo, branch): --remote NAME=OWNER/REPO[@BRANCH], plus `remote = true` config repos."""
    out = []
    for r in getattr(a, "remote", None) or []:
        name, spec = r.split("=", 1) if "=" in r else (r.rsplit("/", 1)[-1].split("@")[0], r)
        full, _, branch = spec.partition("@")
        out.append((name, full, branch or "main"))
    if cfg and getattr(a, "all_config_repos", False):
        out += [(r["name"], r["github"], r["branch"]) for r in cfg["repos"] if r.get("remote")]
    return out


def imports_providers(store: Store) -> dict:
    """Saved package providers ({"npm:x": repo}) so a remote repo's imports can land on other loaded repos."""
    return {(k if ":" in k else f"py:{k}"): v["repo"]
            for k, v in json.loads(store.get_meta("providers", "{}") or "{}").items()}


def _check_calls(a) -> bool:
    """On by default when Jedi is installed (the 'calls' extra), so every rebuild keeps call links
    complete; --no-check-calls skips it."""
    flag = getattr(a, "check_calls", None)
    if flag is not None:
        return flag
    try:
        import jedi  # noqa: F401
        return True
    except ImportError:
        return False


def _code(store: Store, report: dict, folder: Path, name: str, resolve, work: Path, targets, **attrs) -> None:
    graph = code.extract(folder, work / "graphify" / name)
    if not graph["nodes"] and store.nodes(prefix=f"code:{name}:"):  # empty extraction must not wipe a loaded repo
        report.setdefault("code_errors", {})[name] = "extraction produced no output; kept the existing nodes"
        return
    report[f"code:{name}"] = code.load(store, graph, folder, name, resolve, **attrs)
    report[f"ast_imports:{name}"] = audit.fill(store, name, folder)
    report[f"lang_imports:{name}"] = imports.fill(store, name, folder, targets)


def _reconcile(store: Store, report: dict, what: str, nodes: list[dict], ident, listing,
               max_drop: float = 0.3, min_nodes: int = 50) -> None:
    """Delete the given non-stub nodes whose ident(node) the source no longer lists. Never on doubt:
    a failed, empty or (like the guard's max_drop) implausibly short listing deletes nothing and is
    reported under reconcile_skipped."""
    nodes = [n for n in nodes if not n["attrs"].get("stub")]
    try:
        live = listing()
    except RuntimeError as e:
        report.setdefault("reconcile_skipped", {})[what] = f"listing failed: {e}"
        return
    if not live:
        report.setdefault("reconcile_skipped", {})[what] = "listing was empty"
        return
    gone = [n["id"] for n in nodes if ident(n) not in live]
    if len(nodes) >= min_nodes and len(gone) > len(nodes) * max_drop:
        report.setdefault("reconcile_skipped", {})[what] = f"listing would remove {len(gone)} of {len(nodes)} nodes"
        return
    for i in gone:
        store.delete_node(i)
    report[what + "_removed"] = report.get(what + "_removed", 0) + len(gone)


def run(store: Store, a, cfg: dict | None = None, record: bool = True) -> dict:
    report, started = {}, now()
    if not store.content and store.stores_content():  # a graph from before map-only (e.g. the published one an incremental build starts from)
        report["content_stripped"] = store.strip_content()
    if getattr(a, "feedback", None):
        rows = json.loads(Path(a.feedback).read_text())
        for fb in rows:
            store.add_feedback(fb["src"], fb["dst"], fb["rel"], fb["verdict"], fb["by"], fb["at"], fb.get("note", ""),
                               fb.get("conf"), fb.get("method", ""), fb.get("mode", "manual"))
        report["feedback_imported"] = len(rows)
    use_cfg = bool(cfg) and getattr(a, "sources", True)
    jcfg = (cfg or {}).get("jira") or {}
    ccfg = (cfg or {}).get("confluence") or {}
    jira_url = a.jira_url or jcfg.get("url", "")
    jql = a.jql or (jcfg.get("jql") if use_cfg else None)
    fresh_issues = []
    if a.jira_json or jql:
        since = None if a.jira_json else _since(store, "jira_synced_at", a.incremental)
        issues = jira.read_json(Path(a.jira_json)) if a.jira_json else jira.fetch(jira_url, jql, since=since)
        jira.load(store, issues, jira_url, jcfg.get("index_body", True))
        fresh_issues = issues
        store.set_meta("jira_synced_at", started)
        report["jira_issues"] = len(issues) if not since else f"{len(issues)} updated since {since}"
    extra_keys = ",".join([a.project_keys or ""] + list((cfg or {}).get("project_keys", [])))
    keys = {k.strip() for k in extra_keys.split(",") if k.strip()}
    if jql and not a.jira_json and keys and jira_url:  # no configured projects: can't tell which nodes this query owns
        _reconcile(store, report, "jira", [n for n in store.nodes(prefix="jira:") if n["id"][5:].split("-")[0] in keys],
                   lambda n: n["id"][5:], lambda: jira.live_keys(jira_url, jql), a.max_drop)
    projects = known_projects(store, extra_keys)
    spaces = [a.space] if a.space else (ccfg.get("spaces", []) if use_cfg else [])
    if a.confluence_json or spaces:
        since = None if a.confluence_json else _since(store, "confluence_synced_at", a.incremental)
        curl = ccfg.get("url") or jira_url
        pages = confluence.read_json(Path(a.confluence_json)) if a.confluence_json else [
            p for s in spaces for p in confluence.fetch(curl, s, since=since)]
        report["confluence_pages"] = confluence.load(store, pages, curl or "", projects, ccfg.get("index_body", True))
        report["confluence_pages_without_url"] = sum(1 for n in store.nodes(kind="page")  # no base URL or no web link: say so
                                                     if not n["attrs"].get("stub") and not n["attrs"].get("url"))
        store.set_meta("confluence_synced_at", started)
        if not a.confluence_json:
            for sp in spaces:
                _reconcile(store, report, "confluence", [n for n in store.nodes(prefix="conf:") if n["attrs"].get("space") == sp],
                           lambda n: n["id"][5:], lambda sp=sp: confluence.live_ids(curl, sp), a.max_drop)

    repos = _repos(a, cfg)
    work = Path(cfg["workdir"]) if cfg else store.path.parent
    known = json.loads(store.get_meta("providers", "{}") or "{}")
    plan = versions.plan(repos, work, known)
    store.set_meta("providers", versions.dumps(plan["providers"]))
    for name, folder in plan["extra"].items():  # pinned dependency snapshots first, so imports can land on them
        _code(store, report, folder, name, plan["resolve"].get(name), work, plan["targets"].get(name, {}), pinned=True)
    for repo, name in repos:
        _code(store, report, repo, name, plan["resolve"].get(name), work, plan["targets"].get(name, {}),
              head=_head(repo), built_at=started)
        if (repo / ".git").exists():
            report[f"git:{name}"] = gitlog.load(store, gitlog.read(repo), name, projects)
        report[f"owners:{name}"] = owners.load(store, repo, name)
        if getattr(a, "authors", True) and (repo / ".git").exists():  # who wrote / last changed each function
            paths = [n["id"].split(":", 2)[2] for n in store.nodes(prefix=f"file:{name}:")]
            report[f"authors:{name}"] = owners.blame_repo(store, name, lambda p, repo=repo: owners.blame_local(repo, p),
                                                          [p for p in paths if (repo / p).is_file()])
        if _check_calls(a):
            report[f"calls:{name}"] = calls.run(store, name, repo, fill=True)
    remotes = _remotes(a, cfg)
    for name, full, branch in remotes:  # read through the GitHub API; nothing is cloned
        report[f"remote:{name}"] = remote.build(store, name, full, branch, projects,
                                                imports_providers(store), prs=not use_cfg)
    repos = repos + [(None, name) for name, _, _ in remotes]
    for t in getattr(a, "traces", None) or []:
        report[f"trace:{Path(t).name}"] = calls.load_trace(store, json.loads(Path(t).read_text()))
    if getattr(a, "prune", False):  # repos dropped from the list leave the graph too
        keep = {n for _, n in repos} | set(plan["extra"])
        for r in store.nodes(kind="repo"):
            if r["label"] not in keep:
                for prefix in ("code", "file", "community", "git", "module", "pr", "review", "change"):
                    store.clear(f"{prefix}:{r['label']}:")
                store.delete_node(r["id"])
                report.setdefault("pruned", []).append(r["label"])
    if repos:
        notes = json.loads(store.get_meta("notes_by_repo", "{}") or "{}")
        for _, name in repos:
            notes[name] = [n for n in plan["notes"] if n.startswith((name + " ", name + ":"))]
        notes = {k: v for k, v in notes.items() if store.node(f"repo:{k}")}
        store.set_meta("notes_by_repo", json.dumps(notes))
        store.set_meta("notes", json.dumps([n for v in notes.values() for n in v]))
    if use_cfg:
        from . import sources
        report["sources"] = sources.sync_all(store, cfg, projects, incremental=a.incremental, issues=fresh_issues)
    report["notes"] = plan["notes"]
    report["link"] = link.run(store, projects)
    report["stale"] = stale.run(store)
    report["cards"] = cards.build_all(store)
    report["vectors"] = embed.build_vectors(store)
    if repos:
        acc = audit.run(store)
        acc["at"] = started
        store.set_meta("audit", json.dumps(acc))
        report["audit"] = {k: acc[k] for k in ("precision", "recall", "filled_from_ast")}
    errors = {k: v["error"] for k, v in report.get("sources", {}).items() if isinstance(v, dict) and "error" in v}
    # Stored in the graph: what failed and its HTTP status only, never a response body or a tool's output (either can quote
    # page or code text), no URLs or hostnames.
    errors = {k: re.sub(r"\S*://\S*|\b[\w-]+(?:\.[\w-]+)+\b", "<redacted>", re.sub(r"(HTTP \d{3}).*", r"\1", v, flags=re.S).split(": ", 1)[0])[:120]
              for k, v in (errors | report.get("code_errors", {})).items()}
    store.set_meta("source_errors", json.dumps(errors))
    if errors:
        report["degraded"] = True
    store.set_meta("built_at", started)
    store.commit()
    if record:
        report["history"] = history.record(store, started)
    return report


def _cleanup(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)


def guarded(db: Path, a, max_drop: float = 0.3, force: bool = False, min_nodes: int = 50,
            cfg: dict | None = None) -> dict:
    """Build into a copy; publish it only if no source with min_nodes+ nodes shrank by more than
    max_drop. Publishing copies the pages into the live file with SQLite's backup API, so the API
    and MCP server can keep reading it throughout (no file swapped under open connections)."""
    db = Path(db)
    tmp = db.with_suffix(".building.db")
    _cleanup(tmp)
    live = Store(db)
    before = {**counts(live), **edge_counts(live)}
    store = Store(tmp, state=state_path(db))
    try:
        live.db.backup(store.db)
        report = run(store, a, cfg, record=False)
        after = {**counts(store), **edge_counts(store)}
        drops = {k: (v, after.get(k, 0)) for k, v in before.items()
                 if v >= min_nodes and after.get(k, 0) < v * (1 - max_drop)}
        if drops and not force:
            detail = ", ".join(f"{k} {old}->{new}" for k, (old, new) in drops.items())
            raise GuardError(f"refusing to publish: sources or link types shrank more than {max_drop:.0%} ({detail}); "
                             f"the previous graph is untouched. Re-run with --force if this is expected.")
        store.commit()
        store.db.backup(live.db)
        report["history"] = history.record(live)
        report["guard"] = {"before": before, "after": after}
    finally:
        store.close()
        _cleanup(tmp)
        live.close()
    return report


def import_graph(src: Path, db: Path) -> dict:
    """Load a published graph file (e.g. the hub's release asset) into the live graph, in place."""
    s = sqlite3.connect(src)
    live = Store(db)
    try:
        s.backup(live.db)
        if not live.content and live.stores_content():  # an imported file follows the same rule as a build
            live.strip_content()
        return history.record(live)
    finally:
        s.close()
        live.close()
