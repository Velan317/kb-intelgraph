"""Operations helpers for the volume: graph history and rollback, freshness check, audit retention, token expiry.

    python -m kb.ops_checks --volume <dir> --max-age-hours 3 [--sources-scope <scope>]   stale/missing graph or token near expiry: exit 1
    python -m kb.ops_checks --volume <dir> --restore ""                                   list kept versions
    python -m kb.ops_checks --volume <dir> --restore graph-20261208T091500Z.db            publish that version as graph.db
                                                                                          (and graph.state.db of the same build, if kept)
    python -m kb.ops_checks --archive-audit <audit dir> [--retention-days 365]            move old, verified audit files to archive/
    python -m kb.ops_checks --audit-alerts <audit dir> [kb.audit_alerts options]          the alert check over the volume's audit files

Every function takes a plain directory (a Unity Catalog volume is one under /Volumes on job compute), so tests use a temp dir.
Prints JSON, never a secret or a user identity. Stdlib only at import: build_graph imports this in an environment without
the service's dependencies.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HISTORY = "history"
STAMP = "%Y%m%dT%H%M%SZ"
VERSION = re.compile(r"(.+)-(\d{8}T\d{6}Z)(\.[A-Za-z]+)")
# <app>-audit-YYYYMMDD.jsonl (old) or <app>-audit-YYYYMMDD-HHMMSS-<id>.jsonl (one file per app start)
AUDIT = re.compile(r".*audit-(\d{8})(?:-[0-9A-Za-z-]+)?\.jsonl")
STATE = "graph.state.db"  # intelgraph's side file: reviewer verdicts, drafts, the snapshot the change history diffs against
MIN_RETENTION_DAYS = 30
TOKEN_META_KEY = "atlassian-token-meta"
WARN_DAYS = 14


def keep_default() -> int:
    return int(os.environ.get("KB_HISTORY_KEEP", "10"))


# -- 1. graph / vector history and rollback
def versions(volume: Path, name: str) -> list[Path]:
    """Kept copies of <name>, newest first."""
    stem, suffix = Path(name).stem, Path(name).suffix
    found = [p for p in (Path(volume) / HISTORY).glob(f"{stem}-*{suffix}")
             if (m := VERSION.fullmatch(p.name)) and m[1] == stem and m[3] == suffix]
    return sorted(found, reverse=True)  # the stamp sorts as text


def snapshot(volume: Path, name: str, keep: int | None = None, now: datetime | None = None) -> Path | None:
    """Copy the published <volume>/<name> into history/ (stamped with now), then keep only the newest `keep`.
    None when nothing is published yet. Call it BEFORE overwriting the file; it raises OSError if the copy fails."""
    volume, keep = Path(volume), keep_default() if keep is None else keep
    src = volume / name
    if not src.exists():
        return None
    hist = volume / HISTORY
    hist.mkdir(exist_ok=True)
    dest = hist / f"{src.stem}-{(now or datetime.now(timezone.utc)).strftime(STAMP)}{src.suffix}"
    tmp = dest.with_name(dest.name + ".part")
    shutil.copyfile(src, tmp)
    os.replace(tmp, dest)
    for old in versions(volume, name)[max(keep, 1):]:
        old.unlink()
    return dest


def stores_content(path: Path) -> bool:
    """Does this graph file hold more than the map (Rule 1: only the map may be stored)? Read on a private copy, because
    opening a graph writes beside it. A file that is not a SQLite database holds no graph at all: False."""
    import sqlite3
    from intelgraph.store import Store  # not at import: see the module note
    with tempfile.TemporaryDirectory() as d:
        copy = Path(d) / "g.db"
        shutil.copyfile(path, copy)
        try:
            s = Store(copy)
        except sqlite3.DatabaseError:
            return False
        try:
            return s.stores_content()
        finally:
            s.close()


def fold_wal(*paths: Path) -> None:
    """Fold each SQLite file's write-ahead log into the file itself, so uploading the one file is complete and consistent.
    The state file is a database of its own (attached by intelgraph, with its own WAL), so it needs this as much as the graph."""
    import sqlite3
    for p in paths:
        con = sqlite3.connect(p)
        try:
            busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        finally:
            con.close()
        if busy:
            raise OSError(f"{Path(p).name} is in use: its log could not be folded in")


def paired_state(version: str) -> str:
    """The state file kept for the same build as this graph version ('' for anything but a graph version)."""
    m = VERSION.fullmatch(version)
    return f"{Path(STATE).stem}-{m[2]}{m[3]}" if m and m[1] + m[3] == "graph.db" else ""


def restore(volume: Path, version: str) -> Path:
    """Publish a kept version (file name from `versions`) as its original name; the file it replaces is kept first.
    A graph version also restores the state file kept for the same build, when there is one (the pair shares the stamp)."""
    volume = Path(volume)
    m = VERSION.fullmatch(version)
    if not m or not (volume / HISTORY / version).is_file():
        raise ValueError(f"no such kept version: {version!r}")
    pair = paired_state(version)
    if m[1] + m[3] == "graph.db" and stores_content(volume / HISTORY / version):
        raise ValueError(f"{version} stores page, ticket or code content (built before map only): it cannot be published again; "
                         "rebuild instead")
    names = [(m[1] + m[3], version)] + ([(STATE, pair)] if pair and (volume / HISTORY / pair).is_file() else [])
    now = datetime.now(timezone.utc)  # one stamp: the files this restore replaces are kept as a pair too
    content = (volume / "graph.db").is_file() and stores_content(volume / "graph.db")
    for name, _ in names:
        if not content:  # a published graph with content is replaced, never kept in history
            snapshot(volume, name, now=now)
    for name, src in names:
        tmp = volume / (name + ".part")
        shutil.copyfile(volume / HISTORY / src, tmp)
        os.replace(tmp, volume / name)  # one rename: the app sees the old file or the new one
    return volume / names[0][0]


# -- 3. freshness
def stale(volume: Path, max_age_hours: float, now: float | None = None) -> list[str]:
    """Problems with the published graph: missing, or older than the limit. Empty = fine."""
    path = Path(volume) / "graph.db"
    if not path.exists():
        return ["graph.db is not published"]
    age = ((now or time.time()) - path.stat().st_mtime) / 3600
    return [f"graph.db is {age:.1f} hours old (limit {max_age_hours:g})"] if age > max_age_hours else []


# -- 5. token expiry (the stored meta is {"saved_at": iso, "expires": "YYYY-MM-DD"})
def read_meta(store) -> dict:
    try:
        meta = json.loads(store._read(TOKEN_META_KEY) or "{}")
    except ValueError:
        return {}
    return meta if isinstance(meta, dict) else {}


def write_meta(store, meta: dict | None) -> None:
    store._write(TOKEN_META_KEY, json.dumps(meta) if meta else None)


def token_status(meta: dict, now: datetime | None = None, auth_failed: bool = False) -> dict:
    """Days left (None when no expiry was entered) and a warning under WARN_DAYS, past it, or after an auth-rejected test."""
    today = (now or datetime.now(timezone.utc)).date()
    exp = meta.get("expires") or None
    try:
        days = (date.fromisoformat(exp) - today).days if exp else None
    except (TypeError, ValueError):
        return {"saved_at": meta.get("saved_at"), "expires": None, "days_left": None,
                "warning": "The stored token expiry is unreadable. Enter the date again."}
    warning = ""
    if days is not None and days < 0:
        warning = f"The Atlassian token expired on {exp}. Create a new one and save it here."
    elif days is not None and days < WARN_DAYS:
        warning = f"The Atlassian token expires in {days} day{'s' if days != 1 else ''} ({exp}). Create a new one and save it here."
    elif auth_failed:
        warning = "The last connection test was rejected by Atlassian: the token may have expired or been revoked."
    return {"saved_at": meta.get("saved_at"), "expires": exp, "days_left": days, "warning": warning}


# -- 4. audit retention
def archive_audit(live: Path, days: int = 365, now: datetime | None = None) -> dict:
    """Move audit files dated more than `days` ago from `live` into live/archive/, after verifying each hash chain.
    A file that fails verification, or whose archive name is taken, stays where it is and is reported in `refused`."""
    if days < MIN_RETENTION_DAYS:
        raise ValueError(f"retention cannot be under {MIN_RETENTION_DAYS} days")
    from kb.audit_log import ChainIntegrityError, HashChainLogger
    live = Path(live)
    cutoff = (now or datetime.now(timezone.utc)).date() - timedelta(days=days)
    moved, refused = [], []
    for p in sorted(live.glob("*.jsonl")):
        m = AUDIT.fullmatch(p.name)
        try:
            if not m or datetime.strptime(m[1], "%Y%m%d").date() >= cutoff:
                continue
        except ValueError:
            continue  # not a real date: not ours to move
        try:
            HashChainLogger(p).verify()
        except (ChainIntegrityError, ValueError, KeyError):
            refused.append(p.name)
            continue
        dest = live / "archive" / p.name
        if dest.exists():
            refused.append(p.name)
            continue
        dest.parent.mkdir(exist_ok=True)
        shutil.move(p, dest)
        moved.append(p.name)
    return {"moved": moved, "refused": refused}


def audit_alerts(audit_dir: Path, rest: list[str]) -> int:
    """The app uploads <app>-audit-YYYYMMDD[-<start id>].jsonl; kb.audit_alerts reads audit-*.jsonl in one folder.
    Link each uploaded file into a temp folder under a unique audit-<date>-<n>.jsonl name and run the check there."""
    from kb import audit_alerts as aa
    files = [p for p in Path(audit_dir).glob("*audit-*.jsonl") if AUDIT.fullmatch(p.name)]
    if not files:
        print(json.dumps({"error": "no audit files found", "dir": str(audit_dir)}))
        return 1  # fail closed: a running app always has today's file
    with tempfile.TemporaryDirectory() as tmp:
        for i, p in enumerate(sorted(files)):  # several files per day (one per app start, plus old-style names)
            (Path(tmp) / f"audit-{AUDIT.fullmatch(p.name)[1]}-{i:04d}.jsonl").symlink_to(p.resolve())
        return aa.main(["--data", tmp, *rest])


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="kb.ops_checks")
    ap.add_argument("--volume", type=Path)
    ap.add_argument("--max-age-hours", type=float, default=3)
    ap.add_argument("--sources-scope", default="")
    ap.add_argument("--restore", default=None, help='version file name; "" lists the kept versions')
    ap.add_argument("--archive-audit", type=Path)
    ap.add_argument("--retention-days", type=int, default=365)
    ap.add_argument("--audit-alerts", type=Path)
    a, rest = ap.parse_known_args(argv)
    if a.audit_alerts:
        return audit_alerts(a.audit_alerts, rest)
    if rest:
        ap.error("unknown arguments: " + " ".join(rest))
    if a.archive_audit:
        if a.retention_days < MIN_RETENTION_DAYS:
            ap.error(f"--retention-days cannot be under {MIN_RETENTION_DAYS}")
        out = archive_audit(a.archive_audit, a.retention_days)
        print(json.dumps(out, indent=2))
        return 1 if out["refused"] else 0
    if not a.volume:
        ap.error("--volume is required")
    if a.restore is not None:
        if a.restore:
            try:
                print("published", restore(a.volume, a.restore).name, "from", a.restore)
            except ValueError as exc:
                print(f"refused: {exc}", file=sys.stderr)
                return 1
            if (pair := paired_state(a.restore)):
                kept = (a.volume / HISTORY / pair).is_file()
                print(f"published {STATE} from {pair}" if kept else f"graph only: no {pair} was kept, so {STATE} is unchanged")
        else:
            print(json.dumps({n: [p.name for p in versions(a.volume, n)] for n in ("graph.db", STATE, "vectors.db")}, indent=2))
        return 0
    problems = stale(a.volume, a.max_age_hours)
    token = {}
    if a.sources_scope:  # same store the Settings page writes; needs READ on the scope
        from kb.settings_store import SettingsStore
        with tempfile.TemporaryDirectory() as tmp:
            token = token_status(read_meta(SettingsStore(Path(tmp), a.sources_scope)))
        if token["warning"]:
            problems.append(token["warning"])
    print(json.dumps({"ok": not problems, "problems": problems, "token": token}, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
