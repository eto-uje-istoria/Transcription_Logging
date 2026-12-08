"""Read visible meeting snapshots and reconstruct currently valid references."""

from dataclasses import dataclass
from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import Field, ValidationError
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.core.text import normalize_for_search
from app.db.models import IndexStatus, Meeting, MeetingReference, MeetingRevision, MeetingStatus
from app.domain.documents import DocumentModel
from app.rag.chunking import Chunk, DocumentType

PublicationStatus = Literal["DRAFT", "PUBLISHED"]
View = Literal["published", "draft"]


@dataclass(frozen=True)
class ListFilters:
    """Meeting metadata search on the selected snapshot."""

    q: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    participant: str | None = None
    status: MeetingStatus | None = None
    publication_status: PublicationStatus | None = None


def meeting_list(
    session: Session,
    *,
    draft: bool,
    filters: ListFilters,
    limit: int,
    offset: int,
) -> tuple[list[tuple[Meeting, MeetingRevision]], int]:
    """Filter before pagination using Unicode-normalized titles and participant tags."""
    pointer = Meeting.draft_revision_id if draft else Meeting.published_revision_id
    query = (
        select(Meeting, MeetingRevision)
        .join(MeetingRevision, MeetingRevision.id == pointer)
        .where(Meeting.deleted_at.is_(None))
    )
    if filters.q:
        query = query.where(
            MeetingRevision.title_normalized.contains(
                normalize_for_search(filters.q), autoescape=True
            )
        )
    if filters.date_from:
        query = query.where(MeetingRevision.recorded_at >= filters.date_from)
    if filters.date_to:
        query = query.where(MeetingRevision.recorded_at <= filters.date_to)
    if filters.participant:
        item = func.json_each(MeetingRevision.tags_normalized).table_valued("value")
        query = query.where(
            exists(
                select(1)
                .select_from(item)
                .where(item.c.value == normalize_for_search(filters.participant))
            )
        )
    if draft and filters.status:
        query = query.where(Meeting.status == filters.status)
    if draft and filters.publication_status:
        expression = Meeting.published_revision_id
        query = query.where(
            expression.is_not(None)
            if filters.publication_status == "PUBLISHED"
            else expression.is_(None)
        )
    count = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = session.execute(
        query.order_by(MeetingRevision.recorded_at.desc(), Meeting.id).limit(limit).offset(offset)
    )
    return [(meeting, revision) for meeting, revision in rows], count


class ReferenceSource(DocumentModel):
    """Source anchor and exact previous-meeting mention."""

    meeting_id: UUID
    revision: int
    turn_id: UUID | None
    timestamp: float | None = Field(description="Recording offset in seconds")
    mention: str


class ChunkPreview(DocumentModel):
    """Public fields of a precise source fragment."""

    meeting_id: UUID
    meeting_title: str
    recorded_at: date
    revision: int
    chunk_id: UUID
    source_type: DocumentType
    turn_id: UUID | None
    section_key: str | None
    speaker_name: str | None
    start: float | None = Field(description="Start seconds; unset for Summary")
    end: float | None = Field(description="End seconds; unset for Summary")
    char_start: int
    char_end: int
    text: str
    url: str

    @classmethod
    def from_chunk(cls, chunk: Chunk) -> "ChunkPreview":
        """Create a stable relative frontend route without rendering user-provided URLs."""
        return cls.model_validate(
            chunk.model_dump(include=set(cls.model_fields) - {"url"})
            | {
                "url": f"/meetings/{chunk.meeting_id}?view={chunk.source_type}&chunk={chunk.chunk_id}",
            }
        )


class ReferenceView(DocumentModel):
    """A confirmed link to a currently visible, exact target chunk."""

    id: UUID
    mention_id: UUID
    source: ReferenceSource
    target: ChunkPreview
    score: float
    validation_status: Literal["confirmed"] = "confirmed"


def visible_references(session: Session, revision: MeetingRevision) -> list[ReferenceView]:
    """Filter links by SQLite publication and chronology on every read."""
    rows = session.execute(
        select(MeetingReference, MeetingRevision)
        .join(
            Meeting,
            Meeting.id == MeetingReference.target_meeting_id,
        )
        .join(MeetingRevision, MeetingRevision.id == MeetingReference.target_revision_id)
        .where(
            MeetingReference.source_revision_id == revision.id,
            Meeting.published_revision_id == MeetingReference.target_revision_id,
            Meeting.deleted_at.is_(None),
            MeetingRevision.index_status == IndexStatus.READY,
            MeetingRevision.recorded_at < revision.recorded_at,
            MeetingReference.validation_status == "confirmed",
        )
        .order_by(
            MeetingReference.source_timestamp, MeetingReference.score.desc(), MeetingReference.id
        )
    )
    result = []
    for row, target in rows:
        try:
            chunk = Chunk.model_validate(row.target_preview)
        except ValidationError:
            continue
        if (
            chunk.chunk_id != row.target_chunk_id
            or chunk.revision_id != target.id
            or chunk.meeting_id != target.meeting_id
            or chunk.recorded_at != target.recorded_at
            or chunk.meeting_title != target.title
            or chunk.revision != target.revision
        ):
            continue
        result.append(
            ReferenceView(
                id=row.id,
                mention_id=row.mention_id,
                score=row.score,
                target=ChunkPreview.from_chunk(chunk),
                source=ReferenceSource(
                    meeting_id=revision.meeting_id,
                    revision=revision.revision,
                    turn_id=row.source_turn_id,
                    timestamp=row.source_timestamp,
                    mention=row.mention,
                ),
            )
        )
    return result
