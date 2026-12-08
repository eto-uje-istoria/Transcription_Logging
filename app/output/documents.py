"""Deterministic Markdown and canonical JSON for immutable revisions."""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from app.domain.documents import SummaryDocument, TranscriptDocument

if TYPE_CHECKING:
    from app.application.reading import ReferenceView

Document = SummaryDocument | TranscriptDocument
SUMMARY_SECTIONS = (
    ("short_summary", "Краткое резюме"),
    ("detailed_summary", "Подробное резюме"),
    ("goals", "Цели"),
    ("key_points", "Ключевые моменты"),
    ("decisions", "Решения"),
    ("action_items", "Задачи"),
    ("risks", "Риски"),
    ("open_questions", "Открытые вопросы"),
)


def timestamp(seconds: float) -> str:
    """Render a recording offset as HH:MM:SS."""
    hours, remainder = divmod(int(seconds), 3600)
    minutes, remaining_seconds = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{remaining_seconds:02}"


def escape_markdown(text: str) -> str:
    """Escape user/provider text in Markdown paragraphs, headings and inline labels."""
    return (
        re.sub(r"([\\`*_{}\[\]()#+\-!.|~])", r"\\\1", html.escape(text, quote=False))
        .replace("\n", " ")
        .replace("\r", " ")
    )


def summary_sections(document: SummaryDocument) -> Iterable[tuple[str, str, list[str]]]:
    """Yield visible section content with stable section identifiers."""
    for key, heading in SUMMARY_SECTIONS:
        value = getattr(document, key)
        if key == "action_items":
            yield (
                key,
                heading,
                [
                    f"{item.task} · {item.owner or 'Ответственный не указан'} · {item.deadline or 'Срок не указан'}"
                    for item in document.action_items
                ],
            )
        else:
            yield key, heading, ([value] if value else []) if isinstance(value, str) else value


def render_markdown(document: Document, reference_lines: Iterable[str] = ()) -> str:
    """Render an escaped document and trusted reference lines."""
    names = ", ".join(person.name or person.speaker_id for person in document.participants) or "—"
    lines = [
        f"# {escape_markdown(document.title)}",
        "",
        f"Дата записи · {document.recorded_at}",
        f"Участники · {escape_markdown(names)}",
        f"Обновлено · {document.updated_at.isoformat()}",
        "",
    ]
    if isinstance(document, TranscriptDocument):
        for turn in document.turns:
            label = escape_markdown(turn.speaker_name or turn.speaker_id)
            overlap = " · одновременная речь" if turn.overlap else ""
            lines.extend(
                [
                    f'<a id="turn-{turn.id}"></a>',
                    f"**[{timestamp(turn.start)}–{timestamp(turn.end)}] {label}{overlap}**",
                    "",
                    escape_markdown(turn.text),
                    "",
                ]
            )
    else:
        for key, heading, items in summary_sections(document):
            lines.extend([f'<a id="section-{key}"></a>', f"## {heading}", ""])
            lines.extend([f"- {escape_markdown(item)}" for item in items] or ["—"])
            lines.append("")
    references = list(reference_lines)
    if references:
        lines.extend(["## Связанные встречи", "", *references, ""])
    return "\n".join(lines)


def public_link(base_url: str, relative_url: str) -> str | None:
    """Construct an export URL from the configured frontend base and a trusted route."""
    return quote(f"{base_url}{relative_url}", safe=":/?&=._-%") if base_url else None


def reference_markdown(references: list[ReferenceView], base_url: str = "") -> list[str]:
    """Render confirmed target labels with optional absolute frontend links."""
    lines = []
    for item in references:
        target = item.target
        title = escape_markdown(target.meeting_title)
        label = f"{title} · {target.recorded_at}"
        if url := public_link(base_url, target.url):
            label = f"[{label}](<{url}>)"
        lines.append(f"- {label} · {escape_markdown(target.text)}")
    return lines


def revision_bytes(transcript: TranscriptDocument, summary: SummaryDocument) -> dict[str, bytes]:
    """Build the four artifacts for one revision before committing its storage pointer."""
    return {
        f"{name}.{extension}": content.encode("utf-8")
        for name, document in (("transcript", transcript), ("summary", summary))
        for extension, content in (
            ("json", document.model_dump_json(indent=2) + "\n"),
            ("md", render_markdown(document)),
        )
    }


def read_documents(paths: dict[str, Path]) -> tuple[TranscriptDocument, SummaryDocument]:
    """Load both canonical JSON documents from validated paths."""
    return (
        TranscriptDocument.model_validate_json(paths["transcript.json"].read_bytes()),
        SummaryDocument.model_validate_json(paths["summary.json"].read_bytes()),
    )
