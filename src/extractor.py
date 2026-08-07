"""Extraction of text, tables and imagery from pitch decks and guideline documents.

Every public function is side-effect free and returns plain dicts/lists so the
module can be exercised on its own:

    python -c "from src.extractor import extract_deck; print(extract_deck('inputs/pitchdeck.pdf')['slide_count'])"
"""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

# --- File-type detection ----------------------------------------------------

PDF = "pdf"
PPTX = "pptx"
DOCX = "docx"


def detect_kind(path: str | Path) -> str:
    """Return "pdf", "pptx" or "docx" based on the file extension.

    Raises ValueError for anything else so callers fail loudly rather than
    silently producing an empty extraction.
    """
    suffix = Path(path).suffix.lower()
    kind = {".pdf": PDF, ".pptx": PPTX, ".docx": DOCX}.get(suffix)
    if kind is None:
        raise ValueError(f"Unsupported file type {suffix!r}: expected .pdf, .pptx or .docx")
    return kind


# --- Deck extraction --------------------------------------------------------


def extract_deck(path: str | Path) -> dict[str, Any]:
    """Extract a pitch deck (PDF or PPTX) into a structured dict.

    Returns keys: source, kind, slide_count, slides, tables, full_text, logo.
    Each slide is {"index", "title", "text", "tables"} with 1-based index so the
    LLM can cite "slide 4" the way a reader would.
    """
    path = Path(path)
    kind = detect_kind(path)
    if kind == PDF:
        slides, logo = _extract_pdf_slides(path)
    elif kind == PPTX:
        slides, logo = _extract_pptx_slides(path)
    else:
        raise ValueError(f"{path.name} is a {kind} file; a pitch deck must be .pdf or .pptx")

    tables = [
        {"slide": slide["index"], "rows": table}
        for slide in slides
        for table in slide["tables"]
    ]
    return {
        "source": path.name,
        "kind": kind,
        "slide_count": len(slides),
        "slides": slides,
        "tables": tables,
        "full_text": render_deck_text(slides),
        "logo": logo,
    }


def render_deck_text(slides: list[dict[str, Any]]) -> str:
    """Flatten slides into a slide-labelled transcript for the LLM prompt."""
    chunks: list[str] = []
    for slide in slides:
        header = f"--- Slide {slide['index']}"
        if slide["title"]:
            header += f": {slide['title']}"
        header += " ---"
        body = slide["text"].strip()
        parts = [header]
        if body:
            parts.append(body)
        for table in slide["tables"]:
            parts.append("[table]\n" + _table_to_text(table))
        chunks.append("\n".join(parts))
    return "\n\n".join(chunks)


def _table_to_text(rows: list[list[str]]) -> str:
    """Render a table as pipe-delimited rows, which models parse reliably."""
    return "\n".join(" | ".join(cell or "" for cell in row) for row in rows)


def _extract_pdf_slides(path: Path) -> tuple[list[dict[str, Any]], bytes | None]:
    """Extract per-page text, tables and a candidate logo from a PDF deck."""
    import pdfplumber

    slides: list[dict[str, Any]] = []
    logo: bytes | None = None
    with pdfplumber.open(str(path)) as pdf:
        for number, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            try:
                raw_tables = page.extract_tables() or []
            except Exception:  # malformed table geometry should not abort the run
                raw_tables = []
            tables = [_clean_table(t) for t in raw_tables]
            slides.append(
                {
                    "index": number,
                    "title": _first_line(text),
                    "text": text.strip(),
                    "tables": [t for t in tables if t],
                }
            )
            if logo is None and number <= 2:
                logo = _pdf_page_image(page)
    return slides, logo


def _extract_pptx_slides(path: Path) -> tuple[list[dict[str, Any]], bytes | None]:
    """Extract per-slide text, tables and a candidate logo from a PPTX deck."""
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    presentation = Presentation(str(path))
    slides: list[dict[str, Any]] = []
    logo: bytes | None = None

    for number, slide in enumerate(presentation.slides, start=1):
        lines: list[str] = []
        tables: list[list[list[str]]] = []
        for shape in _iter_shapes(slide.shapes, MSO_SHAPE_TYPE):
            if shape.has_text_frame:
                text = shape.text_frame.text.strip()
                if text:
                    lines.append(text)
            if getattr(shape, "has_table", False):
                rows = [[cell.text.strip() for cell in row.cells] for row in shape.table.rows]
                cleaned = _clean_table(rows)
                if cleaned:
                    tables.append(cleaned)
            if logo is None and number <= 2 and shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                logo = _validate_image(shape.image.blob)

        title = ""
        if slide.shapes.title is not None:
            title = (slide.shapes.title.text or "").strip()
        body = "\n".join(lines)
        slides.append(
            {
                "index": number,
                "title": title or _first_line(body),
                "text": body,
                "tables": tables,
            }
        )
    return slides, logo


def _iter_shapes(shapes, mso_shape_type):
    """Yield shapes, descending into groups so nested content is not lost."""
    for shape in shapes:
        if shape.shape_type == mso_shape_type.GROUP:
            yield from _iter_shapes(shape.shapes, mso_shape_type)
        else:
            yield shape


def _clean_table(rows: list[list[Any]] | None) -> list[list[str]]:
    """Normalise a raw table to strings and drop fully blank rows."""
    if not rows:
        return []
    cleaned: list[list[str]] = []
    for row in rows:
        cells = [re.sub(r"\s+", " ", str(cell or "")).strip() for cell in row]
        if any(cells):
            cleaned.append(cells)
    return cleaned


def _first_line(text: str) -> str:
    """Return the first non-empty line, used as a slide title fallback."""
    for line in (text or "").splitlines():
        line = line.strip()
        if line:
            return line[:120]
    return ""


# --- Logo extraction --------------------------------------------------------


def _pdf_page_image(page) -> bytes | None:
    """Best-effort extraction of the largest embedded image on a PDF page.

    PDF image streams come in many encodings; anything we cannot decode into a
    PIL-openable buffer is skipped rather than raised, because a missing logo
    must never block report generation.
    """
    candidates = sorted(
        (img for img in getattr(page, "images", []) if _image_area(img) > 2500),
        key=_image_area,
        reverse=True,
    )
    for img in candidates:
        blob = _decode_pdf_image(img)
        if blob is not None:
            return blob
    return None


def _image_area(img: dict[str, Any]) -> float:
    """Approximate on-page area of a pdfplumber image dict, in points squared."""
    try:
        return abs(float(img["x1"]) - float(img["x0"])) * abs(
            float(img["top"]) - float(img["bottom"])
        )
    except Exception:
        return 0.0


def _decode_pdf_image(img: dict[str, Any]) -> bytes | None:
    """Turn a pdfplumber image record into PNG/JPEG bytes, or None."""
    stream = img.get("stream")
    if stream is None:
        return None

    filters = []
    try:
        filters = [str(name) for name, _ in stream.get_filters()]
    except Exception:
        pass

    # JPEG-encoded images carry usable bytes directly.
    if any("DCTDecode" in name for name in filters):
        try:
            return _validate_image(stream.get_rawdata())
        except Exception:
            return None

    # Otherwise decode the stream and rebuild a raster from its colour space.
    try:
        data = stream.get_data()
        width = int(stream.get_any(("W", "Width")))
        height = int(stream.get_any(("H", "Height")))
    except Exception:
        return None

    expected = {"L": width * height, "RGB": width * height * 3, "CMYK": width * height * 4}
    mode = next((m for m, size in expected.items() if len(data) == size), None)
    if mode is None:
        return None
    try:
        from PIL import Image

        image = Image.frombytes(mode, (width, height), data)
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="PNG")
        return buffer.getvalue()
    except Exception:
        return None


def _validate_image(blob: bytes | None) -> bytes | None:
    """Return the blob only if PIL can open it and it is large enough to be a logo."""
    if not blob:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(blob)) as image:
            width, height = image.size
            if width < 48 or height < 24:
                return None
            if width > 12 * height:  # a rule or divider, not a logo
                return None
        return blob
    except Exception:
        return None


# --- Guideline extraction ---------------------------------------------------


def extract_guideline(path: str | Path) -> dict[str, Any]:
    """Extract an equity-research guideline document (PDF or DOCX).

    Returns {"source", "kind", "sections", "full_text"} where sections is an
    ordered list of headings used to steer the synthesis prompt.
    """
    path = Path(path)
    kind = detect_kind(path)
    if kind == PDF:
        text, sections = _guideline_from_pdf(path)
    elif kind == DOCX:
        text, sections = _guideline_from_docx(path)
    else:
        raise ValueError(f"{path.name} is a {kind} file; a guideline must be .pdf or .docx")
    return {
        "source": path.name,
        "kind": kind,
        "sections": sections,
        "full_text": text,
    }


def _guideline_from_pdf(path: Path) -> tuple[str, list[str]]:
    """Read a PDF guideline and infer its headings from line shape."""
    import pdfplumber

    pages: list[str] = []
    with pdfplumber.open(str(path)) as pdf:
        for page in pdf.pages:
            pages.append(page.extract_text() or "")
    text = "\n".join(pages)
    return text, _infer_headings(text)


def _guideline_from_docx(path: Path) -> tuple[str, list[str]]:
    """Read a DOCX guideline, preferring real Heading styles over heuristics."""
    from docx import Document

    document = Document(str(path))
    lines: list[str] = []
    headings: list[str] = []
    for paragraph in document.paragraphs:
        content = paragraph.text.strip()
        if not content:
            continue
        lines.append(content)
        # Real-world documents contain paragraphs with no style applied.
        style_obj = getattr(paragraph, "style", None)
        style = (getattr(style_obj, "name", None) or "").lower()
        if style.startswith("heading") or style == "title":
            headings.append(content)
    text = "\n".join(lines)
    return text, _dedupe(headings) or _infer_headings(text)


HEADING_PATTERN = re.compile(r"^(?:\d+[.)]\s+|[IVXLC]+[.)]\s+)?[A-Z][^.!?]{2,79}$")


def _infer_headings(text: str) -> list[str]:
    """Infer headings from a plain-text document.

    A heading is a short line that starts with a capital, carries no terminal
    punctuation, and is either numbered, title case, or upper case.
    """
    headings: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not (3 < len(line) <= 80) or not HEADING_PATTERN.match(line):
            continue
        stripped = re.sub(r"^(?:\d+[.)]\s+|[IVXLC]+[.)]\s+)", "", line)
        numbered = stripped != line
        if numbered or stripped.isupper() or stripped.istitle():
            headings.append(stripped)
    return _dedupe(headings)


def _dedupe(items: list[str]) -> list[str]:
    """Preserve order while removing case-insensitive duplicates."""
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


# --- Supplemental documents -------------------------------------------------


def extract_extras(directory: str | Path) -> list[dict[str, Any]]:
    """Extract every supported document in `directory`, skipping unreadable ones."""
    directory = Path(directory)
    if not directory.is_dir():
        return []
    extras: list[dict[str, Any]] = []
    for path in sorted(directory.iterdir()):
        if path.name.startswith(".") or not path.is_file():
            continue
        try:
            kind = detect_kind(path)
        except ValueError:
            continue
        try:
            if kind == PPTX:
                slides, _ = _extract_pptx_slides(path)
                text = render_deck_text(slides)
            elif kind == PDF:
                slides, _ = _extract_pdf_slides(path)
                text = render_deck_text(slides)
            else:
                text = _guideline_from_docx(path)[0]
        except Exception:
            continue
        if text.strip():
            extras.append({"source": path.name, "kind": kind, "full_text": text})
    return extras
