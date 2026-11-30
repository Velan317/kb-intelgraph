"""Text from pictures: scanned PDF pages and diagrams on Confluence pages.

The engine is RapidOCR on ONNX Runtime (CPU, models shipped inside the wheel,
so nothing is downloaded at run time and no image leaves the process). It is
an optional install: `available()` says whether it is there, and callers treat
OCR as absent when it is not (a scanned PDF is then refused, a diagram skipped).
"""
from __future__ import annotations

import importlib.util
import re
from functools import lru_cache
from typing import Callable

OCR = Callable[[bytes], str]  # image bytes -> text, one line per detected text box
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)")  # markdown image: ![alt](src "title")


def available() -> bool:
    return importlib.util.find_spec("rapidocr_onnxruntime") is not None


@lru_cache(maxsize=1)
def _engine():
    from rapidocr_onnxruntime import RapidOCR  # optional dependency, imported only when used

    return RapidOCR()


def image_text(data: bytes) -> str:
    result, _ = _engine()(data)
    return "\n".join(box[1] for box in result or [])


def with_figure_text(body: str, images: dict[str, bytes], ocr: OCR) -> str:
    """Insert each figure's text right after its image link, so it is chunked,
    scanned and cited with the passage that shows the figure."""
    def add(m: re.Match) -> str:
        data = images.get(m.group(2))
        text = ocr(data).strip() if data else ""
        return f"{m.group(0)}\n\n[Figure text: {m.group(1) or m.group(2)}]\n{text}\n" if text else m.group(0)
    return _IMAGE.sub(add, body)


def demo() -> None:
    body = "Intro\n\n![Architecture.](./media/arch.png)\n\n**Figure 1**. Architecture."
    got = with_figure_text(body, {"./media/arch.png": b"png"}, lambda b: "Ordering.API\nOrdering.BackgroundTasks")
    assert "[Figure text: Architecture.]\nOrdering.API\nOrdering.BackgroundTasks" in got
    assert with_figure_text(body, {}, lambda b: "x") == body  # no image bytes: page unchanged
    print("ocr demo OK")


if __name__ == "__main__":
    demo()
