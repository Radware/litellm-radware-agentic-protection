"""Build the customer guide (DOCX) from docs/customer-guide.md and the official Radware template of the
radware-technical-writer skill. Adapted from the Search Guard guide builder; code boxes as in the n8n guide.
Usage: build-install-guide.py"""

from __future__ import annotations

import os
import re
import shutil
import zipfile
from pathlib import Path

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_LINE_SPACING
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "customer-guide.md"
OUTPUT = ROOT / "docs" / "LiteLLM-Radware-Integration-Guide.docx"
TEMPLATE = Path.home() / ".claude" / "skills" / "radware-technical-writer" / "assets" / "radware-guide-template.docx"
TITLE = "Radware Agentic AI Protection for LiteLLM"
VERSION = "0.5.3"

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
RED = "C8102E"
LIGHT_GRAY = "F3F4F5"
BORDER = "D9D9D9"
# Sections that start on a new page.
NEW_PAGE = re.compile(r"^$")  # none: headings keep with their text, a forced break left near-empty pages


def set_text(element, text: str) -> None:
    nodes = element.findall(".//" + W + "t")
    if not nodes:
        raise RuntimeError(f"No text node found for {text!r}")
    nodes[0].text = text
    for node in nodes[1:]:
        node.text = ""


def set_cell_shading(cell, fill: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = tc_pr.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        tc_pr.append(shd)
    shd.set(qn("w:fill"), fill)


def set_cell_margins(cell, top=100, start=120, bottom=100, end=120) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = tc_pr.first_child_found_in("w:tcMar")
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for name, value in (("top", top), ("start", start), ("bottom", bottom), ("end", end)):
        node = tc_mar.find(qn(f"w:{name}"))
        if node is None:
            node = OxmlElement(f"w:{name}")
            tc_mar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def set_table_borders(table) -> None:
    tbl_pr = table._tbl.tblPr
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tbl_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = borders.find(qn(f"w:{edge}"))
        if node is None:
            node = OxmlElement(f"w:{edge}")
            borders.append(node)
        node.set(qn("w:val"), "single")
        node.set(qn("w:sz"), "4")
        node.set(qn("w:color"), BORDER)


def keep_table_row(row) -> None:
    row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))


def repeat_header(row) -> None:
    header = OxmlElement("w:tblHeader")
    header.set(qn("w:val"), "true")
    row._tr.get_or_add_trPr().append(header)


INLINE = re.compile(r"(\*\*.+?\*\*|`.+?`)")


def mono(run, size: float) -> None:
    run.font.name = "Courier New"
    run._element.get_or_add_rPr().rFonts.set(qn("w:ascii"), "Courier New")
    run._element.get_or_add_rPr().rFonts.set(qn("w:hAnsi"), "Courier New")
    run.font.size = Pt(size)


def add_inline(paragraph, text: str, color: RGBColor | None = None) -> None:
    position = 0
    for match in INLINE.finditer(text):
        if match.start() > position:
            run = paragraph.add_run(text[position : match.start()])
            if color:
                run.font.color.rgb = color
        token = match.group(0)
        if token.startswith("**"):
            run = paragraph.add_run(token[2:-2])
            run.bold = True
        else:
            run = paragraph.add_run(token[1:-1])
            mono(run, 9)
        if color:
            run.font.color.rgb = color
        position = match.end()
    if position < len(text):
        run = paragraph.add_run(text[position:])
        if color:
            run.font.color.rgb = color


def add_table(doc: Document, rows: list[list[str]]) -> None:
    columns = max(len(row) for row in rows)
    table = doc.add_table(rows=len(rows), cols=columns)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.autofit = False
    set_table_borders(table)
    # Widths by table, so options and host names do not break at their hyphens.
    first = rows[0][0]
    if columns == 2:
        widths = {"Option": [2.75, 3.75], "Command": [2.4, 4.1], "Exit code": [1.0, 5.5], "LiteLLM": [1.3, 5.2]}.get(first, [2.05, 4.45])
    elif columns == 3:
        widths = [3.3, 1.4, 1.8] if rows[0][1] == "Prompts" else [1.0, 2.45, 3.05]
    else:
        widths = [6.5 / columns] * columns
    for row_index, values in enumerate(rows):
        row = table.rows[row_index]
        keep_table_row(row)
        if row_index == 0:
            repeat_header(row)
        for col_index, cell in enumerate(row.cells):
            cell.width = Inches(widths[col_index])
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            set_cell_margins(cell)
            paragraph = cell.paragraphs[0]
            paragraph.paragraph_format.space_after = Pt(0)
            add_inline(paragraph, values[col_index] if col_index < len(values) else "")
            if row_index == 0:
                set_cell_shading(cell, RED)
                for run in paragraph.runs:
                    run.bold = True
                    run.font.color.rgb = RGBColor(255, 255, 255)
            elif row_index % 2 == 0:
                set_cell_shading(cell, LIGHT_GRAY)
    doc.add_paragraph()


def add_code(doc: Document, lines: list[str], output: bool = False) -> None:
    """One shaded box per block, as in the n8n guide: Courier New 8.4 pt on F1F3F5; a multi-line block stays one box."""
    # The sentence that introduces a command stays on the command's page.
    doc.paragraphs[-1].paragraph_format.keep_with_next = True
    paragraph = doc.add_paragraph(style="Normal")
    paragraph.paragraph_format.space_before = Pt(3)
    paragraph.paragraph_format.space_after = Pt(7)
    paragraph.paragraph_format.left_indent = Inches(0.1)
    paragraph.paragraph_format.line_spacing_rule = WD_LINE_SPACING.SINGLE
    paragraph.paragraph_format.keep_together = len(lines) <= 30
    run = paragraph.add_run("\n".join(lines) if lines else " ")
    # A sample of what the installer prints is smaller than a command, so its long lines do not wrap.
    mono(run, 7.6 if output else 8.4)
    run.font.color.rgb = RGBColor(30, 30, 30)
    shading = OxmlElement("w:shd")
    shading.set(qn("w:val"), "clear")
    shading.set(qn("w:fill"), "F1F3F5")
    paragraph._p.get_or_add_pPr().append(shading)


def parse_table(lines: list[str], start: int) -> tuple[list[list[str]], int]:
    raw = []
    index = start
    while index < len(lines) and lines[index].strip().startswith("|"):
        raw.append(lines[index].strip())
        index += 1
    parsed = [[cell.strip() for cell in re.split(r"(?<!\\)\|", row.strip().strip("|"))] for row in raw]
    parsed = [[cell.replace("\\|", "|") for cell in row] for row in parsed]
    if len(parsed) >= 2 and all(re.fullmatch(r":?-{3,}:?", cell) for cell in parsed[1]):
        parsed.pop(1)
    return parsed, index


def add_body(doc: Document, markdown: str) -> None:
    lines = markdown.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("## 1."))
    in_code = False
    code_output = False
    code_lines: list[str] = []
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if stripped.startswith("```"):
            if in_code:
                add_code(doc, code_lines, code_output)
                code_lines = []
                in_code = False
            else:
                in_code = True
                code_output = stripped[3:].strip() == "text"
            index += 1
            continue
        if in_code:
            code_lines.append(raw)
            index += 1
            continue
        if not stripped or stripped == "---":
            index += 1
            continue
        if stripped.startswith("|") and index + 1 < len(lines):
            rows, index = parse_table(lines, index)
            add_table(doc, rows)
            continue
        heading = re.match(r"^(#{2,4})\s+(.*)$", stripped)
        if heading:
            level = len(heading.group(1)) - 1
            paragraph = doc.add_paragraph(style=f"Heading {level}")
            add_inline(paragraph, heading.group(2))
            if level == 1 and NEW_PAGE.match(heading.group(2)):
                paragraph.paragraph_format.page_break_before = True
            index += 1
            continue
        numbered = re.match(r"^(\d+)\.\s+(.*)$", stripped)
        if stripped.startswith("- ") or numbered:
            # An item may go on over indented lines: they belong to it, not to a new paragraph.
            text = numbered.group(2) if numbered else stripped[2:]
            index += 1
            while index < len(lines) and lines[index].startswith((" ", "\t")) and lines[index].strip() \
                    and not lines[index].strip().startswith(("- ", "```", "|")) and not re.match(r"^\d+\.\s+", lines[index].strip()):
                text += " " + lines[index].strip()
                index += 1
            paragraph = doc.add_paragraph(style="Normal")
            paragraph.paragraph_format.left_indent = Inches(0.25)
            paragraph.paragraph_format.first_line_indent = Inches(-0.25 if numbered else -0.15)
            paragraph.paragraph_format.keep_together = True
            if numbered:
                run = paragraph.add_run(numbered.group(1) + ". ")
                run.bold = True
                add_inline(paragraph, text)
            else:
                add_inline(paragraph, "- " + text)
            continue
        parts = [stripped]
        index += 1
        while index < len(lines):
            nxt = lines[index].strip()
            if not nxt or nxt.startswith(("#", "|", "- ", "```")) or re.match(r"^\d+\.\s+", nxt):
                break
            parts.append(nxt)
            index += 1
        paragraph = doc.add_paragraph(style="Normal")
        add_inline(paragraph, " ".join(parts))


def patch_title_parts(path: Path) -> None:
    temp = path.with_suffix(".tmp.docx")
    with zipfile.ZipFile(path, "r") as source, zipfile.ZipFile(temp, "w") as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename in {"word/document.xml", "word/header1.xml", "word/footer2.xml"}:
                text = data.decode("utf-8").replace("[Document Title]", TITLE).replace("[X.X]", VERSION)
                data = text.encode("utf-8")
            target.writestr(item, data)
    temp.replace(path)


def main() -> None:
    markdown = SOURCE.read_text(encoding="utf-8")
    # Long dashes, lab addresses, customer names, test agents and unfilled sample outputs stop the build.
    # Internal names are checked by scripts/check-repo.py on the source; GUIDE_FORBIDDEN_EXTRA adds more.
    forbidden = ["\u2014", "\u2013", "@@"]
    forbidden += [t for t in os.environ.get("GUIDE_FORBIDDEN_EXTRA", "").split(",") if t]
    found = [token for token in forbidden if token in markdown]
    if found:
        raise SystemExit(f"Forbidden content in {SOURCE.name}: {found}")
    if re.search(r"sk-rdwr-[A-Za-z0-9]{6,}", markdown):
        raise SystemExit("Something shaped like a Radware key is in the guide")

    shutil.copyfile(TEMPLATE, OUTPUT)
    doc = Document(OUTPUT)
    body = list(doc.element.body)
    set_text(body[1], "Integration Guide")
    set_text(body[3], TITLE)
    set_text(body[5], "Written by Sean Ramati")
    set_text(body[6], "Advanced Solutions, Application Security Expert")
    doc.core_properties.title = TITLE
    doc.core_properties.content_status = VERSION
    doc.core_properties.subject = f"Radware Agentic AI Protection {VERSION} for LiteLLM gateways: one-command installation, operation and troubleshooting"
    doc.core_properties.author = "Radware Ltd."

    for paragraph in list(doc.paragraphs[15:]):
        paragraph._element.getparent().remove(paragraph._element)

    settings = doc.settings._element
    update = settings.find(qn("w:updateFields"))
    if update is None:
        update = OxmlElement("w:updateFields")
        settings.append(update)
    update.set(qn("w:val"), "true")

    add_body(doc, markdown)
    doc.save(OUTPUT)
    patch_title_parts(OUTPUT)
    print(OUTPUT)


if __name__ == "__main__":
    main()
