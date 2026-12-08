"""Render DOCX and PDF from the structured snapshot and current reference links."""

import html
import re
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from threading import Lock
from typing import Literal

from app.application.reading import ReferenceView
from app.core.config import Settings
from app.domain.documents import TranscriptDocument
from app.output.documents import (
    Document,
    public_link,
    reference_markdown,
    render_markdown,
    summary_sections,
    timestamp,
)

ExportFormat = Literal["pdf", "docx", "md"]
RENDERER_VERSION = 1
MIME_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "md": "text/markdown; charset=utf-8",
}
_FONT_LOCK = Lock()


@dataclass(frozen=True)
class Block:
    """A trusted layout marker with plain text and an optional frontend link."""

    text: str
    style: Literal["title", "heading", "speaker", "item", "body", "link"] = "body"
    url: str | None = None


def blocks(document: Document, references: list[ReferenceView], base_url: str) -> Iterator[Block]:
    """Share layout structure between the two print-oriented renderers."""
    yield Block(document.title, "title")
    yield Block(f"Дата записи · {document.recorded_at}")
    names = ", ".join(person.name or person.speaker_id for person in document.participants) or "—"
    yield Block(f"Участники · {names}")
    yield Block(f"Обновлено · {document.updated_at.isoformat()}")
    if isinstance(document, TranscriptDocument):
        for turn in document.turns:
            overlap = " · одновременная речь" if turn.overlap else ""
            label = turn.speaker_name or turn.speaker_id
            yield Block(
                f"[{timestamp(turn.start)}–{timestamp(turn.end)}] {label}{overlap}", "speaker"
            )
            yield Block(turn.text)
    else:
        for _, heading, items in summary_sections(document):
            yield Block(heading, "heading")
            for entry in items or ["—"]:
                yield Block(entry, "item" if len(items) > 1 or heading == "Задачи" else "body")
    if references:
        yield Block("Связанные встречи", "heading")
        for item in references:
            target = item.target
            label = f"{target.meeting_title} · {target.recorded_at}"
            if target.start is not None:
                label += f" · {timestamp(target.start)}"
            yield Block(label, "link", public_link(base_url, target.url))
            yield Block(target.text)


def _clean(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\uD800-\uDFFF\uFFFE\uFFFF]", "\ufffd", text)


def render_document(
    document: Document,
    references: list[ReferenceView],
    settings: Settings,
    format: ExportFormat,
) -> bytes:
    """Return one independent UTF-8 Markdown, PDF, or DOCX artifact."""
    if format == "md":
        return render_markdown(
            document, reference_markdown(references, settings.public_base_url)
        ).encode("utf-8")
    content = blocks(document, references, settings.public_base_url)
    if format == "pdf":
        return _pdf(content, settings)
    return _docx(content)


def _pdf(content: Iterator[Block], settings: Settings) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate

    signature = sha256(
        (
            str(settings.pdf_font_regular.resolve()) + "\0" + str(settings.pdf_font_bold.resolve())
        ).encode()
    ).hexdigest()[:16]
    regular, bold = "MeetingText" + signature, "MeetingBold" + signature
    with _FONT_LOCK:
        if regular not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(regular, str(settings.pdf_font_regular)))
        if bold not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(bold, str(settings.pdf_font_bold)))
    body = ParagraphStyle(
        "Body", fontName=regular, fontSize=10.4, leading=15, spaceAfter=7, splitLongWords=True
    )
    styles = {
        "body": body,
        "link": body,
        "title": ParagraphStyle(
            "Title", parent=body, fontName=bold, fontSize=19, leading=24, spaceAfter=16
        ),
        "heading": ParagraphStyle(
            "Heading",
            parent=body,
            fontName=bold,
            fontSize=13,
            leading=18,
            spaceBefore=9,
            keepWithNext=True,
        ),
        "speaker": ParagraphStyle(
            "Speaker", parent=body, fontName=bold, spaceBefore=6, keepWithNext=True
        ),
        "item": ParagraphStyle(
            "Item", parent=body, leftIndent=12, bulletIndent=2, bulletFontName=regular
        ),
    }
    story = []
    for block in content:
        text = html.escape(_clean(block.text), quote=False).replace("\n", "<br/>")
        if block.url:
            text = (
                f'<link href="{html.escape(block.url, quote=True)}" color="#25476A">{text}</link>'
            )
        story.append(
            Paragraph(text, styles[block.style], bulletText="•" if block.style == "item" else None)
        )
    target = BytesIO()
    pdf = SimpleDocTemplate(
        target, pagesize=A4, rightMargin=50, leftMargin=50, topMargin=46, bottomMargin=48
    )

    def page_footer(canvas, _doc) -> None:
        canvas.saveState()
        canvas.setFont(regular, 9)
        canvas.setFillColor(colors.HexColor("#405265"))
        canvas.drawRightString(A4[0] - 50, 25, str(canvas.getPageNumber()))
        canvas.restoreState()

    pdf.build(story, onFirstPage=page_footer, onLaterPages=page_footer)
    return target.getvalue()


def _docx(content: Iterator[Block]) -> bytes:
    from docx import Document as WordDocument
    from docx.opc.constants import RELATIONSHIP_TYPE
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    document = WordDocument()
    for block in content:
        text = _clean(block.text)
        if block.style == "title":
            document.add_heading(text, 0)
        elif block.style == "heading":
            document.add_heading(text, 1)
        elif block.style == "speaker":
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.keep_with_next = True
            paragraph.add_run(text).bold = True
        elif block.style == "item":
            document.add_paragraph(text, "List Bullet")
        elif block.url:
            paragraph = document.add_paragraph()
            link = OxmlElement("w:hyperlink")
            link.set(
                qn("r:id"),
                paragraph.part.relate_to(block.url, RELATIONSHIP_TYPE.HYPERLINK, is_external=True),
            )
            run = paragraph.add_run(text)
            run.underline = True
            link.append(run._r)
            paragraph._p.append(link)
        else:
            document.add_paragraph(text)
    target = BytesIO()
    document.save(target)
    return target.getvalue()
