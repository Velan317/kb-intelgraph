"""SQLite graph store: nodes, edges with provenance, full-text search, feature cards.

Node ids are namespaced by source: code:, file:, repo:, community:, jira:, conf:, git:, feature:,
pr:, build:, change:, msg:, person:.
Every edge says where it came from: EXTRACTED (read from the source) or INFERRED (worked out,
with a confidence and the evidence behind it).

Two files: the graph (derived, rebuildable, safe to replace) and its state file
(<graph>.state.db: reviewer verdicts, drafts awaiting approval, change history). Rebuilds and
published graphs never touch the state file, so human work is never lost to a rebuild.

Map only, by default: a node keeps its id, kind, title or name, path, links and attributes, never a page body, ticket
description, commit/PR/review/chat body or code comment (see map_form). Readers fetch content live. Storing bodies is an
explicit opt-in for a private local graph (Store(content=True) or INTELGRAPH_STORE_CONTENT=1), refused on Databricks.
"""
import json
import os
import sqlite3
from pathlib import Path

FTS = "CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5 (id UNINDEXED, label, text, tokenize='porter unicode61')"
SCHEMA = FTS + """;
CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, label TEXT NOT NULL, text TEXT NOT NULL DEFAULT '',
    acl TEXT NOT NULL DEFAULT '', attrs TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS edges (
    src TEXT NOT NULL, dst TEXT NOT NULL, rel TEXT NOT NULL,
    prov TEXT NOT NULL CHECK (prov IN ('EXTRACTED', 'INFERRED')),
    conf REAL NOT NULL DEFAULT 1.0, evidence TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (src, dst, rel)
);
CREATE INDEX IF NOT EXISTS edges_dst ON edges (dst);
CREATE INDEX IF NOT EXISTS edges_rel ON edges (rel);
CREATE INDEX IF NOT EXISTS nodes_kind ON nodes (kind);
CREATE TABLE IF NOT EXISTS vectors (id TEXT PRIMARY KEY, h TEXT NOT NULL, vec BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS cards (feature_id TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS st.feedback (
    src TEXT NOT NULL, dst TEXT NOT NULL, rel TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('confirm', 'reject')),
    by TEXT NOT NULL, at TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    conf REAL, method TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'manual',
    PRIMARY KEY (src, dst, rel)
);
CREATE TABLE IF NOT EXISTS st.drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, feature TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'proposed'
        CHECK (status IN ('proposed', 'approved', 'rejected', 'published', 'failed')),
    proposed_by TEXT NOT NULL, proposed_at TEXT NOT NULL,
    decided_by TEXT NOT NULL DEFAULT '', decided_at TEXT NOT NULL DEFAULT '', result TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS st.snap_nodes (id TEXT PRIMARY KEY, kind TEXT, label TEXT);
CREATE TABLE IF NOT EXISTS st.snap_edges (src TEXT, dst TEXT, rel TEXT, PRIMARY KEY (src, dst, rel));
CREATE TABLE IF NOT EXISTS st.changes (
    at TEXT NOT NULL, op TEXT NOT NULL CHECK (op IN ('add', 'remove')), what TEXT NOT NULL,
    a TEXT NOT NULL, b TEXT NOT NULL DEFAULT '', rel TEXT NOT NULL DEFAULT '', label TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS st.changes_at ON changes (at);
"""
FEEDBACK_COLS = ("src", "dst", "rel", "verdict", "by", "at", "note", "conf", "method", "mode")


CONTENT_LABELS = ("review", "message", "rationale")  # kinds whose label is cut from the body (or a code comment), not a name
HEADINGS, HEADING_CHARS = 60, 120  # a page's own section headings are map data, within these caps
# Headings written before this rule could hold "#" comment lines from code blocks; a graph without the mark cannot vouch for them.
HEADINGS_RULE = "2"
HAS_HEADINGS = "SELECT 1 FROM nodes WHERE attrs LIKE '%\"headings\"%' LIMIT 1"


def map_headings(hs) -> list[dict]:
    """A page's section headings as map data: at most HEADINGS of {"text", "anchor"}, each at most HEADING_CHARS on one line.
    A longer "heading" is dropped, never cut, so body text cannot pass as one."""
    out = []
    for h in hs if isinstance(hs, list) else []:
        t, a = (h.get("text"), h.get("anchor", "")) if isinstance(h, dict) else (None, "")
        if isinstance(t, str) and isinstance(a, str) and t.strip() and len(t) <= HEADING_CHARS and len(a) <= HEADING_CHARS \
                and "\n" not in t + a:
            out.append({"text": t, "anchor": a})
    return out[:HEADINGS]


def _headings_off(attrs: dict) -> bool:
    return "headings" in attrs and map_headings(attrs["headings"]) != attrs["headings"]


def on_databricks() -> bool:
    """Databricks job compute sets DATABRICKS_RUNTIME_VERSION; a Databricks App (and anything it starts) DATABRICKS_APP_NAME."""
    return bool(os.environ.get("DATABRICKS_RUNTIME_VERSION") or os.environ.get("DATABRICKS_APP_NAME"))


def map_form(kind: str, label: str, text: str, attrs: dict) -> tuple[str, str]:
    """(label, text) as map data only. A kind whose label is a cut of its body gets a neutral label (kind and place); text
    keeps only the lines that are the label or one of the node's attribute values (title, name, path, space name), so a
    body never passes, whatever loader wrote it."""
    if kind in CONTENT_LABELS:
        where = attrs.get("source_file") or attrs.get("path") or attrs.get("channel") or ""
        label = f"{kind} {where}:{attrs['line']}" if where and attrs.get("line") else f"{kind} {where}".strip()
    keep = {label} | {v for v in attrs.values() if isinstance(v, str) and v} | {h["text"] for h in map_headings(attrs.get("headings"))}
    return label, "\n".join(ln for ln in text.split("\n") if ln in keep)


def state_path(db: Path) -> Path:
    db = Path(db)
    return db.with_name(db.stem + ".state.db")


class Store:
    def __init__(self, path: str | Path, state: str | Path | None = None, content: bool = False):
        self.path = Path(path)
        # Never on Databricks, whatever the caller or a config asks: fail closed.
        self.content = (content or os.environ.get("INTELGRAPH_STORE_CONTENT") == "1") and not on_databricks()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # MCP and the job worker call from other threads; SQLite itself serialises access.
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=60)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")  # readers (API, MCP) never block the builder
        self.db.executescript(SCHEMA)
        self._migrate_fts()
        self.state = Path(state) if state else state_path(self.path)
        self.db.execute("ATTACH DATABASE ? AS st", (str(self.state),))
        self.db.execute("PRAGMA st.journal_mode=WAL")
        self.db.executescript(STATE_SCHEMA)
        self._migrate_feedback()
        if not self._headings_vouched() and not self.db.execute(HAS_HEADINGS).fetchone():
            self.set_meta("headings_rule", HEADINGS_RULE)  # nothing written under an older rule
        self.db.commit()

    def _headings_vouched(self) -> bool:
        row = self.db.execute("SELECT value FROM meta WHERE key='headings_rule'").fetchone()
        return bool(row) and row[0] == HEADINGS_RULE

    def _migrate_fts(self) -> None:
        """Rebuild the text index once for graphs built before stemming ("retries" now finds "retry")
        or before index rows shared the node's rowid (what makes replacing a node O(1), see add_node)."""
        sql = self.db.execute("SELECT sql FROM sqlite_master WHERE name='nodes_fts'").fetchone()[0]
        aligned = self.db.execute("SELECT value FROM meta WHERE key='fts_rowid'").fetchone()
        if "porter" not in sql or not aligned:  # one transaction: a failure leaves the old index, never an empty one
            self.db.executescript(f"BEGIN; DROP TABLE nodes_fts; {FTS}; "
                                  "INSERT INTO nodes_fts (rowid, id, label, text) SELECT rowid, id, label, text FROM nodes; "
                                  "INSERT OR REPLACE INTO meta VALUES ('fts_rowid', '1'); COMMIT;")

    def _migrate_feedback(self) -> None:
        """Older graphs kept verdicts in the graph file itself; move them to the state file once."""
        if self.db.execute("SELECT 1 FROM main.sqlite_master WHERE name='feedback'").fetchone():
            cols = [r[1] for r in self.db.execute("PRAGMA main.table_info(feedback)")]
            keep = [c for c in cols if c in FEEDBACK_COLS]
            self.db.execute(f"INSERT OR IGNORE INTO st.feedback ({','.join(keep)}) SELECT {','.join(keep)} FROM main.feedback")
            self.db.execute("DROP TABLE main.feedback")

    def close(self) -> None:
        self.db.commit()
        self.db.close()

    def commit(self) -> None:
        self.db.commit()

    def data_version(self) -> int:
        """Changes whenever another connection commits: the API's cue to refresh its view."""
        return self.db.execute("PRAGMA data_version").fetchone()[0] + self.db.execute("PRAGMA st.data_version").fetchone()[0]

    def add_node(self, id: str, kind: str, label: str, text: str = "", acl: str = "", **attrs) -> None:
        """Insert or replace a node. A stub (attrs stub=True) never overwrites a real node."""
        old = self.db.execute("SELECT rowid FROM nodes WHERE id = ?", (id,)).fetchone()
        if attrs.get("stub") and old:
            return
        if attrs.get("stub") and not acl:  # the acl its id implies, so a per-person list can show or hide a placeholder
            pre, _, rest = id.partition(":")
            if pre == "jira":
                acl = f"jira:{rest.split('-')[0]}"
            elif pre == "module" and ":" in rest:  # module:<repo>:<key>; a shared module:<key> spans repos and keeps none
                acl = f"code:{rest.split(':')[0]}"
        if not self.content:
            if "headings" in attrs:
                attrs["headings"] = map_headings(attrs["headings"])
            label, text = map_form(kind, label, text, attrs)
        # Index rows share the node's rowid. Deleting by id would scan the whole text index (fts5 has
        # no index on it): that made a 121k-node repository load quadratic - 18 h and unfinished.
        if old:
            self.db.execute("DELETE FROM nodes_fts WHERE rowid = ?", (old[0],))
        cur = self.db.execute(
            "INSERT OR REPLACE INTO nodes VALUES (?,?,?,?,?,?)",
            (id, kind, label, text, acl, json.dumps(attrs, default=str)),
        )
        self.db.execute("INSERT INTO nodes_fts (rowid, id, label, text) VALUES (?,?,?,?)", (cur.lastrowid, id, label, text))

    def stores_content(self) -> bool:
        """True when the graph holds more than the map: a body, a label cut from a body, headings over the caps or written
        before the current heading rule, or body-passage vectors."""
        if self.db.execute("SELECT 1 FROM vectors WHERE id LIKE '%#%' LIMIT 1").fetchone():
            return True
        if not self.content and not self._headings_vouched() and self.db.execute(HAS_HEADINGS).fetchone():
            return True
        rows = self.db.execute(f"SELECT kind, label, text, attrs FROM nodes WHERE (text <> '' AND text <> label) "
                               f"OR kind IN ({','.join('?' * len(CONTENT_LABELS))}) OR attrs LIKE '%\"headings\"%'", CONTENT_LABELS)
        return any(map_form(r["kind"], r["label"], r["text"], a := json.loads(r["attrs"])) != (r["label"], r["text"]) or _headings_off(a)
                   for r in rows)

    def strip_content(self) -> int:
        """Rewrite a graph built before map-only to its map form, in place: node text and labels, body-passage vectors, evidence
        cut from bodies, cards, the state file's copies of labels; then purge the old words from the text index and free pages.
        Returns the number of nodes rewritten."""
        changed, old_rule = 0, not self._headings_vouched()
        for r in self.db.execute("SELECT rowid AS rid, * FROM nodes").fetchall():
            attrs = json.loads(r["attrs"])
            drop = old_rule and bool(attrs.get("headings"))  # a code comment cannot be told from a heading now; a build re-reads them
            fix = drop or _headings_off(attrs)
            if fix:
                attrs["headings"] = [] if drop else map_headings(attrs["headings"])
            label, text = map_form(r["kind"], r["label"], r["text"], attrs)
            if fix:
                self.db.execute("UPDATE nodes SET attrs=? WHERE rowid=?", (json.dumps(attrs, default=str), r["rid"]))
                self.db.execute(r"DELETE FROM vectors WHERE id LIKE ? ESCAPE '\'", (_like(r["id"] + "@h"),))
                changed += (label, text) == (r["label"], r["text"])
            if (label, text) == (r["label"], r["text"]):
                continue
            self.db.execute("UPDATE nodes SET label=?, text=? WHERE rowid=?", (label, text, r["rid"]))
            self.db.execute("DELETE FROM nodes_fts WHERE rowid=?", (r["rid"],))
            self.db.execute("INSERT INTO nodes_fts (rowid, id, label, text) VALUES (?,?,?,?)", (r["rid"], r["id"], label, text))
            if label != r["label"]:
                self.db.execute("DELETE FROM vectors WHERE id=?", (r["id"],))
                self.db.execute("UPDATE st.snap_nodes SET label=? WHERE id=?", (label, r["id"]))
                self.db.execute("UPDATE st.changes SET label=? WHERE a=?", (label[:200], r["id"]))
            changed += 1
        self.db.execute("DELETE FROM vectors WHERE id LIKE '%#%'")
        if not self.content:
            self.set_meta("headings_rule", HEADINGS_RULE)
        self.db.execute("UPDATE edges SET evidence='' WHERE src LIKE 'review:%' OR src LIKE 'msg:%'")
        self.db.execute("DELETE FROM cards")  # the build renders them again from the map
        self.db.execute("INSERT INTO nodes_fts(nodes_fts) VALUES ('optimize')")
        self.db.commit()
        self.db.execute("VACUUM main")  # deleted text must not stay in free pages
        self.db.execute("VACUUM st")
        return changed

    def set_attrs(self, id: str, **attrs) -> None:
        n = self.node(id)
        if n:
            self.db.execute("UPDATE nodes SET attrs=? WHERE id=?", (json.dumps({**n["attrs"], **attrs}, default=str), id))

    def add_edge(self, src: str, dst: str, rel: str, prov: str = "EXTRACTED",
                 conf: float = 1.0, evidence: str = "") -> None:
        """An EXTRACTED edge always wins over an INFERRED one for the same (src, dst, rel)."""
        old = self.db.execute(
            "SELECT prov FROM edges WHERE src=? AND dst=? AND rel=?", (src, dst, rel)
        ).fetchone()
        if old and old["prov"] == "EXTRACTED" and prov == "INFERRED":
            return
        self.db.execute(
            "INSERT OR REPLACE INTO edges VALUES (?,?,?,?,?,?)",
            (src, dst, rel, prov, conf, evidence[:300]),
        )

    def node(self, id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM nodes WHERE id = ?", (id,)).fetchone()
        return _row(row) if row else None

    def nodes(self, kind: str | None = None, prefix: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM nodes WHERE 1=1", []
        if kind:
            sql, args = sql + " AND kind = ?", args + [kind]
        if prefix:
            sql, args = sql + r" AND id LIKE ? ESCAPE '\'", args + [_like(prefix)]
        return [_row(r) for r in self.db.execute(sql, args)]

    def edges(self, src: str | None = None, dst: str | None = None, rel: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM edges WHERE 1=1", []
        for col, val in (("src", src), ("dst", dst), ("rel", rel)):
            if val is not None:
                sql, args = sql + f" AND {col} = ?", args + [val]
        return [dict(r) for r in self.db.execute(sql, args)]

    def search(self, query: str, limit: int = 20, label_weight: float = 1.0) -> list[dict]:
        """BM25 full-text search. Terms are quoted so user input can't inject FTS syntax.
        label_weight > 1 ranks a match in the title/name above one in the body."""
        terms = [t for t in query.replace('"', " ").split() if t]
        if not terms:
            return []
        match = " OR ".join(f'"{t}"' for t in terms)
        rows = self.db.execute(
            "SELECT n.*, bm25(nodes_fts, 0, ?, 1) AS score FROM nodes_fts JOIN nodes n ON n.id = nodes_fts.id "
            "WHERE nodes_fts MATCH ? ORDER BY score LIMIT ?",
            (label_weight, match, limit),
        )
        return [_row(r) for r in rows]

    def vector_hashes(self) -> dict[str, str]:
        return {r["id"]: r["h"] for r in self.db.execute("SELECT id, h FROM vectors")}

    def put_vectors(self, rows: list[tuple[str, str, bytes]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO vectors VALUES (?,?,?)", rows)

    def drop_vectors(self, ids: list[str]) -> None:
        self.db.executemany("DELETE FROM vectors WHERE id=?", [(i,) for i in ids])

    def all_vectors(self) -> list[tuple[str, bytes]]:
        return [(r["id"], r["vec"]) for r in self.db.execute("SELECT id, vec FROM vectors")]

    def set_card(self, feature_id: str, body: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO cards VALUES (?,?)", (feature_id, body))

    def card(self, feature_id: str) -> str | None:
        row = self.db.execute("SELECT body FROM cards WHERE feature_id = ?", (feature_id,)).fetchone()
        return row["body"] if row else None

    def get_meta(self, key: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))

    def add_feedback(self, src: str, dst: str, rel: str, verdict: str, by: str, at: str, note: str = "",
                     conf: float | None = None, method: str = "", mode: str = "manual") -> None:
        if verdict not in ("confirm", "reject"):
            raise ValueError("verdict must be confirm or reject")
        self.db.execute(f"INSERT OR REPLACE INTO st.feedback ({','.join(FEEDBACK_COLS)}) VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (src, dst, rel, verdict, by, at, note, conf, method, mode))

    def feedback(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM st.feedback ORDER BY at")]

    def clear(self, prefix: str) -> None:
        """Drop every node with this id prefix and its edges, so a source can be reloaded cleanly."""
        like = _like(prefix)
        self.db.execute(r"DELETE FROM edges WHERE src LIKE ? ESCAPE '\' OR dst LIKE ? ESCAPE '\'", (like, like))
        self.db.execute(r"DELETE FROM nodes_fts WHERE rowid IN (SELECT rowid FROM nodes WHERE id LIKE ? ESCAPE '\')", (like,))
        self.db.execute(r"DELETE FROM nodes WHERE id LIKE ? ESCAPE '\'", (like,))

    def incoming(self, *prefixes: str, own: tuple[str, ...] = ()) -> list[dict]:
        """Edges pointing into these prefixes from outside them (and outside `own`): other repos'
        calls and imports, tickets' links to commits. Saved before a reload, then restored."""
        skip = tuple(prefixes) + tuple(own)
        out = []
        for prefix in prefixes:
            out += [dict(r) for r in self.db.execute(r"SELECT * FROM edges WHERE dst LIKE ? ESCAPE '\'", (_like(prefix),))
                    if not r["src"].startswith(skip)]
        return out

    def restore(self, edges: list[dict]) -> int:
        """Put back saved edges whose two ends still exist (a renamed function's links are dropped)."""
        kept = 0
        for e in edges:
            if self.db.execute("SELECT 1 FROM nodes WHERE id=?", (e["src"],)).fetchone() and \
                    self.db.execute("SELECT 1 FROM nodes WHERE id=?", (e["dst"],)).fetchone():
                self.db.execute("INSERT OR IGNORE INTO edges VALUES (?,?,?,?,?,?)",
                                (e["src"], e["dst"], e["rel"], e["prov"], e["conf"], e["evidence"]))
                kept += 1
        return kept

    def delete_node(self, id: str) -> None:
        self.db.execute("DELETE FROM edges WHERE src=? OR dst=?", (id, id))
        self.db.execute(r"DELETE FROM vectors WHERE id = ? OR id LIKE ? ESCAPE '\' OR id LIKE ? ESCAPE '\'",
                        (id, _like(id + "#"), _like(id + "@h")))  # its passage vectors hold its text; @h: its heading vectors
        self.db.execute("DELETE FROM nodes_fts WHERE rowid IN (SELECT rowid FROM nodes WHERE id=?)", (id,))
        self.db.execute("DELETE FROM nodes WHERE id=?", (id,))


def _like(prefix: str) -> str:
    return prefix.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_") + "%"


def _row(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["attrs"] = json.loads(d.get("attrs") or "{}")
    return d
