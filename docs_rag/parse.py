"""Turns PDF, Word and ZIP files into a flat list of text blocks.

Every block carries the section heading it sits under and, for PDFs, the page
number, so an answer can cite "Handbook.pdf, section 5.6.1, p. 142".
"""
from __future__ import annotations

import io
import re
import zipfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import docx
import pymupdf
from docx.document import Document as DocxDocument
from docx.table import Table
from docx.text.paragraph import Paragraph

# "5.6.1 Installation" / "Annex A  Something" / "A.2.1 Foo"
HEADING_RE = re.compile(
    r"^(?:(?:Annex|Appendix)\s+[A-Z0-9]+\b.{0,90}|"
    r"(?:\d{1,2}(?:\.\d{1,3}){0,5}|[A-Z](?:\.\d{1,3}){1,5})\.?\s+"
    r"(?!(?:January|February|March|April|May|June|July|August|September|October|November|December)\b)"
    r"[A-Z][^\n]{2,90})$"
)
TOC_LINE_RE = re.compile(r"\.{4,}\s*\d+\s*$")
MAX_ZIP_MEMBER = 200 * 1024 * 1024
PAGE_MARGIN = 0.12      # share of the page height, top and bottom, where headers and footers sit


@dataclass
class Block:
    text: str
    section: str = ""
    page: int | None = None


@dataclass
class ParsedDoc:
    name: str          # file name, or "archive.zip/member.pdf"
    blocks: list[Block]
    kind: str = "text"  # text | api (interface definitions) | table (spreadsheets)
    problem: str = ""   # why the file was skipped (no blocks) or only partly read


# Reasons shown to the user when a file cannot be indexed.
LEGACY_DOC = ("Legacy Word format (.doc) is not supported. Save it as .docx or PDF, "
              "then update again.")
SCANNED_PDF = ("Scanned PDF with no text layer, so there is nothing to read. Run OCR on it "
               "(for example \"Recognize Text\" in Acrobat), then update again.")
LOCKED_PDF = "Password-protected PDF. Remove the password, then update again."
NO_TEXT = "No readable text was found in this file."


def unreadable(err: Exception) -> str:
    return f"Could not be read ({err.__class__.__name__}: {str(err)[:120]})."


SKIP_EXT = (".pem", ".der", ".cnf", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".rtf",
            ".crt", ".key", ".p12", ".bin")


def parse_file(path: Path) -> list[ParsedDoc]:
    """Parse one file. A file that cannot be indexed comes back with no blocks and a `problem`."""
    data = path.read_bytes()
    ext = path.suffix.lower()
    if ext == ".zip":
        return _parse_zip(path.name, data)
    try:
        kind, blocks, problem = _parse_bytes(ext, data)
    except Exception as err:
        kind, blocks, problem = "text", [], unreadable(err)
    if not blocks and not problem:
        problem = NO_TEXT
    return [ParsedDoc(path.name, blocks, kind, problem)]


def _parse_bytes(ext: str, data: bytes) -> tuple[str, list[Block], str]:
    if ext == ".doc":
        return "text", [], LEGACY_DOC
    if ext == ".pdf":
        blocks, problem = _parse_pdf(data)
        return "text", blocks, problem
    if ext == ".docx":
        return "text", _parse_docx(data), ""
    from . import parse_extra
    return parse_extra.parse(ext, data)


def _parse_zip(name: str, data: bytes, depth: int = 0) -> list[ParsedDoc]:
    """Read members straight from memory; nothing is extracted to disk.

    Test certificates, keys and images are skipped silently: they carry nothing
    to search. Documents that cannot be read are returned with the reason.
    """
    docs: list[ParsedDoc] = []
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as err:
        return [ParsedDoc(name, [], "text", unreadable(err))] if depth == 0 else docs
    for info in zf.infolist():
        member = Path(info.filename)
        ext = member.suffix.lower()
        if info.is_dir() or ext in SKIP_EXT or not ext:
            continue
        if info.file_size > MAX_ZIP_MEMBER or member.name.startswith(("~$", "._")):
            continue
        if "__MACOSX" in member.parts:
            continue
        if ext == ".xsd" and "import" in member.parts:
            continue          # W3C schemas bundled with a WSDL (SOAP, WS-Addressing): not the user's content
        full = f"{name}/{info.filename}"
        try:
            if ext == ".zip":
                if depth < 2:
                    docs += _parse_zip(full, zf.read(info), depth + 1)
                continue
            kind, blocks, problem = _parse_bytes(ext, zf.read(info))
        except Exception as err:
            if ext in (".pdf", ".docx"):
                docs.append(ParsedDoc(full, [], "text", unreadable(err)))
            continue
        if blocks or problem:
            docs.append(ParsedDoc(full, blocks, kind, problem))
        elif ext in (".pdf", ".docx"):
            docs.append(ParsedDoc(full, [], kind, NO_TEXT))
    return docs


# ---------------------------------------------------------------- PDF

def _parse_pdf(data: bytes) -> tuple[list[Block], str]:
    """Return (blocks, problem). problem explains a scanned or locked PDF."""
    doc = pymupdf.open(stream=data, filetype="pdf")
    if doc.needs_pass:
        doc.close()
        return [], LOCKED_PDF
    image_only = 0          # pages that are a picture of text: an image and no text layer

    # One entry per text block: (lines, in the page margin?), where lines is a
    # list of (line text, max font size, all-bold?)
    pages: list[list[tuple[list[tuple[str, float, bool]], bool]]] = []
    size_chars: Counter = Counter()
    for page in doc:
        page_blocks = []
        height = page.rect.height or 1.0
        for b in page.get_text("dict", sort=True)["blocks"]:
            if b.get("type") != 0:
                continue
            lines = []
            for ln in b["lines"]:
                spans = [s for s in ln["spans"] if s["text"].strip()]
                if not spans:
                    continue
                text = "".join(s["text"] for s in ln["spans"]).strip()
                bold = all(s["flags"] & 16 or "bold" in s["font"].lower() for s in spans)
                size = max(s["size"] for s in spans)
                for s in spans:
                    size_chars[round(s["size"], 1)] += len(s["text"])
                lines.append((text, size, bold))
            if lines:
                top, bottom = b["bbox"][1], b["bbox"][3]
                in_margin = bottom <= height * PAGE_MARGIN or top >= height * (1 - PAGE_MARGIN)
                page_blocks.append((lines, in_margin))
        if not page_blocks and page.get_images():
            image_only += 1
        pages.append(page_blocks)
    if pages and not any(pages):
        doc.close()
        return [], SCANNED_PDF if image_only else NO_TEXT
    problem = ""
    # One picture page is usually a cover. More than that, or a large share of
    # a short file, is worth telling the user about: they may be scans.
    if image_only >= 2 or image_only >= len(pages) * 0.2 > 0:
        problem = (f"{image_only} of {len(pages)} pages are pictures with no text layer and were not "
                   "read. If they are scanned text, run OCR on the file to include them.")
    body_size = size_chars.most_common(1)[0][0] if size_chars else 10.0

    # Running headers/footers repeat on most pages; drop them. Only text in the
    # top and bottom margins is considered: in the body of the page, text that
    # repeats is content (the numbers in a table, a label on every page).
    counts: Counter = Counter()
    for page_blocks in pages:
        keys = {_furniture_key(" ".join(t for t, _, _ in lines)) for lines, in_margin in page_blocks if in_margin}
        for k in keys:
            if len(k) < 200:
                counts[k] += 1
    threshold = max(4, len(pages) * 0.3)
    furniture = {k for k, c in counts.items() if c >= threshold}

    # Bookmarks give reliable section titles when present.
    toc_by_page: dict[int, list[str]] = {}
    for _level, title, page_no in doc.get_toc(simple=True):
        toc_by_page.setdefault(page_no, []).append(" ".join(title.split()))
    doc.close()

    blocks: list[Block] = []
    section = ""
    for page_no, page_blocks in enumerate(pages, 1):
        titles = toc_by_page.get(page_no, [])
        for lines, in_margin in page_blocks:
            if in_margin and _furniture_key(" ".join(t for t, _, _ in lines)) in furniture:
                continue
            para: list[str] = []

            def flush():
                text = _tidy("\n".join(para))
                if text:
                    blocks.append(Block(text, section, page_no))
                para.clear()

            i = 0
            while i < len(lines):
                text, size, bold = lines[i]
                if TOC_LINE_RE.search(text):
                    i += 1
                    continue
                flat = " ".join(text.split())
                # a heading number is often its own line: "5.6.1" / "Installation"
                if (re.fullmatch(r"(?:\d{1,2}|[A-Z])(?:\.\d{1,3}){0,5}\.?", flat)
                        and i + 1 < len(lines) and len(lines[i + 1][0]) < 100
                        and (bold or size > body_size + 0.6)):
                    flat = f"{flat} {' '.join(lines[i + 1][0].split())}"
                    i += 1
                heading = next((t for t in titles if _same_heading(t, flat)), None)
                if (heading is None and HEADING_RE.match(flat)
                        and (bold or size > body_size + 0.6) and not flat.endswith((".", ",", ";", ":"))):
                    heading = flat
                if heading:
                    flush()
                    section = heading
                else:
                    para.append(text)
                i += 1
            flush()
    return blocks, problem


def _furniture_key(text: str) -> str:
    """Normalise so 'Page 12 of 300' and 'Page 13 of 300' count as the same line."""
    return re.sub(r"\d+", "#", " ".join(text.split()))


def _same_heading(title: str, text: str) -> bool:
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
    a, b = norm(title), norm(text)
    return bool(a) and len(b) <= len(a) + 12 and (b.startswith(a) or a.endswith(b) and len(b) > 5)


def _tidy(text: str) -> str:
    text = re.sub(r"-\n(?=[a-z])", "", text)          # de-hyphenate line wraps
    text = re.sub(r"[ \t]*\n[ \t]*", " ", text)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


# ---------------------------------------------------------------- DOCX

def _word_numbers_it(paragraph: Paragraph) -> bool:
    """True if Word numbers this paragraph itself, directly or through its style."""
    def numbered(ppr) -> bool | None:
        num_pr = getattr(ppr, "numPr", None) if ppr is not None else None
        if num_pr is None:
            return None
        return num_pr.numId is not None and num_pr.numId.val != 0      # numId 0 switches numbering off

    found = numbered(paragraph._p.pPr)
    style = paragraph.style
    while found is None and style is not None:
        found = numbered(style.element.pPr)
        style = style.base_style
    return bool(found)


def _parse_docx(data: bytes) -> list[Block]:
    document: DocxDocument = docx.Document(io.BytesIO(data))
    blocks: list[Block] = []
    section = ""
    counters = [0] * 9          # where Word numbers the headings itself, rebuild the numbers
    for item in document.iter_inner_content():
        if isinstance(item, Paragraph):
            text = " ".join(item.text.split())
            if not text:
                continue
            style = (item.style.name or "") if item.style is not None else ""
            m = re.match(r"(?:Heading|heading)\s*(\d)", style)
            if m:
                level = int(m.group(1))
                if re.match(r"^(\d+(\.\d+)*|Annex|Appendix|[A-Z]\.\d)", text) or not _word_numbers_it(item):
                    section = text      # numbered in the text itself, or not numbered at all
                else:
                    counters[level - 1] += 1
                    counters[level:] = [0] * (9 - level)
                    number = ".".join(str(c) for c in counters[:level] if c)
                    section = f"{number} {text}".strip()
                continue
            if style.lower().startswith("toc"):
                continue
            blocks.append(Block(text, section))
        elif isinstance(item, Table):
            text = _table_text(item)
            if text:
                blocks.append(Block(text, section))
    return blocks


def _table_text(table: Table) -> str:
    rows = []
    for row in table.rows:
        cells, last = [], None
        for cell in row.cells:
            if cell._tc is last:               # merged cell repeated by python-docx
                continue
            last = cell._tc
            cells.append(" ".join(cell.text.split()))
        if any(cells):
            rows.append(" | ".join(cells))
    return "\n".join(rows)
