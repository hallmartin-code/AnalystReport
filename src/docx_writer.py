"""Renders the long-form analyst report to a Word document.

Typography and the footer follow the TEN Capital document standard: Open Sans
throughout, and a single centred footer line carrying the document title, the
page number, the compiled-on credit and the logo.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor

from . import config, longform

NAVY = RGBColor(0x0A, 0x23, 0x42)
INK = RGBColor(0x1B, 0x1F, 0x27)
MUTED = RGBColor(0x5A, 0x64, 0x72)
RULE = "C9D2DE"
BAND = "F2F4F7"

FONT = "Open Sans"
FOOTER_PT = 7


def _set_font(run, *, size: float, bold: bool = False, color: RGBColor = INK,
              italic: bool = False) -> None:
    """Apply the house face to a run, including the East-Asian slot Word checks."""
    run.font.name = FONT
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.italic = italic
    run.font.color.rgb = color
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    for attr in ("w:ascii", "w:hAnsi", "w:cs", "w:eastAsia"):
        rfonts.set(qn(attr), FONT)


def _shade(cell, hex_color: str) -> None:
    """Fill a table cell."""
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:fill"), hex_color)
    cell._tc.get_or_add_tcPr().append(shd)


def _add_field(paragraph, instruction: str) -> None:
    """Insert a Word field (used for PAGE), which python-docx has no API for."""
    run = paragraph.add_run()
    _set_font(run, size=FOOTER_PT, color=MUTED)
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = instruction
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._element.append(begin)
    run._element.append(instr)
    run._element.append(end)


def _build_footer(document: Document, title: str, stamp: date) -> None:
    """The house footer: title, page number, compiled-on credit and logo, centred."""
    footer = document.sections[0].footer
    paragraph = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    paragraph.text = ""
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER

    run = paragraph.add_run(f"{title}     ")
    _set_font(run, size=FOOTER_PT, color=MUTED)
    _add_field(paragraph, " PAGE ")
    run = paragraph.add_run(
        f"     Compiled on {stamp.strftime('%B %d, %Y')} by {config.FIRM_NAME} Network    "
    )
    _set_font(run, size=FOOTER_PT, color=MUTED)

    if config.FIRM_LOGO.exists():
        try:
            paragraph.add_run().add_picture(
                str(config.FIRM_LOGO), height=Inches(config.FIRM_LOGO_HEIGHT)
            )
        except Exception:
            pass


def _heading(document: Document, text: str, *, level: int) -> None:
    """A numbered section or subsection heading."""
    size = longform.TEMPLATE["document"].get("h1_pt" if level == 1 else "h2_pt", 13)
    paragraph = document.add_paragraph()
    paragraph.paragraph_format.space_before = Pt(16 if level == 1 else 10)
    paragraph.paragraph_format.space_after = Pt(5 if level == 1 else 3)
    paragraph.paragraph_format.keep_with_next = True
    run = paragraph.add_run(text)
    _set_font(run, size=size, bold=True, color=NAVY)
    if level == 1:
        _rule(paragraph)


def _rule(paragraph) -> None:
    """Hairline under a level-1 heading."""
    borders = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "2")
    bottom.set(qn("w:color"), RULE)
    borders.append(bottom)
    paragraph._p.get_or_add_pPr().append(borders)


def _body(document: Document, text: str, *, bullet: bool = False) -> None:
    """Body copy. A leading bolded claim ('Claim. Evidence...') is split and bolded."""
    body_pt = longform.TEMPLATE["document"].get("body_pt", 10.5)
    is_missing = text.strip() == longform.MISSING

    paragraph = document.add_paragraph(style="List Bullet" if bullet else None)
    paragraph.paragraph_format.space_after = Pt(6)
    paragraph.paragraph_format.line_spacing = 1.15

    if is_missing:
        run = paragraph.add_run(text.strip())
        _set_font(run, size=body_pt, italic=True, color=MUTED)
        return

    lead, rest = _split_lead(text) if bullet else ("", text)
    if lead:
        run = paragraph.add_run(lead)
        _set_font(run, size=body_pt, bold=True)
    run = paragraph.add_run(rest)
    _set_font(run, size=body_pt)


def _split_lead(text: str) -> tuple[str, str]:
    """Split 'Short claim. Evidence follows.' into its bolded lead and the rest."""
    stripped = text.strip()
    head, separator, tail = stripped.partition(". ")
    if separator and len(head.split()) <= 10:
        return head + ". ", tail
    return "", stripped


def _add_table(document: Document, spec: dict[str, Any], rows: list[dict[str, str]]) -> None:
    """Render one table: shaded header row, hairline grid, Open Sans throughout."""
    columns = spec["columns"]
    table = document.add_table(rows=1, cols=len(columns))
    table.style = "Table Grid"
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = True

    for index, column in enumerate(columns):
        cell = table.rows[0].cells[index]
        cell.text = ""
        run = cell.paragraphs[0].add_run(column)
        _set_font(run, size=8.5, bold=True, color=NAVY)
        _shade(cell, BAND)

    for row in rows or []:
        cells = table.add_row().cells
        for index, column in enumerate(columns):
            value = row.get(longform.slug(column), "") or longform.MISSING
            cells[index].text = ""
            run = cells[index].paragraphs[0].add_run(value)
            _set_font(
                run,
                size=8.5,
                italic=value == longform.MISSING,
                color=MUTED if value == longform.MISSING else INK,
            )

    spacer = document.add_paragraph()
    spacer.paragraph_format.space_after = Pt(8)


def _paragraphs(text: str) -> list[str]:
    """Split a field into paragraphs on blank lines."""
    return [block.strip() for block in text.split("\n\n") if block.strip()]


def _bullets(text: str) -> tuple[str, list[str]]:
    """Split a lead-bullet field into its framing line and its items."""
    intro: list[str] = []
    items: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith(("-", "*", "•")):
            items.append(line.lstrip("-*• ").strip())
        elif items:
            items[-1] += " " + line
        else:
            intro.append(line)
    return " ".join(intro), items


def render_docx(
    report: dict[str, Any],
    out_path: str | Path,
    report_date: date | None = None,
) -> dict[str, Any]:
    """Write `report` to a Word document at `out_path`.

    Returns {"path", "words", "sections", "tables"}.
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stamp = report_date or date.today()
    template = longform.TEMPLATE
    document_spec = template["document"]

    company = report.get("company_name") or "Company"
    title = document_spec["title_pattern"].format(company_name=company)

    document = Document()
    normal = document.styles["Normal"]
    normal.font.name = FONT
    normal.font.size = Pt(document_spec.get("body_pt", 10.5))

    for section in document.sections:
        section.top_margin = Inches(0.9)
        section.bottom_margin = Inches(0.9)
        section.left_margin = Inches(1.0)
        section.right_margin = Inches(1.0)

    # Title block
    heading = document.add_paragraph()
    heading.paragraph_format.space_after = Pt(2)
    run = heading.add_run(title)
    _set_font(run, size=document_spec.get("title_pt", 20), bold=True, color=NAVY)

    subtitle = " · ".join(
        part for part in (report.get("sector"), report.get("stage"))
        if part and part != longform.MISSING
    )
    line = document.add_paragraph()
    line.paragraph_format.space_after = Pt(14)
    run = line.add_run(
        f"{subtitle}    |    {config.FIRM_NAME}    |    "
        f"{stamp.strftime('%B %d, %Y')}"
    )
    _set_font(run, size=9, color=MUTED)

    note = document.add_paragraph()
    note.paragraph_format.space_after = Pt(14)
    run = note.add_run(f"{config.DISCLAIMER} [S4] = slide 4 of the deck.")
    _set_font(run, size=8.5, italic=True, color=MUTED)

    if document_spec.get("table_of_contents"):
        run = document.add_paragraph().add_run("TABLE OF CONTENTS")
        _set_font(run, size=9, bold=True, color=MUTED)
        for section in template["sections"]:
            entry = document.add_paragraph()
            entry.paragraph_format.space_after = Pt(0)
            run = entry.add_run(f"{section['number']}. {section['heading']}")
            _set_font(run, size=9, color=INK)
        document.add_page_break()

    words = 0
    table_count = 0
    for section in template["sections"]:
        _heading(document, f"{section['number']}. {section['heading']}", level=1)

        kind = section["type"]
        if kind in ("prose", "prose_with_table"):
            for block in _paragraphs(report.get(section["key"], longform.MISSING)):
                _body(document, block)
                words += len(block.split())
        elif kind == "lead_bullets":
            intro, items = _bullets(report.get(section["key"], longform.MISSING))
            if intro:
                _body(document, intro)
                words += len(intro.split())
            for item in items:
                _body(document, item, bullet=True)
                words += len(item.split())
        elif kind == "subsections":
            if section.get("guidance") and section["key"] in report:
                for block in _paragraphs(report[section["key"]]):
                    _body(document, block)
                    words += len(block.split())
            for index, sub in enumerate(section["subsections"], start=1):
                _heading(document, f"{section['number']}.{index} {sub['heading']}", level=2)
                for block in _paragraphs(report.get(sub["key"], longform.MISSING)):
                    _body(document, block)
                    words += len(block.split())

        spec = longform.table_of(section)
        if spec:
            _add_table(document, spec, report.get(spec["key"], []))
            table_count += 1

    _build_footer(document, title, stamp)
    document.save(out_path)

    return {
        "path": out_path,
        "words": words,
        "sections": len(template["sections"]),
        "tables": table_count,
    }
