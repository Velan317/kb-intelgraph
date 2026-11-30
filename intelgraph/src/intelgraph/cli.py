"""intelgraph CLI. Every source module can run on its own; `build` runs whichever are given, then links.

  intelgraph build --repo ../payments --jira-json issues.json --confluence-json pages.json
  intelgraph build --repo . --jira-url https://x.atlassian.net --jql 'project = PAY' --space ENG --incremental --guard
  intelgraph build --config intelgraph.toml --guard          # every configured repo and source
  intelgraph features | card F | search TEXT | path A B | impact NODE | source NODE | draft F
  intelgraph owners NODE | changes --since 2026-11-01 | stale | accuracy | review --mode sample
  intelgraph pr-check --title "PAY-1: x" --branch feature/x       # exit 1 without a Jira key
  intelgraph pr-impact --repo . --base origin/main [--alert]        # markdown for a PR comment
  intelgraph eval gold.json --min-precision 0.8                     # exit 1 on any failed check
  intelgraph feedback export > feedback.json | feedback add SRC DST REL confirm|reject [note]
  intelgraph tune --target 0.9                                      # thresholds from verdicts
  intelgraph trace --repo . --out trace.json -- pytest -q           # record real calls
  intelgraph drafts list | propose FEATURE | decide ID approve|reject
  intelgraph serve            # MCP over stdio (one person)
  intelgraph ui               # the map, on http://127.0.0.1:8740 (one person)
  intelgraph central --config intelgraph.toml   # team server: map, API, MCP, webhooks, scheduler
  intelgraph user add NAME --config intelgraph.toml --role review [--allow code:,jira:PAY]
"""
import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from . import build as builder
from . import generate, query
from .store import Store

DEFAULT_DB = Path(os.environ.get("INTELGRAPH_DB", Path.home() / ".intelgraph" / "graph.db"))
known_projects = builder.known_projects  # kept for callers of the old location


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="intelgraph")
    p.add_argument("--db", type=Path, default=None, help=f"graph file (default {DEFAULT_DB}, or the config's db)")
    p.add_argument("--config", type=Path, default=os.environ.get("INTELGRAPH_CONFIG"), help="central TOML config")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="load sources, link, build feature cards")
    b.add_argument("--repo", action="append", help="code repo PATH or NAME=PATH (repeatable)")
    b.add_argument("--jira-url", default=os.environ.get("ATLASSIAN_URL", ""), help="https://<site>.atlassian.net")
    b.add_argument("--jql", help="live Jira: issues to load")
    b.add_argument("--jira-json", help="offline Jira: issues JSON export")
    b.add_argument("--space", help="live Confluence: space key")
    b.add_argument("--confluence-json", help="offline Confluence: pages JSON export")
    b.add_argument("--project-keys", default="", help="Jira project keys to recognise in commits, e.g. PAY,OPS")
    b.add_argument("--incremental", action="store_true", help="fetch only items updated since the last sync")
    b.add_argument("--feedback", help="import link verdicts from a JSON export before linking")
    b.add_argument("--prune", action="store_true", help="drop repos from the graph that are not in this build")
    b.add_argument("--guard", action="store_true", help="build into a copy; publish only if no source shrank badly")
    b.add_argument("--max-drop", type=float, default=0.3)
    b.add_argument("--force", action="store_true", help="publish even if the guard trips")
    b.add_argument("--check-calls", action=argparse.BooleanOptionalAction, default=None,
                   help="check and complete call links with Jedi (default: on when jedi is installed)")
    b.add_argument("--no-authors", dest="authors", action="store_false",
                   help="skip blame (who wrote / last changed each function); faster")
    b.add_argument("--remote", action="append", default=[],
                   help="map a GitHub repo through the API, no clone: [NAME=]OWNER/REPO[@BRANCH] (needs GITHUB_TOKEN)")
    b.add_argument("--traces", action="append", default=[], help="runtime trace JSON from `intelgraph trace`")
    b.add_argument("--no-sources", dest="sources", action="store_false", help="with --config: code only")
    sub.add_parser("features", help="list features")
    for name, args in (("card", ["feature"]), ("search", ["text"]), ("path", ["a", "b"]),
                       ("impact", ["node"]), ("source", ["node"]), ("draft", ["feature"]), ("owners", ["node"])):
        sp = sub.add_parser(name)
        for arg in args:
            sp.add_argument(arg)
    ch = sub.add_parser("changes", help="what changed in a time window")
    for flag in ("--since", "--until", "--repo", "--src-repo", "--dst-repo"):
        ch.add_argument(flag, default="")
    sub.add_parser("stale", help="spec pages whose code changed since they were edited")
    sub.add_parser("accuracy", help="how accurate the graph is: audits, traces, gold set, reviews")
    rv = sub.add_parser("review", help="inferred links worth checking")
    rv.add_argument("--mode", choices=["boundary", "sample"], default="boundary")
    rv.add_argument("--limit", type=int, default=20)
    tu = sub.add_parser("tune", help="derive matching thresholds from reviewer verdicts")
    tu.add_argument("--target", type=float, default=0.9)
    tu.add_argument("--min-reviews", type=int, default=20)
    pc = sub.add_parser("pr-check", help="fail unless the PR title or branch names a Jira key")
    pc.add_argument("--title", default=os.environ.get("PR_TITLE", ""))
    pc.add_argument("--branch", default=os.environ.get("PR_BRANCH", ""))
    pc.add_argument("--project-keys", default="")
    pi = sub.add_parser("pr-impact", help="markdown impact report for a PR")
    pi.add_argument("--repo", default=".")
    pi.add_argument("--base", required=True)
    pi.add_argument("--head", default="HEAD")
    pi.add_argument("--alert", action="store_true", help="also post to INTELGRAPH_ALERT_WEBHOOK if it reaches other repos or epics")
    pi.add_argument("--pr", default=os.environ.get("PR_NUMBER", ""))
    ev = sub.add_parser("eval", help="check the graph against a gold set")
    ev.add_argument("gold")
    ev.add_argument("--min-precision", type=float, default=0.0)
    fb = sub.add_parser("feedback", help="export or record link verdicts")
    fb.add_argument("action", choices=["export", "add"])
    fb.add_argument("args", nargs="*", help="for add: SRC DST REL confirm|reject [note]")
    tr = sub.add_parser("trace", help="run a command (e.g. pytest) and record which functions call which")
    tr.add_argument("--repo", default=".")
    tr.add_argument("--out", default="intelgraph-trace.json")
    tr.add_argument("--package", action="append", default=[], help="also record calls into this installed package")
    tr.add_argument("command", nargs=argparse.REMAINDER, help="-- pytest -q")
    dr = sub.add_parser("drafts", help="drafts for Jira/Confluence: list, propose, approve or reject")
    dr.add_argument("action", choices=["list", "propose", "decide"])
    dr.add_argument("args", nargs="*", help="propose FEATURE | decide ID approve|reject")
    ig = sub.add_parser("import-graph", help="load a published graph file into the live graph in place")
    ig.add_argument("file")
    sub.add_parser("serve", help="MCP server over stdio")
    u = sub.add_parser("ui", help="open the map in a browser (localhost only)")
    u.add_argument("--port", type=int, default=8740)
    u.add_argument("--no-browser", action="store_true")
    sub.add_parser("central", help="team server: map, API, MCP, webhooks and scheduler (needs --config)")
    us = sub.add_parser("user", help="manage central-server users (needs --config)")
    us.add_argument("action", choices=["add", "list", "remove"])
    us.add_argument("name", nargs="?")
    us.add_argument("--allow", default="", help="acl prefixes this person may see, e.g. code:,jira:PAY (empty = all)")
    us.add_argument("--role", default="read", help="comma list of read, review, approve, admin")
    return p


def _cfg(a) -> dict | None:
    if not a.config:
        return None
    from .config import load
    return load(a.config)


def _print(out) -> None:
    print("\n".join(out) if isinstance(out, list) and all(isinstance(x, str) for x in out)
          else json.dumps(out, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    a = parser().parse_args(argv)
    try:
        cfg = _cfg(a)
    except (OSError, ValueError) as e:
        print(f"error: config: {e}", file=sys.stderr)
        return 2
    a.db = Path(a.db or (cfg["db"] if cfg else DEFAULT_DB))
    if a.cmd == "central":
        if not cfg:
            print("error: central needs --config", file=sys.stderr)
            return 2
        from .server import run
        run(cfg)
        return 0
    if a.cmd == "user":
        from .users import Users
        if not cfg or not cfg["server"].get("users"):
            print("error: user needs --config with server.users set", file=sys.stderr)
            return 2
        users = Users(cfg["server"]["users"])
        try:
            if a.action == "add":
                token = users.add(a.name, [x.strip() for x in a.allow.split(",") if x.strip()],
                                  [x.strip() for x in a.role.split(",") if x.strip()])
                print(f"token for {a.name} (shown once; store it in a secret manager):\n{token}")
            elif a.action == "remove":
                print("removed" if users.remove(a.name) else "no such user")
            else:
                _print(users.list())
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        return 0
    if a.cmd == "ui":
        from .ui import serve as serve_ui
        serve_ui(a.db, a.port, not a.no_browser)
        return 0
    if a.cmd == "serve":
        from .mcp_server import serve
        serve(a.db)
        return 0
    if a.cmd == "trace":
        from .calls import record
        cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
        if not cmd:
            print("error: give the command to run after --, e.g. -- pytest -q", file=sys.stderr)
            return 2
        code = record(Path(a.repo), Path(a.out), cmd, a.package)
        print(f"trace written to {a.out} (command exit code {code})", file=sys.stderr)
        return code
    if a.cmd == "pr-check":
        from .ci import pr_check
        projects = {k.strip() for k in a.project_keys.split(",") if k.strip()}
        ok, _, msg = pr_check(a.title, a.branch, projects or None)
        print(msg if ok else f"::error title=Missing Jira key::{msg}")
        return 0 if ok else 1
    if a.cmd == "import-graph":
        _print(builder.import_graph(Path(a.file), a.db))
        return 0
    if a.cmd == "build" and (a.guard or cfg):
        a.all_config_repos = bool(cfg) and not a.repo and not a.remote
        try:
            if a.guard:
                out = builder.guarded(a.db, a, a.max_drop, a.force, cfg=cfg)
            else:
                s = Store(a.db)
                try:
                    out = builder.run(s, a, cfg)
                finally:
                    s.close()
        except (builder.GuardError, RuntimeError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2 if isinstance(e, builder.GuardError) else 1
        _print(out)
        return 0

    from .api import App
    store = Store(a.db)
    app = App(a.db, cfg, store=store)  # the shared API over this connection, as the local user
    get = lambda path, **args: app.call("GET", path, args, None)  # noqa: E731
    try:
        if a.cmd == "build":
            out = builder.run(store, a)
        elif a.cmd == "features":
            out = [f"{f['id']}  {'DRAFT ' if f['draft'] else ''}{f['label']}" for f in get("/api/features")]
        elif a.cmd == "card":
            print(get("/api/card", id=a.feature)["card"])
            return 0
        elif a.cmd == "search":
            out = [f"{n['id']}  [{n['kind']}] {n['label'][:80]}" for n in store.search(a.text) if query.allowed(n)]
        elif a.cmd == "path":
            out = [f"{e['src']} -{e['rel']}-> {e['dst']} [{e['prov']}]" for e in query.path(store, a.a, a.b)]
        elif a.cmd == "impact":
            out = query.impact(store, a.node)
        elif a.cmd == "source":
            print(query.source(store, a.node))
            return 0
        elif a.cmd == "owners":
            out = get("/api/owners", id=a.node)
        elif a.cmd == "changes":
            out = get("/api/changes", since=a.since, until=a.until, repo=a.repo, src_repo=a.src_repo, dst_repo=a.dst_repo)
        elif a.cmd == "stale":
            out = get("/api/stale")
        elif a.cmd == "accuracy":
            out = get("/api/accuracy")
        elif a.cmd == "review":
            out = get("/api/review", mode=a.mode, limit=str(a.limit))
        elif a.cmd == "tune":
            from .link import tune
            out = tune(store, a.target, a.min_reviews)
        elif a.cmd == "pr-impact":
            from .ci import pr_impact
            repo = Path(a.repo).resolve()
            md = pr_impact(store, repo, repo.name, a.base, a.head)
            print(md)
            if a.alert:
                from .alerts import pr_alert, send
                if msg := pr_alert(md, repo.name, a.pr):
                    send(msg)
            return 0
        elif a.cmd == "eval":
            from .evaluate import run as evaluate
            out = evaluate(store, Path(a.gold))
            print(json.dumps({k: v for k, v in out.items() if k != "results"}, indent=2))
            store.set_meta("gold_eval", json.dumps({**out, "at": builder.now(), "gold": Path(a.gold).name}))
            store.commit()
            low = out["precision"] is not None and out["precision"] < a.min_precision
            return 1 if out["failures"] or low else 0
        elif a.cmd == "feedback":
            if a.action == "export":
                out = store.feedback()
            else:
                if len(a.args) < 4:
                    raise KeyError("feedback add needs SRC DST REL confirm|reject [note]")
                from .link import record_feedback
                record_feedback(store, *a.args[:4], by=getpass.getuser(), note=" ".join(a.args[4:]))
                from . import cards
                cards.build_all(store)
                out = {"recorded": a.args[:4]}
        elif a.cmd == "drafts":
            if a.action == "list":
                out = get("/api/drafts")
            elif a.action == "propose" and a.args:
                out = app.call("POST", "/api/drafts", {"feature": a.args[0]}, None)
            elif a.action == "decide" and len(a.args) == 2:
                out = app.call("POST", "/api/drafts/decide", {"id": a.args[0], "verdict": a.args[1]}, None)
            else:
                raise ValueError("drafts propose FEATURE | drafts decide ID approve|reject")
        else:
            out = generate.draft(store, a.feature)
    except (RuntimeError, LookupError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        store.close()
    _print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
