"""Optional local embeddings for feature-to-code matching (INTELGRAPH_EMBED=local).

Runs bge-small on the machine via fastembed: no text leaves it and no LLM tokens are spent.
Off by default; the lexical matcher is used unless this is switched on.
"""
import math
import os
from typing import Callable

Embedder = Callable[[list[str]], list[list[float]]]


def embedder() -> Embedder | None:
    if os.environ.get("INTELGRAPH_EMBED", "").lower() != "local":
        return None
    try:
        from fastembed import TextEmbedding
    except ImportError as e:
        raise RuntimeError("INTELGRAPH_EMBED=local needs the embed extra: pip install 'intelgraph[embed]'") from e
    model = TextEmbedding("BAAI/bge-small-en-v1.5")
    return lambda texts: [[float(x) for x in v] for v in model.embed(texts)]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0
