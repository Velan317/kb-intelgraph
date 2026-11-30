"""Uploaded-file intake: confirm what a file really is, refuse dangerous shapes,
and extract its text page by page — before anything reaches M2 or the index.

Same rules as agent-kit's `files.py` (the platform's shared intake), so a file
the platform refuses is refused here too:
  - type is decided by content (magic bytes), never by the name or MIME claimed;
  - only PDF, DOCX and UTF-8 text are accepted;
  - encrypted PDFs, PDFs over MAX_PDF_PAGES, macro-enabled Word files and
    archives that expand past MAX_UNZIPPED are refused — the zip is inspected
    before the parser ever sees it, so a zip bomb never reaches it.
Two differences, both deliberate:
  - text is kept per PDF page, so answers can cite "p. 4" (agent-kit joins pages);
  - Word files whose relationships load a remote template / OLE object / frame
    (TargetMode="External") are refused — that is the remote-template-injection
    route, and the KB has no reason to accept it.
Bytes are only ever held in memory; nothing here writes to disk.
"""
from __future__ import annotations

import hashlib
import io
import re
import zipfile
from dataclasses import dataclass

import docx
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from kb.ocr import OCR

MAX_UPLOAD_BYTES = 10_000_000
MAX_UNZIPPED = 50_000_000
MAX_PDF_PAGES = 300
MIME = {"pdf": "application/pdf", "txt": "text/plain",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
MAX_CHARS = 400_000  # ~100k tokens of extracted text; beyond this the file is refused, not silently cut

_EXTERNAL_RISKY_REL = re.compile(
    rb'Type="[^"]*/(attachedTemplate|oleObject|frame|subDocument)"[^>]*TargetMode="External"'
    rb'|TargetMode="External"[^>]*Type="[^"]*/(attachedTemplate|oleObject|frame|subDocument)"'
)


class IntakeRefused(ValueError):
    """The file is not accepted; the message is safe to show the user."""


@dataclass(frozen=True)
class ExtractedPage:
    number: int | None  # PDF page number; None for DOCX/TXT (no reliable pages)
    text: str


@dataclass(frozen=True)
class ExtractedFile:
    name: str
    kind: str  # pdf | docx | txt
    sha256: str
    pages: list[ExtractedPage]

    @property
    def text(self) -> str:
        return "\n\n".join(p.text for p in self.pages)


def _page_text(page, ocr: OCR | None) -> str:
    """The text layer; for a page with none (a scan), the text OCR reads from its images."""
    text = (page.extract_text() or "").strip()
    if text or ocr is None:
        return text
    return "\n".join(ocr(image.data) for image in page.images).strip()


def _pdf_pages(data: bytes, ocr: OCR | None) -> list[ExtractedPage]:
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise IntakeRefused("encrypted PDFs are not accepted")
        if len(reader.pages) > MAX_PDF_PAGES:
            raise IntakeRefused(f"the PDF has more than {MAX_PDF_PAGES} pages")
        return [ExtractedPage(i, _page_text(page, ocr)) for i, page in enumerate(reader.pages, start=1)]
    except PyPdfError as exc:
        raise IntakeRefused("the PDF could not be read") from exc


def _check_docx_zip(data: bytes) -> None:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise IntakeRefused("the file is not a valid DOCX") from exc
    names = archive.namelist()
    if "word/document.xml" not in names:
        raise IntakeRefused("the file is not a Word document")
    if any("vba" in n.lower() and n.lower().endswith(".bin") for n in names):
        raise IntakeRefused("macro-enabled documents are not accepted")
    if sum(i.file_size for i in archive.infolist()) > MAX_UNZIPPED:
        raise IntakeRefused("the document expands beyond the allowed size")
    for rels in (n for n in names if n.endswith(".rels")):
        if _EXTERNAL_RISKY_REL.search(archive.read(rels)):
            raise IntakeRefused("documents that load remote templates or objects are not accepted")


def _docx_text(data: bytes) -> str:
    """Paragraphs, with headings kept as markdown headings so the chunker can
    split on sections, plus table rows (cells joined with ' | ')."""
    document = docx.Document(io.BytesIO(data))
    parts = []
    for p in document.paragraphs:
        if not p.text.strip():
            continue
        style = (p.style.name or "").lower() if p.style is not None else ""
        level = style.removeprefix("heading ").strip() if style.startswith("heading") else ""
        parts.append(f"{'#' * int(level)} {p.text}" if level.isdigit() else p.text)
    for table in document.tables:
        parts += [" | ".join(cell.text.strip() for cell in row.cells) for row in table.rows]
    return "\n\n".join(parts)


def extract(name: str, data: bytes, ocr: OCR | None = None) -> ExtractedFile:
    """ocr: reads scanned PDF pages (kb.ocr.image_text); without it a scan is refused."""
    if not data or len(data) > MAX_UPLOAD_BYTES:
        raise IntakeRefused(f"files must be between 1 byte and {MAX_UPLOAD_BYTES // 1_000_000} MB")
    if data.startswith(b"%PDF-"):
        kind, pages = "pdf", _pdf_pages(data, ocr)
    elif data.startswith(b"PK\x03\x04"):
        _check_docx_zip(data)
        kind, pages = "docx", [ExtractedPage(None, _docx_text(data))]
    else:
        if b"\x00" in data:
            raise IntakeRefused("only PDF, DOCX or plain-text files are accepted")
        try:
            kind, pages = "txt", [ExtractedPage(None, data.decode("utf-8"))]
        except UnicodeDecodeError as exc:
            raise IntakeRefused("only PDF, DOCX or UTF-8 text files are accepted") from exc
    pages = [p for p in pages if p.text.strip()]
    if not pages:
        raise IntakeRefused("no text could be extracted" + ("" if ocr else " (a scanned PDF needs OCR, which is not installed)"))
    if sum(len(p.text) for p in pages) > MAX_CHARS:
        raise IntakeRefused("the file has more text than the KB accepts in one upload")
    return ExtractedFile(re.sub(r"[^\w.\- ]", "_", name)[:120] or "upload", kind, hashlib.sha256(data).hexdigest(), pages)
