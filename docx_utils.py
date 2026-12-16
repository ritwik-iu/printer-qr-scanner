"""DOCX validation and PDF conversion helpers."""
import io
import os
import shutil
import subprocess
import tempfile
import zipfile
from xml.sax.saxutils import escape

from docx import Document
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.lib import colors


def is_valid_docx(data: bytes) -> bool:
    """Return True if bytes look like a valid OOXML .docx archive."""
    if not data.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
            return "[Content_Types].xml" in names and "word/document.xml" in names
    except zipfile.BadZipFile:
        return False


def _find_libreoffice() -> str | None:
    """Locate LibreOffice / soffice binary if installed on this machine."""
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
    ):
        if os.path.exists(candidate):
            return candidate
    return None


def _convert_with_libreoffice(data: bytes) -> bytes | None:
    soffice = _find_libreoffice()
    if not soffice:
        return None
    with tempfile.TemporaryDirectory() as tmpdir:
        src = os.path.join(tmpdir, "input.docx")
        with open(src, "wb") as f:
            f.write(data)
        try:
            proc = subprocess.run(
                [soffice, "--headless", "--convert-to", "pdf", "--outdir", tmpdir, src],
                capture_output=True,
                timeout=30,
                check=False,
            )
            pdf_path = os.path.join(tmpdir, "input.pdf")
            if proc.returncode == 0 and os.path.exists(pdf_path):
                with open(pdf_path, "rb") as f:
                    return f.read()
        except (OSError, subprocess.TimeoutExpired):
            return None
    return None


def _run_to_markup(run) -> str:
    text = escape(run.text or "").replace("\n", "<br/>")
    if not text:
        return ""
    if run.bold:
        text = f"<b>{text}</b>"
    if run.italic:
        text = f"<i>{text}</i>"
    if run.underline:
        text = f"<u>{text}</u>"
    return text


def _convert_with_reportlab(data: bytes) -> bytes:
    doc = Document(io.BytesIO(data))
    buf = io.BytesIO()
    pdf = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
    )
    styles = getSampleStyleSheet()
    body_style = ParagraphStyle(
        "DocxBody",
        parent=styles["Normal"],
        fontSize=10.5,
        leading=14,
        spaceAfter=5,
    )
    heading_styles = {
        "Heading 1": ParagraphStyle("DocxH1", parent=styles["Heading1"], fontSize=16, leading=20, spaceAfter=8),
        "Heading 2": ParagraphStyle("DocxH2", parent=styles["Heading2"], fontSize=13.5, leading=17, spaceAfter=6),
        "Heading 3": ParagraphStyle("DocxH3", parent=styles["Heading3"], fontSize=11.5, leading=15, spaceAfter=5),
        "Title": ParagraphStyle("DocxTitle", parent=styles["Title"], fontSize=18, leading=22, spaceAfter=10),
    }

    story = []
    for p in doc.paragraphs:
        markup = "".join(_run_to_markup(r) for r in p.runs).strip()
        if not markup and p.text.strip():
            markup = escape(p.text.strip())
        if not markup:
            story.append(Spacer(1, 5))
            continue
        style_name = p.style.name if p.style else ""
        style = heading_styles.get(style_name, body_style)
        story.append(Paragraph(markup, style))

    for table in doc.tables:
        rows = []
        for row in table.rows:
            rows.append([Paragraph(escape(cell.text.strip()), body_style) for cell in row.cells])
        if rows:
            t = Table(rows, repeatRows=1)
            t.setStyle(
                TableStyle(
                    [
                        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                        ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ("LEFTPADDING", (0, 0), (-1, -1), 5),
                        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                        ("TOPPADDING", (0, 0), (-1, -1), 4),
                        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ]
                )
            )
            story.append(Spacer(1, 4))
            story.append(t)
            story.append(Spacer(1, 8))

    if not story:
        story.append(Paragraph(" ", body_style))

    pdf.build(story)
    return buf.getvalue()


def docx_to_pdf(data: bytes) -> bytes:
    """Convert a .docx byte payload to PDF bytes."""
    if not is_valid_docx(data):
        raise ValueError("DOCX file open avvaledu (valid .docx upload cheyandi)")
    converted = _convert_with_libreoffice(data)
    if converted and converted.startswith(b"%PDF"):
        return converted
    try:
        return _convert_with_reportlab(data)
    except Exception as exc:
        raise ValueError("DOCX convert avvaledu") from exc
