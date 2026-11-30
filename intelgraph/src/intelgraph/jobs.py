"""The central server's background worker: one thread, one queue, so graph writes never collide.

Jobs: ("full",) nightly guarded rebuild of everything; ("poll",) incremental sync of every source;
("repo", name) pull and rebuild one repo; ("jira", key, deleted) / ("conf", id, deleted) /
("pr", full_name, n) / ("jenkins", job, n) / ("gerrit", project, n) / ("chat", json) for single
items from webhooks; ("trace", json) to load a runtime trace. Duplicate pending jobs are dropped.
Item updates are applied in a batch, then the graph is relinked once.
"""
import json
import os
import queue
import subprocess
import threading
import time
import traceback
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from . import alerts, build, cards, history, link, sources, stale
from .config import repo_dir
from .store import Store

ITEM_KINDS = {"jira", "conf", "pr", "jenkins", "gerrit", "chat", "trace"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def git_sync(cfg: dict, repo: dict) -> Path:
    """Clone or fast-forward our own working copy of a configured repo. A `path` repo is used as-is.
    The token (if any) goes in a per-command header, never into the remote URL or git config."""
    d = repo_dir(cfg, repo)
    if repo.get("path"):
        return d
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    auth = []
    token = os.environ.get("GIT_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token and repo["url"].startswith("https://"):
        import base64
        cred = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        auth = ["-c", f"http.extraHeader=Authorization: Basic {cred}"]
    run = lambda *a, cwd=None: subprocess.run(["git", *auth, *a], cwd=cwd, env=env, capture_output=True,  # noqa: E731
                                              text=True, timeout=900)
    if not (d / ".git").is_dir():
        d.parent.mkdir(parents=True, exist_ok=True)
        p = run("clone", "--quiet", "--branch", repo["branch"], repo["url"], str(d))
    else:
        p = run("fetch", "--quiet", "origin", repo["branch"], cwd=d)
        if p.returncode == 0:
            p = run("reset", "--quiet", "--hard", f"origin/{repo['branch']}", cwd=d)
    if p.returncode != 0:
        raise RuntimeError(f"git for {repo['name']} failed: {p.stderr.strip()[-300:]}")
    return d


class Jobs:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.db = Path(cfg["db"])
        self.q: queue.Queue = queue.Queue()
        self.pending: set = set()
        self.lock = threading.Lock()
        self.log: deque = deque(maxlen=200)
        self.running = ""
        self._stop = threading.Event()

    # ---------------------------------------------------------------- queue
    def put(self, job: tuple) -> bool:
        with self.lock:
            if job in self.pending:
                return False
            self.pending.add(job)
        self.q.put(job)
        return True

    def status(self) -> dict:
        with self.lock:
            return {"running": self.running, "pending": [list(j) for j in self.pending], "recent": list(self.log)[-50:]}

    def start(self) -> None:
        threading.Thread(target=self._worker, name="intelgraph-jobs", daemon=True).start()
        threading.Thread(target=self._scheduler, name="intelgraph-schedule", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    # ---------------------------------------------------------------- worker
    def _take_batch(self) -> list[tuple]:
        first = self.q.get()
        batch = [first]
        if first[0] in ITEM_KINDS:  # gather the item updates that arrived together
            time.sleep(1.0)
            while True:
                try:
                    nxt = self.q.get_nowait()
                except queue.Empty:
                    break
                batch.append(nxt)
        with self.lock:
            for j in batch:
                self.pending.discard(j)
        return batch

    def _worker(self) -> None:
        while not self._stop.is_set():
            batch = self._take_batch()
            items = [j for j in batch if j[0] in ITEM_KINDS]
            for job in [j for j in batch if j[0] not in ITEM_KINDS] + ([("items", items)] if items else []):
                started, t0 = _now(), time.time()
                self.running = job[0] if job[0] != "items" else f"{len(items)} item update(s)"
                try:
                    result = self.run(job)
                    ok = True
                except Exception as e:  # a job's failure is logged and alerted; the worker keeps going
                    result, ok = {"error": str(e)[:500], "trace": traceback.format_exc()[-1500:]}, False
                    self._alert([f"intelgraph job {job[0]} failed: {str(e)[:300]}"])
                self.log.append({"job": [str(x)[:120] for x in (job if job[0] != "items" else ("items", len(items)))],
                                 "at": started, "secs": round(time.time() - t0, 1), "ok": ok,
                                 "result": json.loads(json.dumps(result, default=str))})
                self.running = ""

    def run(self, job: tuple) -> dict:
        kind = job[0]
        if kind == "full":
            return self._full()
        if kind == "poll":
            return self._update(build.Args(incremental=True))
        if kind == "repo":
            repo = next((r for r in self.cfg["repos"] if r["name"] == job[1]), None)
            if not repo:
                raise ValueError(f"unknown repo {job[1]!r}")
            if repo.get("remote"):  # read through the GitHub API, no working copy
                return self._update(build.Args(remote=[f"{repo['name']}={repo['github']}@{repo['branch']}"], sources=False))
            d = git_sync(self.cfg, repo)
            return self._update(build.Args(repo=[f"{repo['name']}={d}"], sources=False))
        if kind == "items":
            return self._items(job[1])
        raise ValueError(f"unknown job {kind!r}")

    def _full(self) -> dict:
        errors = {}
        for r in self.cfg["repos"]:
            if r.get("remote"):
                continue
            try:
                git_sync(self.cfg, r)
            except RuntimeError as e:
                errors[r["name"]] = str(e)
        store = Store(self.db)
        before = alerts.snapshot(store)
        store.close()
        a = build.Args(all_config_repos=True, prune=True, incremental=False)
        report = build.guarded(self.db, a, cfg=self.cfg)
        if errors:
            report["git_errors"] = errors
        store = Store(self.db)
        try:
            gold = self.cfg["server"].get("gold")
            if gold and Path(gold).is_file():
                from .evaluate import run as evaluate
                g = evaluate(store, Path(gold))
                store.set_meta("gold_eval", json.dumps({**{k: v for k, v in g.items() if k != "results"},
                                                        "at": _now(), "gold": Path(gold).name}))
                store.commit()
                report["gold"] = {"passed": g["passed"], "total": g["total"]}
                if g["failures"]:
                    self._alert([f"Gold-set check failed after the nightly build: "
                                 + ", ".join(f["id"] for f in g["failures"][:10])])
            self._alert(alerts.after_build(store, report, before))
        finally:
            store.close()
        return _brief(report)

    def _update(self, a) -> dict:
        store = Store(self.db)
        try:
            before = alerts.snapshot(store)
            report = build.run(store, a, self.cfg)
            self._alert(alerts.after_build(store, report, before))
            return _brief(report)
        finally:
            store.close()

    def _items(self, items: list[tuple]) -> dict:
        store = Store(self.db)
        try:
            before = alerts.snapshot(store)
            projects = build.known_projects(store, ",".join(self.cfg.get("project_keys", [])))
            done, msgs = [], []
            for job in items:
                try:
                    done.append(self._item(store, job, projects, msgs))
                except (RuntimeError, KeyError, ValueError) as e:
                    done.append(f"{job[0]} {job[1] if len(job) > 1 else ''}: {e}"[:300])
            report = {"items": done, "link": link.run(store, projects), "stale": stale.run(store),
                      "cards": cards.build_all(store)}
            report["history"] = history.record(store)
            self._alert(msgs + alerts.after_build(store, report, before))
            return report
        finally:
            store.close()

    def _item(self, store: Store, job: tuple, projects: set, msgs: list) -> str:
        kind = job[0]
        if kind == "jira":
            return sources.jira_issue(store, self.cfg, job[1], job[2])
        if kind == "conf":
            return sources.confluence_page(store, self.cfg, job[1], job[2])
        if kind == "pr":
            return sources.github_pr(store, self.cfg, job[1], int(job[2]), projects)
        if kind == "jenkins":
            out = sources.jenkins_build(store, self.cfg, job[1], int(job[2]), projects)
            if m := alerts.failed_build(store, f"build:{job[1]}#{int(job[2])}"):
                msgs.append(m)
            return out
        if kind == "gerrit":
            return sources.gerrit_change(store, self.cfg, job[1], int(job[2]), projects)
        if kind == "chat":
            return sources.chat_message(store, json.loads(job[1]), projects)
        if kind == "trace":
            from .calls import load_trace
            return json.dumps(load_trace(store, json.loads(job[1])))
        raise ValueError(f"unknown item {kind!r}")

    def _alert(self, msgs: list[str]) -> None:
        url = os.environ.get(self.cfg["server"].get("alert_webhook_env", "INTELGRAPH_ALERT_WEBHOOK"), "")
        if url and msgs:
            try:
                alerts.send("\n".join(f"• {m}" for m in msgs[:20]), url)
            except RuntimeError as e:
                self.log.append({"job": ["alert"], "at": _now(), "ok": False, "result": {"error": str(e)[:300]}})

    # ---------------------------------------------------------------- schedule
    def _scheduler(self) -> None:
        srv = self.cfg["server"]
        hh, mm = (int(x) for x in str(srv.get("nightly", "02:00")).split(":"))
        poll = int(srv.get("poll_minutes", 15)) * 60
        last_poll, last_full_day = time.time(), None
        s = Store(self.db)
        empty = not s.get_meta("built_at")
        s.close()
        if empty:
            self.put(("full",))
            last_full_day = datetime.now(timezone.utc).date()
        while not self._stop.wait(20):
            now = datetime.now(timezone.utc)
            if (now.hour, now.minute) >= (hh, mm) and last_full_day != now.date():
                self.put(("full",))
                last_full_day = now.date()
            if poll and time.time() - last_poll >= poll:
                self.put(("poll",))
                last_poll = time.time()


def _brief(report: dict) -> dict:
    """A job log entry: counts and errors, not the whole report."""
    keep = {}
    for k, v in report.items():
        if k in ("notes",):
            continue
        keep[k] = v if not isinstance(v, (list, dict)) or len(json.dumps(v, default=str)) < 400 else "…"
    return keep
