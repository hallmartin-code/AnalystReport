"""ReportLab renderer: turns synthesized sections into a one-page PDF.

The page is a fixed three-zone layout — navy header band, two body columns, and
a full-width Analyst Commentary band. Vertical geometry is measured from the
content each run (the band grows or shrinks to its copy, and leftover column
space is distributed between sections), and the build is retried at tighter type
profiles until it fits on a single page.
"""

from __future__ import annotations

import io
import re
from datetime import date
from html import escape
from pathlib import Path
from typing import Any, Iterable

from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.lib.utils import ImageReader
from reportlab.platypus import (
    BaseDocTemplate,
    Flowable,
    Frame,
    FrameBreak,
    PageTemplate,
    Paragraph,
    Spacer,
)

from . import config

PAGE_WIDTH, PAGE_HEIGHT = letter

_BULLET_CHARS = "•–—"

# A slide citation, e.g. "[S4]" or "[S4, S7]".
_CITATION = re.compile(r"\s*\[S\d+(?:\s*[,–-]\s*S?\d+)*\]")

# Commentary band bounds and the largest gap we will insert between sections
# when a column has space left over.
_MIN_BAND = 1.05 * inch
_MAX_BAND = 2.90 * inch
_BAND_CHROME = 38.0  # frame insets plus the disclaimer strip at the band foot
_MAX_SECTION_GAP = 18.0

# (body size, leading, heading size, space before heading, space after heading,
#  fraction of each section's word budget to keep)
_PROFILES: tuple[tuple[float, float, float, float, float, float], ...] = (
    (9.0, 11.6, 8.8, 7.5, 2.4, 1.00),
    (8.5, 10.9, 8.4, 6.5, 2.2, 1.00),
    (8.0, 10.2, 8.0, 5.5, 2.0, 0.95),
    (7.5, 9.6, 7.6, 5.0, 1.8, 0.85),
    (7.0, 9.0, 7.2, 4.5, 1.6, 0.70),
    (6.6, 8.4, 6.9, 4.0, 1.4, 0.55),
    (6.2, 7.9, 6.6, 3.5, 1.2, 0.40),
)


def render_report(
    report: dict[str, str],
    out_path: str | Path,
    logo: bytes | None = None,
    report_date: date | None = None,
) -> dict[str, Any]:
    """Render `report` to a single-page PDF at `out_path`.

    Returns {"path", "pages", "profile"}. `pages` is the page count of the build
    that was written — 1 whenever the content can be made to fit.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stamp = report_date or date.today()

    last_pdf, last_pages, last_index = b"", 0, 0
    for index, profile in enumerate(_PROFILES):
        pdf_bytes, pages = _build(report, profile, logo, stamp)
        last_pdf, last_pages, last_index = pdf_bytes, pages, index
        if pages <= 1:
            break

    out_path.write_bytes(last_pdf)
    return {"path": out_path, "pages": last_pages, "profile": last_index}


# --- Geometry ---------------------------------------------------------------


def _widths() -> tuple[float, float, float]:
    """Return (column width, right column x, full usable width)."""
    margin = config.PAGE_MARGIN * inch
    usable = PAGE_WIDTH - 2 * margin
    column_width = (usable - config.COLUMN_GAP * inch) / 2
    return column_width, margin + column_width + config.COLUMN_GAP * inch, usable


def _frames(band_height: float) -> list[Frame]:
    """Left column, right column, and the commentary frame inside the footer band."""
    margin = config.PAGE_MARGIN * inch
    column_width, right_x, usable = _widths()

    header_bottom = PAGE_HEIGHT - margin - config.HEADER_HEIGHT * inch
    body_top = header_bottom - config.BAND_GAP * inch
    body_bottom = margin + band_height + config.BAND_GAP * inch
    body_height = max(body_top - body_bottom, 36.0)

    common = dict(leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    return [
        Frame(margin, body_bottom, column_width, body_height, id="left", **common),
        Frame(right_x, body_bottom, column_width, body_height, id="right", **common),
        Frame(
            margin + 10,
            margin + 24,
            usable - 20,
            max(band_height - _BAND_CHROME + 14, 24.0),
            id="footer",
            **common,
        ),
    ]


def _body_height(band_height: float) -> float:
    """Height available to each body column for a given band height."""
    margin = config.PAGE_MARGIN * inch
    header_bottom = PAGE_HEIGHT - margin - config.HEADER_HEIGHT * inch
    body_top = header_bottom - config.BAND_GAP * inch
    return body_top - (margin + band_height + config.BAND_GAP * inch)


def _measure(flowables: Iterable[Any], width: float) -> float:
    """Sum the laid-out height of `flowables` at `width`, spacing included."""
    total = 0.0
    for flowable in flowables:
        _, height = flowable.wrap(width, 10_000)
        total += height
        total += float(getattr(flowable, "getSpaceBefore", lambda: 0)() or 0)
        total += float(getattr(flowable, "getSpaceAfter", lambda: 0)() or 0)
    return total


# --- Document assembly ------------------------------------------------------


def _build(
    report: dict[str, str],
    profile: tuple[float, float, float, float, float, float],
    logo: bytes | None,
    stamp: date,
) -> tuple[bytes, int]:
    """Build the PDF once at a given type profile; return (bytes, page count)."""
    body_size, leading, heading_size, space_before, space_after, keep = profile
    styles = _styles(body_size, leading, heading_size, space_before, space_after)
    column_width, _, usable = _widths()

    # 1. Size the commentary band to its own copy.
    footer_keys = config.section_keys("footer")
    footer_flow = _column_flowables(report, footer_keys, styles, keep)
    band_height = _measure(footer_flow, usable - 20) + _BAND_CHROME
    band_height = min(max(band_height, _MIN_BAND), _MAX_BAND)

    # 2. Distribute any leftover column space between sections.
    left_keys = config.section_keys("left")
    right_keys = config.section_keys("right")
    available = _body_height(band_height)
    needed = max(
        _measure(_column_flowables(report, left_keys, styles, keep), column_width),
        _measure(_column_flowables(report, right_keys, styles, keep), column_width),
    )
    slots = max(len(left_keys), len(right_keys)) - 1
    gap = 0.0
    if slots > 0 and available > needed:
        gap = min((available - needed) / slots, _MAX_SECTION_GAP)

    buffer = io.BytesIO()
    doc = BaseDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=config.PAGE_MARGIN * inch,
        rightMargin=config.PAGE_MARGIN * inch,
        topMargin=config.PAGE_MARGIN * inch,
        bottomMargin=config.PAGE_MARGIN * inch,
        title=f"{report.get('company_name', 'Company')} — Analyst Report",
        author=config.FIRM_NAME,
        subject="Investor analyst one-pager",
    )
    doc.addPageTemplates(
        [
            PageTemplate(
                id="onepager",
                frames=_frames(band_height),
                onPage=_page_furniture(report, logo, stamp, band_height),
            )
        ]
    )

    story: list[Any] = []
    story += _column_flowables(report, left_keys, styles, keep, gap=gap)
    story.append(FrameBreak())
    story += _column_flowables(report, right_keys, styles, keep, gap=gap)
    story.append(FrameBreak())
    story += footer_flow

    doc.build(story)
    return buffer.getvalue(), doc.page


# --- Styles and flowables ---------------------------------------------------


def _styles(
    body_size: float,
    leading: float,
    heading_size: float,
    space_before: float,
    space_after: float,
) -> dict[str, ParagraphStyle]:
    """Build the paragraph styles for one type profile."""
    return {
        "heading": ParagraphStyle(
            "heading",
            fontName=config.BOLD_FONT,
            fontSize=heading_size,
            leading=heading_size + 1.5,
            textColor=HexColor(config.NAVY),
            spaceBefore=space_before,
            spaceAfter=space_after,
        ),
        "body": ParagraphStyle(
            "body",
            fontName=config.BASE_FONT,
            fontSize=body_size,
            leading=leading,
            textColor=HexColor(config.INK),
            spaceAfter=1.5,
        ),
        "bullet": ParagraphStyle(
            "bullet",
            fontName=config.BASE_FONT,
            fontSize=body_size,
            leading=leading,
            textColor=HexColor(config.INK),
            leftIndent=10,
            bulletIndent=1,
            spaceAfter=2.5,
        ),
    }


def _column_flowables(
    report: dict[str, str],
    keys: Iterable[str],
    styles: dict[str, ParagraphStyle],
    keep: float,
    gap: float = 0.0,
) -> list[Any]:
    """Render each section in `keys` as heading + rule + body flowables."""
    flowables: list[Any] = []
    for position, key in enumerate(keys):
        style = styles["heading"]
        if position == 0:
            # No leading gap at the top of a frame.
            style = ParagraphStyle("heading-first", parent=style, spaceBefore=0)
        elif gap:
            flowables.append(Spacer(1, gap))
        flowables.append(Paragraph(config.heading_for(key).upper(), style))
        flowables.append(_Rule(HexColor(config.RULE)))
        flowables.append(Spacer(1, 2.5))
        flowables += _body_flowables(report.get(key, config.MISSING), styles, key, keep)
    return flowables


def _body_flowables(
    text: str, styles: dict[str, ParagraphStyle], key: str, keep: float
) -> list[Any]:
    """Split section copy into paragraphs and bullets, truncating to the budget."""
    text = _truncate(text, key, keep)
    flowables: list[Any] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line[:2] in ("- ", "* ") or line[0] in _BULLET_CHARS:
            content = line[1:].strip() if line[0] in _BULLET_CHARS else line[2:].strip()
            flowables.append(Paragraph(_markup(content), styles["bullet"], bulletText="•"))
        else:
            flowables.append(Paragraph(_markup(line), styles["body"]))
    return flowables or [Paragraph(_markup(config.MISSING), styles["body"])]


def _truncate(text: str, key: str, keep: float) -> str:
    """Trim a section to `keep` of its word budget, preserving line structure.

    Slide citations do not count toward the budget, and are never split.
    """
    if keep >= 1.0:
        return text
    budget = max(int(config.SECTION_WORD_LIMITS.get(key, 60) * keep), 8)
    total = len(_CITATION.sub("", text).split())
    if total <= budget:
        return text

    kept_lines: list[str] = []
    used = 0
    for line in text.splitlines():
        if used >= budget:
            break
        if not line.strip():
            continue
        # Glue each citation to the word it follows, so the two travel together.
        glued = _CITATION.sub(lambda m: "\0" + m.group().strip().replace(" ", "\0"), line)
        take = glued.split()[: budget - used]
        used += len(take)
        kept_lines.append(" ".join(take).replace("\0", " "))
    return "\n".join(kept_lines).rstrip(",;:") + "…"


def _markup(text: str) -> str:
    """XML-escape body copy and style the missing-data marker distinctly."""
    escaped = escape(text)
    return escaped.replace(
        escape(config.MISSING),
        f'<font color="{config.GHOST}"><i>{escape(config.MISSING)}</i></font>',
    )


class _Rule(Flowable):
    """A hairline rule under a section heading."""

    def __init__(self, color, thickness: float = 0.6):
        super().__init__()
        self.color = color
        self.thickness = thickness
        self.width = 0.0
        self.height = thickness
        self.keepWithNext = True

    def wrap(self, available_width: float, _available_height: float):
        self.width = available_width
        return available_width, self.height

    def draw(self) -> None:
        self.canv.setStrokeColor(self.color)
        self.canv.setLineWidth(self.thickness)
        self.canv.line(0, 0, self.width, 0)


# --- Page furniture (bands, header text, footer branding) -------------------


def _page_furniture(report: dict[str, str], logo: bytes | None, stamp: date, band_height: float):
    """Return an onPage callback that paints the header and footer bands."""

    def draw(canvas, _doc):
        canvas.saveState()
        _draw_header(canvas, report, logo, stamp)
        _draw_footer(canvas, band_height)
        canvas.restoreState()

    return draw


def _fit_single_line(
    canvas, text: str, font: str, size: float, max_width: float, min_size: float = 6.0
) -> tuple[str, float]:
    """Shrink `text` toward `min_size`, then ellipsize it, until it fits `max_width`.

    Header fields come from the model and can run long; measuring instead of
    slicing at a character count is what keeps them from colliding with the
    right-aligned date and byline block.
    """
    while size > min_size and canvas.stringWidth(text, font, size) > max_width:
        size -= 0.2
    if canvas.stringWidth(text, font, size) <= max_width:
        return text, size
    while text and canvas.stringWidth(text + "...", font, size) > max_width:
        text = text[:-1]
    return text.rstrip(" ·,;-") + "...", size


def _draw_header(canvas, report: dict[str, str], logo: bytes | None, stamp: date) -> None:
    """Paint the navy header band: logo, company name, sector tag, date, firm."""
    margin = config.PAGE_MARGIN * inch
    height = config.HEADER_HEIGHT * inch
    top = PAGE_HEIGHT - margin
    bottom = top - height
    width = PAGE_WIDTH - 2 * margin

    canvas.setFillColor(HexColor(config.NAVY))
    canvas.rect(margin, bottom, width, height, stroke=0, fill=1)

    text_x = margin + 14
    if logo:
        placed = _draw_logo_chip(canvas, logo, margin + 10, bottom, height)
        if placed:
            text_x = margin + 10 + placed + 12

    # Measure the right-aligned block first: it fixes how much room the
    # left-aligned company name and sector tag actually have.
    right = PAGE_WIDTH - margin - 14
    date_text = stamp.strftime("%d %B %Y")
    byline = config.BYLINE
    stack_width = max(
        canvas.stringWidth(date_text, config.BOLD_FONT, 8.6),
        canvas.stringWidth(config.FIRM_NAME, config.BASE_FONT, 8.0),
    )
    byline_width = canvas.stringWidth(byline, config.BASE_FONT, 8.0)

    company = report.get("company_name") or "Unnamed Company"
    size = 20 if len(company) <= 26 else 17 if len(company) <= 38 else 14
    company, size = _fit_single_line(
        canvas, company, config.BOLD_FONT, size, right - stack_width - 16 - text_x, min_size=11
    )
    canvas.setFillColor(HexColor("#FFFFFF"))
    canvas.setFont(config.BOLD_FONT, size)
    canvas.drawString(text_x, bottom + height - 14 - size * 0.72, company)

    sector = report.get("sector", config.MISSING)
    stage = report.get("stage", config.MISSING)
    tag = " · ".join(part for part in (sector, stage) if part and part != config.MISSING)
    tag, tag_size = _fit_single_line(
        canvas,
        tag or config.MISSING,
        config.BASE_FONT,
        8.2,
        right - byline_width - 16 - text_x,
        min_size=6.4,
    )
    canvas.setFont(config.BASE_FONT, tag_size)
    canvas.setFillColor(HexColor("#B9C6D8"))
    canvas.drawString(text_x, bottom + 13, tag)

    canvas.setFont(config.BOLD_FONT, 8.6)
    canvas.setFillColor(HexColor("#FFFFFF"))
    canvas.drawRightString(right, bottom + height - 24, date_text)
    canvas.setFont(config.BASE_FONT, 8.0)
    canvas.setFillColor(HexColor("#B9C6D8"))
    canvas.drawRightString(right, bottom + height - 36, config.FIRM_NAME)
    canvas.drawRightString(right, bottom + 13, byline)


def _draw_logo_chip(canvas, logo: bytes, x: float, band_bottom: float, band_height: float) -> float:
    """Draw the company logo on a white chip; return the chip width, or 0.0."""
    try:
        image = ImageReader(io.BytesIO(logo))
        image_width, image_height = image.getSize()
        if not image_width or not image_height:
            return 0.0
    except Exception:
        return 0.0

    max_height = band_height - 26
    max_width = 96.0
    scale = min(max_width / image_width, max_height / image_height)
    draw_width, draw_height = image_width * scale, image_height * scale
    chip_width, chip_height = draw_width + 12, draw_height + 10
    chip_x, chip_y = x, band_bottom + (band_height - chip_height) / 2

    canvas.setFillColor(HexColor("#FFFFFF"))
    canvas.roundRect(chip_x, chip_y, chip_width, chip_height, 3, stroke=0, fill=1)
    try:
        canvas.drawImage(
            image,
            chip_x + 6,
            chip_y + 5,
            width=draw_width,
            height=draw_height,
            mask="auto",
            preserveAspectRatio=True,
        )
    except Exception:
        return 0.0
    return chip_width


def _draw_footer(canvas, band_height: float) -> None:
    """Paint the light commentary band, its top rule, and the firm disclaimer."""
    margin = config.PAGE_MARGIN * inch
    width = PAGE_WIDTH - 2 * margin

    canvas.setFillColor(HexColor(config.BAND))
    canvas.rect(margin, margin, width, band_height, stroke=0, fill=1)
    canvas.setStrokeColor(HexColor(config.NAVY))
    canvas.setLineWidth(1.4)
    canvas.line(margin, margin + band_height, margin + width, margin + band_height)

    canvas.setFont(config.BASE_FONT, 6.8)
    canvas.setFillColor(HexColor(config.MUTED))
    canvas.drawString(
        margin + 10,
        margin + 10,
        f"{config.FIRM_NAME} · {config.DISCLAIMER} [S4] = slide 4 of the deck.",
    )

    if config.FIRM_LOGO.exists():
        try:
            image = ImageReader(str(config.FIRM_LOGO))
            image_width, image_height = image.getSize()
            # The house standard sizes the footer logo at 0.67in x 0.25in; width
            # follows from the asset's own ratio so the mark never distorts.
            draw_height = config.FIRM_LOGO_HEIGHT * inch
            draw_width = image_width * (draw_height / image_height)
            canvas.drawImage(
                image,
                PAGE_WIDTH - margin - 12 - draw_width,
                margin + (24 - draw_height) / 2,
                width=draw_width,
                height=draw_height,
                mask="auto",
                preserveAspectRatio=True,
            )
        except Exception:
            pass
