"""Optional local embeddings (INTELGRAPH_EMBED=local): feature-to-code matching, and the graph's meaning index.

Runs bge-small on the machine via fastembed: no text leaves it and no LLM tokens are spent.
Off by default; the lexical matcher is used unless this is switched on.

The meaning index (build_vectors): one vector per findable node (its title / name; a page's with its space name), plus, only in a
graph that keeps content (a local opt-in, see store.py), one per passage of the body of each page and ticket (ids <node>#1, #2,
...). A map-only graph (the default, and always on Databricks) has no body, so nothing but titles, names and a page's own section
headings (ids <page>@h1, @h2, ..., each embedded with its page title) is embedded.
"""
import hashlib
import logging
import math
import os
import re
from array import array
from pathlib import Path
from typing import Callable

Embedder = Callable[[list[str]], list[list[float]]]
MODEL = "BAAI/bge-small-en-v1.5"  # the model that wrote the graph's vectors; a lookup only uses vectors of the same model
log = logging.getLogger(__name__)


def embedder() -> Embedder | None:
    if os.environ.get("INTELGRAPH_EMBED", "").lower() != "local":
        return None
    try:
        from fastembed import TextEmbedding
    except ImportError as e:
        raise RuntimeError("INTELGRAPH_EMBED=local needs the embed extra: pip install 'intelgraph[embed]'") from e
    model = TextEmbedding(MODEL)
    return lambda texts: [[float(x) for x in v] for v in model.embed(texts)]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


_loaded: dict[bool, Callable | None] = {}


def meaning_embedder(download: bool = False) -> Callable | None:
    """The embedder for "search by meaning", or None (never an error): `embed(texts, query=False)`.
    On when INTELGRAPH_EMBED=local or the KB service's KB_EMBEDDING_BACKEND=local, and fastembed is installed. Weights come
    from KB_MODEL_CACHE (the service's cache). At question time (download=False) a model that is not already in the cache
    is not fetched: the lookup stays word-only. The graph build (download=True) may fetch it once."""
    if download not in _loaded:
        _loaded[download] = None
        if "local" in (os.environ.get("INTELGRAPH_EMBED", "").lower(), os.environ.get("KB_EMBEDDING_BACKEND", "").lower()):
            try:
                from fastembed import TextEmbedding
                cache = os.environ.get("KB_MODEL_CACHE") or str(Path.home() / ".cache" / "kb-models")
                model = TextEmbedding(MODEL, cache_dir=cache, local_files_only=not download)
            except Exception as e:  # noqa: BLE001 - optional step: not installed, not cached, offline: all mean "no meaning search"
                log.info("search by meaning is off: %s", e)
            else:
                def embed(texts: list[str], query: bool = False) -> list[list[float]]:
                    vecs = model.query_embed(texts) if query else model.embed(texts)
                    return [[float(x) for x in v] for v in vecs]
                _loaded[download] = embed
    if not download and _loaded[download] is None:
        return _loaded.pop(download)  # not remembered: the service may fetch the same model into the cache after this lookup
    return _loaded[download]


def _words(s: str) -> str:
    """ingest_attachment / ingestAttachment / src/ingest.py -> "ingest attachment" (the way a person would say it)."""
    return re.sub(r"[_./\\()-]+", " ", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)).strip()


def findable_text(n: dict) -> str | None:
    """The short text that stands for a node in meaning search, or None if it is not findable. Titles only for pages and
    tickets (never their body: the graph may hold none on purpose); a commit also gets the first line of its body."""
    from .locate import _bucket
    if n["attrs"].get("stub") or not _bucket(n):
        return None
    i = n["id"]
    if i.startswith("git:"):
        rest = [l.strip() for l in n["text"].split("\n")[1:] if l.strip()]
        return n["label"] + (". " + rest[0][:200] if rest else "")
    a = n["attrs"]
    if i.startswith("conf:") and a.get("space_name") and a["space_name"] != a.get("space"):  # a real space name, not its key
        return f"{n['label']} ({a['space_name']})"
    if i.startswith(("conf:", "jira:", "pr:")):
        return re.sub(r"^#\d+\s*", "", n["label"])
    return f"{n['kind']} {_words(n['label'])}"


PASSAGE = 1000  # characters per body passage: about one paragraph, inside bge-small's 512-token window


def passages(text: str) -> list[str]:
    """Lines packed into passages of at most PASSAGE characters (a longer line is cut). The graph keeps a page's text one
    paragraph per line, so this is paragraph packing; a change late in a page leaves the earlier passages, and their vectors, as they were."""
    out, cur = [], ""
    for line in (ln.strip() for ln in text.splitlines()):
        while len(line) > PASSAGE:
            out.append(line[:PASSAGE])
            line = line[PASSAGE:]
        if cur and len(cur) + 1 + len(line) > PASSAGE:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur and line else cur or line
    return [p for p in out + [cur] if p]


HEAD = "@h"  # <page>@h<k>: the vector of the page's k-th stored heading (map data, so allowed in a map-only graph)


def node_of(vector_id: str) -> str:
    """conf:12#3 (the third body passage of page 12) or conf:12@h3 (its third heading) -> conf:12."""
    return vector_id.split("#", 1)[0].split(HEAD, 1)[0]


def heading_of(vector_id: str) -> int | None:
    """conf:12@h3 -> 2 (index into the node's headings); None for any other vector."""
    k = vector_id.rpartition(HEAD)[2] if HEAD in vector_id else ""
    return int(k) - 1 if k.isdigit() else None


def _unit(v: list[float]) -> bytes:
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return array("f", [x / norm for x in v]).tobytes()


def build_vectors(store, embed: Callable | None = None, batch: int = 128) -> dict:
    """One vector per findable node and per body passage of a page or ticket, kept in the graph file. Only texts that changed
    are embedded again; vectors of nodes or passages that no longer exist are deleted. No embedder: skipped, which is not an error."""
    embed = embed or meaning_embedder(download=True)
    if embed is None:
        return {"skipped": "no embedder (set INTELGRAPH_EMBED=local and install 'intelgraph[embed]'); lookups stay word-only"}
    want = {}
    for n in store.nodes():
        if (t := findable_text(n)):
            want[n["id"]] = t
            want |= {f"{n['id']}{HEAD}{k}": f"{n['label']}: {h['text']}" for k, h in enumerate(n["attrs"].get("headings") or [], 1)
                     if n["id"].startswith("conf:")}
            if n["id"].startswith(("conf:", "jira:")) and store.content:  # a map-only graph (the default) has no body to embed
                want |= {f"{n['id']}#{k}": p for k, p in enumerate(passages(n["text"].partition("\n")[2]), 1)}
    have = store.vector_hashes()
    h = lambda t: hashlib.sha256(f"{MODEL}\0{t}".encode()).hexdigest()[:16]  # noqa: E731
    todo = [i for i, t in want.items() if have.get(i) != h(t)]
    gone = [i for i in have if i not in want]
    dim = 0
    for k in range(0, len(todo), batch):
        ids = todo[k:k + batch]
        rows = [(i, h(want[i]), _unit(v)) for i, v in zip(ids, embed([want[i] for i in ids]))]
        store.put_vectors(rows)
        dim = len(rows[0][2]) // 4
    store.drop_vectors(gone)
    if todo or gone or store.get_meta("vec_model") != MODEL:
        store.set_meta("vec_model", MODEL)
        if dim:
            store.set_meta("vec_dim", str(dim))
        store.set_meta("vec_stamp", os.urandom(6).hex())  # lookups reload their cached matrix when this changes
    return {"model": MODEL, "embedded": len(todo), "kept": len(want) - len(todo), "removed": len(gone), "total": len(want)}
