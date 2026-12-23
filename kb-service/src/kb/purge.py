"""Remove one page's or one user's data from the stores this service owns.

    python -m kb.purge --data <dir> [--graph graph.db] [--vectors vectors.db] [--memory memory.db] --page <page id>
    python -m kb.purge --data <dir> [--memory memory.db] --user <identity>

Dry run unless --apply is given. Prints what it removed (or would remove) and what it cannot reach.
The audit log is never edited: it is hash-chained, and a changed line breaks every line after it.
It holds only hashed identities and page titles, plus the free-text comment of console feedback (docs/DATA_FLOW.md).
Never prints the identity it was given: only its hash prefix.
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path


def _rows(path: Path, sql: str, args: tuple = ()) -> list[tuple]:
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)  # a dry run must not change or create anything
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


def user_files(data: Path, user: str) -> list[Path]:
    """The token files of one user: same name rule as AgentKBLayer._token_file (signed API and console)."""
    name = hashlib.sha256(user.encode()).hexdigest()[:32] + ".json"
    code = name[:-5] + ".code.json"  # kb.web_map.code_token_file: the person's code-host token beside it
    return [p for p in (data / "tokens" / name, data / "console-tokens" / name, data / "console-tokens" / code) if p.exists()]


# The two f-strings that build SQL below only splice in constants and '?' placeholders: bandit B608 is silenced on them.
def purge_user(data: Path, user: str, memory: Path | None, apply: bool) -> tuple[list[str], list[str]]:
    done, cannot = [], []
    verb = "removed" if apply else "would remove"
    for p in user_files(data, user):
        done.append(f"{verb} token file {p.parent.name}/{p.name}")
        if apply:
            p.unlink()
    if memory is None:
        cannot.append("memory store: not given (--memory <file>); the service itself does not create one")
    elif not memory.exists():
        cannot.append(f"memory store {memory}: file not found")
    else:
        from kb.agent_kb_layer import PROFILES
        from kb.memory import MemoryStore, _owner
        owners = {_owner(a, user): a for a in PROFILES}  # memory is owned per (agent, user)
        marks = ",".join("?" * len(owners))
        n = sum(r[0] for t in ("episodes", "facts") for r in _rows(memory, f"SELECT count(*) FROM {t} WHERE owner IN ({marks})", tuple(owners)))  # nosec B608
        done.append(f"{verb} {n} memory rows (episodes and facts, every agent)")
        if apply and n:
            store = MemoryStore(str(memory))
            for agent in owners.values():
                store.forget(agent, user)
    cannot += ["audit log: hash-chained, never edited; holds only a hash of the identity (and any console feedback comment)",
               "in this process's memory (scan cache, replay cache, rate counters, open feedback ids): cleared by a restart",
               "the graph: it holds Confluence authors by their Confluence name, not this identity; purge those at the source"]
    return done, cannot


def purge_page(data: Path, page: str, graph: Path | None, vectors: Path | None, apply: bool) -> tuple[list[str], list[str]]:
    done, cannot = [], []
    verb = "removed" if apply else "would remove"
    if vectors and vectors.exists():
        only = "SELECT key FROM passage WHERE page = ? AND key NOT IN (SELECT key FROM passage WHERE page <> ?)"
        n_map = len(_rows(vectors, "SELECT key FROM passage WHERE page = ?", (page,)))
        n_vec = len(_rows(vectors, only, (page, page)))
        done.append(f"{verb} {n_map} passage mappings and {n_vec} stored vectors used by no other page")
        if apply and n_map:
            db = sqlite3.connect(vectors)
            db.execute(f"DELETE FROM vec WHERE key IN ({only})", (page, page))  # nosec B608
            db.execute("DELETE FROM passage WHERE page = ?", (page,))
            db.commit()
            db.execute("VACUUM")  # freed pages would still hold the deleted bytes
            db.close()
        cannot.append("vectors embedded while answering a question are keyed by text hash only: not tied to a page, so not found here")
    else:
        cannot.append("vector file: not found")
    if graph and graph.exists():
        node = f"conf:{page}"
        n = _rows(graph, "SELECT count(*) FROM nodes WHERE id = ?", (node,))[0][0]
        done.append(f"{verb} graph node {node} ({n} found) and its edges")
        if apply and n:
            try:
                from intelgraph.store import Store
            except ImportError:
                cannot.append("graph node NOT removed: the intelgraph package is not importable here (pip install ./intelgraph). "
                              f"No intelgraph command deletes a node; then run: python -c \"from intelgraph.store import Store; s = Store('{graph}'); "
                              f"s.delete_node('{node}'); s.commit(); s.close()\"")
            else:
                s = Store(graph)
                s.delete_node(node)
                s.commit()
                s.db.execute("INSERT INTO nodes_fts(nodes_fts) VALUES ('optimize')")  # merge the index so the old words go
                s.commit()
                s.db.execute("VACUUM main")
                s.close()
        cannot.append("feature cards built from the page, and a stub node other pages created for it, are not tied to its id")
    else:
        cannot.append("graph file: not found")
    cannot += ["memory store: facts and episodes are keyed by title and URL, not page id: purge by --user",
               "copies outside this data folder: the volume's graph and vector files (the next refresh copies them back), the build job's own store",
               "audit log: hash-chained, never edited; it names the page titles a read returned",
               "in this process's memory (scan cache by content hash): cleared by a restart"]
    return done, cannot


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kb.purge", description=__doc__.split("\n\n")[0])
    p.add_argument("--data", type=Path, required=True, help="the service's KB_DATA_DIR")
    p.add_argument("--graph", type=Path, help="default: <data>/graph.db")
    p.add_argument("--vectors", type=Path, help="default: <data>/vectors.db")
    p.add_argument("--memory", type=Path, help="a MemoryStore file, if one is in use")
    who = p.add_mutually_exclusive_group(required=True)
    who.add_argument("--page", help="a Confluence page id")
    who.add_argument("--user", help="the identity the service sees")
    p.add_argument("--apply", action="store_true", help="delete (default: only list)")
    a = p.parse_args(argv)
    if not a.data.is_dir():
        p.error(f"--data {a.data} is not a folder")
    if a.page:
        done, cannot = purge_page(a.data, a.page, a.graph or a.data / "graph.db", a.vectors or a.data / "vectors.db", a.apply)
        print(f"page {a.page}")
    else:
        done, cannot = purge_user(a.data, a.user, a.memory, a.apply)
        print(f"user {hashlib.sha256(a.user.encode()).hexdigest()[:16]}")
    print("APPLIED\nDone:" if a.apply else "DRY RUN (nothing deleted; add --apply)\nPlan:")
    print("\n".join(f"  {d}" for d in done) or "  nothing found")
    print("Not removed, and why:\n" + "\n".join(f"  {c}" for c in cannot))
    return 0


if __name__ == "__main__":
    sys.exit(main())
