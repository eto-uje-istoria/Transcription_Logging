"""Verify Cyrillic text, pagination and reference links in generated documents."""

from datetime import date
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from docx import Document as WordDocument
from pypdf import PdfReader

from app.application.reading import ChunkPreview, ReferenceSource, ReferenceView
from app.core.config import Settings
from app.db.base import utc_now
from app.domain.documents import ActionItem, Participant, SummaryDocument, TranscriptDocument, Turn
from app.output.exporters import render_document


def export_settings() -> Settings:
    """Choose default container fonts or local Windows test fonts."""
    settings = Settings(_env_file=None, public_base_url="https://meeting.test")
    if settings.pdf_font_regular.is_file() and settings.pdf_font_bold.is_file():
        return settings
    regular, bold = Path("C:/Windows/Fonts/arial.ttf"), Path("C:/Windows/Fonts/arialbd.ttf")
    if not regular.is_file() or not bold.is_file():
        pytest.skip("Set PDF_FONT_REGULAR/PDF_FONT_BOLD to Cyrillic TrueType fonts")
    return settings.model_copy(update={"pdf_font_regular": regular, "pdf_font_bold": bold})


def sample_documents() -> tuple[TranscriptDocument, SummaryDocument, list[ReferenceView]]:
    """Create reusable artificial documents that require multiple PDF pages."""
    meeting, target, chunk = uuid4(), uuid4(), uuid4()
    common = {
        "title": "Планирование проекта",
        "meeting_id": meeting,
        "revision": 1,
        "recorded_at": date(2026, 12, 8),
        "updated_at": utc_now(),
        "participants": [Participant(speaker_id="SPEAKER_00", name="Анна", source="manual")],
    }
    transcript = TranscriptDocument.model_validate(
        common
        | {
            "duration_seconds": 85,
            "timestamp_level": "word",
            "language": "ru",
            "turns": [
                Turn(
                    id=uuid4(),
                    speaker_id="SPEAKER_00",
                    speaker_name="Анна",
                    start=index,
                    end=index + 1,
                    text=f"Уточнили сроки передачи документа и описали следующий шаг. Реплика {index}.",
                )
                for index in range(32)
            ],
        }
    )
    summary = SummaryDocument.model_validate(
        common
        | {
            "short_summary": "Команда согласовала порядок подготовки документов.",
            "detailed_summary": "В итоговый текст внесли уточнения.",
            "action_items": [ActionItem(task="Подготовить документ", owner="Анна", deadline=None)],
        }
    )
    link = ReferenceView(
        id=uuid4(),
        mention_id=uuid4(),
        score=0.93,
        source=ReferenceSource(
            meeting_id=meeting,
            revision=1,
            turn_id=transcript.turns[0].id,
            timestamp=0,
            mention="следующий шаг",
        ),
        target=ChunkPreview(
            meeting_id=target,
            meeting_title="Встреча по подготовке",
            recorded_at=date(2026, 12, 2),
            revision=1,
            chunk_id=chunk,
            source_type="summary",
            turn_id=None,
            section_key="decisions",
            speaker_name=None,
            start=None,
            end=None,
            char_start=0,
            char_end=20,
            text="Проверили документ.",
            url=f"/meetings/{target}?view=summary&chunk={chunk}",
        ),
    )
    return transcript, summary, [link]


def test_six_exports_readable() -> None:
    """Parse all formats and verify Cyrillic, generated links and multiple PDF pages."""
    settings = export_settings()
    transcript, summary, links = sample_documents()
    for document in (transcript, summary):
        markdown = render_document(document, links, settings, "md").decode()
        assert "Планирование проекта" in markdown and "https://meeting.test/meetings/" in markdown
        word = WordDocument(BytesIO(render_document(document, links, settings, "docx")))
        assert word.paragraphs[0].text == "Планирование проекта"
        assert any(
            "https://meeting.test/meetings/" in relationship.target_ref
            for relationship in word.part.rels.values()
            if relationship.is_external
        )
        pdf = PdfReader(BytesIO(render_document(document, links, settings, "pdf")))
        body = "\n".join(page.extract_text() for page in pdf.pages)
        assert "Планирование проекта" in body and "Проверили документ." in body
        if document is transcript:
            assert len(pdf.pages) >= 2 and "Реплика 31." in body
        assert any(
            "https://meeting.test/meetings/"
            in annotation.get_object().get("/A", {}).get("/URI", "")
            for page in pdf.pages
            for annotation in page.get("/Annots", [])
        )
