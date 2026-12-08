"""Create deterministic transcript and summary fragments for one immutable snapshot."""

from collections.abc import Iterator
from datetime import date
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field

from app.domain.documents import DocumentModel, SummaryDocument, TranscriptDocument
from app.llm.context import text_spans
from app.output.documents import summary_sections

CHUNK_SCHEMA_VERSION = 1
DocumentType = Literal["transcript", "summary"]


class Chunk(DocumentModel):
    """Exact visible fragment and stable anchors kept in one Qdrant payload."""

    meeting_id: UUID
    revision_id: UUID
    revision: int
    meeting_title: str
    recorded_at: date
    recorded_date_key: int
    chunk_id: UUID
    source_type: DocumentType
    turn_id: UUID | None = None
    section_key: str | None = None
    part_index: int
    speaker_id: str | None = None
    speaker_name: str | None = None
    start: float | None = None
    end: float | None = None
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=1)
    text: str
    embedding_hash: str

    def id_for_revision(self, revision_id: UUID) -> UUID:
        """Project the same anchor to another revision for vector reuse."""
        return point_id(
            revision_id, self.source_type, self.turn_id or self.section_key, self.part_index
        )


def date_key(day: date) -> int:
    """Represent a date-only value as an integer filter for Qdrant."""
    return day.year * 10_000 + day.month * 100 + day.day


def point_id(
    revision_id: UUID,
    source_type: DocumentType,
    anchor: str | UUID | None,
    part: int,
) -> UUID:
    """Generate an idempotent Qdrant point ID scoped to the immutable revision."""
    return uuid5(revision_id, f"{source_type}:{anchor}:{part}")


def make_chunks(
    revision_id: UUID,
    transcript: TranscriptDocument,
    summary: SummaryDocument,
    maximum_bytes: int,
) -> Iterator[Chunk]:
    """Split only long turns and sections; keep exact text and character spans."""
    common = {
        "revision_id": revision_id,
        "meeting_id": transcript.meeting_id,
        "revision": transcript.revision,
        "meeting_title": transcript.title,
        "recorded_at": transcript.recorded_at,
        "recorded_date_key": date_key(transcript.recorded_at),
    }

    def fragments(text: str) -> Iterator[tuple[int, int, str]]:
        spans = (
            [(0, len(text))]
            if len(text.encode()) <= maximum_bytes
            else text_spans(text, maximum_bytes // 4)
        )
        for start, end in spans:
            if text[start:end].strip():
                yield start, end, text[start:end]

    for turn in transcript.turns:
        for part, (start, end, text) in enumerate(fragments(turn.text)):
            yield Chunk.model_validate(
                common
                | {
                    "chunk_id": point_id(revision_id, "transcript", turn.id, part),
                    "source_type": "transcript",
                    "turn_id": turn.id,
                    "part_index": part,
                    "speaker_id": turn.speaker_id,
                    "speaker_name": turn.speaker_name,
                    "start": turn.start,
                    "end": turn.end,
                    "char_start": start,
                    "char_end": end,
                    "text": text,
                    "embedding_hash": sha256(text.encode()).hexdigest(),
                }
            )

    for key, _, parts in summary_sections(summary):
        section = "\n\n".join(parts)
        for part, (start, end, text) in enumerate(fragments(section)):
            yield Chunk.model_validate(
                common
                | {
                    "chunk_id": point_id(revision_id, "summary", key, part),
                    "source_type": "summary",
                    "section_key": key,
                    "part_index": part,
                    "char_start": start,
                    "char_end": end,
                    "text": text,
                    "embedding_hash": sha256(text.encode()).hexdigest(),
                }
            )
