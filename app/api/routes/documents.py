"""Published and draft document views with revision-aware visibility."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies import draft_view, publication_service, session_factory
from app.api.schemas import (
    DateOnly,
    DraftMeetingItem,
    JobDetail,
    MeetingItem,
    MeetingList,
    ReferencesResponse,
    SummaryResponse,
    TranscriptResponse,
)
from app.application.jobs import ACTIVE_STATUSES
from app.application.meetings import require_meeting
from app.application.publication import PublicationService, read_revision, select_revision
from app.application.reading import (
    ChunkPreview,
    ListFilters,
    PublicationStatus,
    ReferenceView,
    meeting_list,
    visible_references,
)
from app.core.exceptions import ConflictError, NotFoundError, PipelineError
from app.db.models import IndexStatus, Job, Meeting, MeetingRevision, MeetingStatus
from app.domain.documents import (
    Participant,
    PreviousMeetingMention,
    TranscriptContent,
    TranscriptDocument,
)
from app.output.documents import Document, reference_markdown, render_markdown
from app.output.exporters import MIME_TYPES, ExportFormat
from app.rag.chunking import DocumentType
from app.storage.files import safe_filename

router = APIRouter(prefix="/v1/meetings", tags=["documents"])
chunks_router = APIRouter(prefix="/v1/chunks", tags=["chunks"])
_Draft = Annotated[bool, Depends(draft_view)]
_Factory = Annotated[sessionmaker[Session], Depends(session_factory)]
_Publication = Annotated[PublicationService, Depends(publication_service)]
_NO_STORE = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_MARKDOWN: dict[int | str, dict[str, object]] = {200: {"content": {"text/markdown": {}}}}


def meeting_item(
    meeting: Meeting,
    revision: MeetingRevision,
    *,
    draft: bool,
    active_job: Job | None = None,
) -> MeetingItem | DraftMeetingItem:
    """Assemble a response solely from the requested metadata snapshot."""
    fields = {
        "id": meeting.id,
        "title": revision.title,
        "recorded_at": revision.recorded_at,
        "description": revision.description,
        "created_at": meeting.created_at,
        "updated_at": revision.updated_at,
        "published_at": meeting.published_at,
        "status": meeting.status if draft else MeetingStatus.COMPLETED,
        "publication_status": "PUBLISHED" if meeting.published_revision_id else "DRAFT",
        "revision": revision.revision,
        "tags": revision.tags_json,
        "participants": [
            Participant.model_validate(person) for person in revision.participants_json
        ],
        "duration_seconds": meeting.duration_seconds,
        "available_documents": ["transcript", "summary"] if revision.artifact_path else [],
    }
    if not draft:
        return MeetingItem.model_validate(fields)
    return DraftMeetingItem.model_validate(
        fields
        | {
            "index_status": revision.index_status,
            "summary_stale": revision.summary_stale,
            "active_job": JobDetail.model_validate(active_job) if active_job else None,
            "error": {"code": meeting.error_code, "message": meeting.error_message}
            if meeting.error_code
            else None,
        }
    )


@router.get("")
def list_meetings(
    draft: _Draft,
    factory: _Factory,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str | None, Query(max_length=300)] = None,
    date_from: Annotated[
        DateOnly | None,
        Query(description="Earliest recording date, inclusive", examples=["2026-12-01"]),
    ] = None,
    date_to: Annotated[
        DateOnly | None,
        Query(description="Latest recording date, inclusive", examples=["2026-12-31"]),
    ] = None,
    participant: Annotated[str | None, Query(max_length=180)] = None,
    status: MeetingStatus | None = None,
    publication_status: PublicationStatus | None = None,
    sort: Literal["recorded_at_desc"] = "recorded_at_desc",
) -> MeetingList:
    """List visible snapshots with stable UTF-8 search and date pagination."""
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, "date_from must not be after date_to")
    if not draft and (status is not None or publication_status is not None):
        raise HTTPException(403, "Processing filters require an administrative draft view")
    with factory() as session:
        session.connection().exec_driver_sql("BEGIN")
        records, count = meeting_list(
            session,
            draft=draft,
            filters=ListFilters(
                q,
                date_from,
                date_to,
                participant,
                status,
                publication_status,
            ),
            limit=limit,
            offset=offset,
        )
        return MeetingList(
            items=[meeting_item(meeting, revision, draft=draft) for meeting, revision in records],
            total=count,
            limit=limit,
            offset=offset,
        )


@router.get("/{meeting_id}")
def detail(meeting_id: UUID, draft: _Draft, factory: _Factory) -> DraftMeetingItem | MeetingItem:
    """Get metadata of a single visible snapshot."""
    with factory() as session:
        session.connection().exec_driver_sql("BEGIN")
        meeting = require_meeting(session, meeting_id)
        revision = select_revision(session, meeting, draft=draft)
        job = (
            session.scalars(
                select(Job)
                .where(
                    Job.meeting_id == meeting.id,
                    Job.target_revision_id == revision.id,
                    Job.status.in_(ACTIVE_STATUSES),
                )
                .order_by(Job.created_at.desc(), Job.id)
            ).first()
            if draft
            else None
        )
        return meeting_item(meeting, revision, draft=draft, active_job=job)


def document_bundle(
    service: PublicationService,
    meeting_id: UUID,
    draft: bool,
) -> tuple[MeetingRevision, list[ReferenceView]]:
    """Read one authorized revision and its confirmed links in a SQLite read snapshot."""
    with service.queue.factory() as session:
        session.connection().exec_driver_sql("BEGIN")
        meeting = require_meeting(session, meeting_id)
        revision = select_revision(session, meeting, draft=draft)
        return revision, visible_references(session, revision)


def _markdown(document: Document, references: list[ReferenceView], request: Request) -> Response:
    links = reference_markdown(references, request.app.state.settings.public_base_url)
    return Response(render_markdown(document, links), media_type="text/markdown", headers=_NO_STORE)


@router.get("/{meeting_id}/transcript", response_model=TranscriptResponse, responses=_MARKDOWN)
def transcript_view(
    meeting_id: UUID,
    request: Request,
    draft: _Draft,
    service: _Publication,
    format: Literal["json", "md"] = "json",
) -> TranscriptResponse | Response:
    """Return the selected Transcript in canonical JSON or derived Markdown."""
    revision, references = document_bundle(service, meeting_id, draft)
    if draft and not revision.artifact_path:
        try:
            checkpoint = service.storage.transcript_checkpoint(meeting_id, revision.id)
            content = TranscriptContent.model_validate_json(checkpoint.read_bytes())
        except (OSError, ValueError) as exc:
            raise ConflictError("Transcript is not ready") from exc
        transcript = TranscriptDocument(
            **content.model_dump(),
            meeting_id=meeting_id,
            title=revision.title,
            revision=revision.revision,
            recorded_at=revision.recorded_at,
            updated_at=revision.updated_at,
        )
    else:
        transcript, _ = read_revision(service.storage, revision)
    if format == "md":
        return _markdown(transcript, references, request)
    return TranscriptResponse.model_validate(
        transcript.model_dump()
        | {
            "mentions": revision.mentions_json if draft else [],
            "references": references,
            "references_updated_at": revision.references_updated_at,
        }
    )


@router.get("/{meeting_id}/summary", response_model=SummaryResponse, responses=_MARKDOWN)
def summary_view(
    meeting_id: UUID,
    request: Request,
    draft: _Draft,
    service: _Publication,
    format: Literal["json", "md"] = "json",
) -> SummaryResponse | Response:
    """Return the selected Summary in canonical JSON or derived Markdown."""
    revision, references = document_bundle(service, meeting_id, draft)
    _, summary = read_revision(service.storage, revision)
    if format == "md":
        return _markdown(summary, references, request)
    return SummaryResponse.model_validate(
        summary.model_dump()
        | {
            "references_to_previous_meetings": revision.mentions_json if draft else [],
            "references": references,
            "references_updated_at": revision.references_updated_at,
        }
    )


@router.get("/{meeting_id}/references")
def references_view(meeting_id: UUID, draft: _Draft, service: _Publication) -> ReferencesResponse:
    """List live evidence links and expose unresolved mentions only for drafts."""
    revision, references = document_bundle(service, meeting_id, draft)
    confirmed = {item.mention_id for item in references}
    unresolved = []
    if draft:
        unresolved = [
            item
            for value in revision.mentions_json
            if (item := PreviousMeetingMention.model_validate(value)).mention_id not in confirmed
        ]
    return ReferencesResponse(references=references, unresolved_mentions=unresolved)


@router.get(
    "/{meeting_id}/exports/{document_type}",
    response_class=FileResponse,
    responses={200: {"content": {mime.split(";")[0]: {} for mime in MIME_TYPES.values()}}},
)
def export_document(
    meeting_id: UUID,
    document_type: DocumentType,
    request: Request,
    draft: _Draft,
    service: _Publication,
    format: ExportFormat,
) -> FileResponse:
    """Render one PDF, DOCX or Markdown with a UTF-8 download name and current links."""
    for _ in range(2):
        revision, refs = document_bundle(service, meeting_id, draft)
        if revision.artifact_path is None:
            raise ConflictError("Meeting documents are not ready")
        try:
            path = request.app.state.export_service.cached(revision, refs, document_type, format)
        except (OSError, PipelineError) as exc:
            raise HTTPException(503, "Document rendering unavailable") from exc
        latest, latest_refs = document_bundle(service, meeting_id, draft)
        if latest.id == revision.id and latest_refs == refs:
            return FileResponse(
                path,
                media_type=MIME_TYPES[format],
                filename=f"{safe_filename(revision.title)} - {document_type}.{format}",
                headers=_NO_STORE,
            )
    raise ConflictError("The published document or references changed during generation")


@chunks_router.get("/{chunk_id}")
def chunk_view(chunk_id: UUID, request: Request, draft: _Draft, factory: _Factory) -> ChunkPreview:
    """Fetch one Qdrant payload and authorize it against the current SQLite snapshot."""
    try:
        result = request.app.state.qdrant.retrieve([chunk_id]).get(chunk_id)
    except PipelineError as exc:
        raise HTTPException(503, "Chunk index unavailable") from exc
    if result is None:
        raise NotFoundError("Chunk not found")
    chunk, _ = result
    with factory() as session:
        session.connection().exec_driver_sql("BEGIN")
        meeting = require_meeting(session, chunk.meeting_id)
        revision = select_revision(session, meeting, draft=draft)
        if (
            revision.id != chunk.revision_id
            or revision.index_status != IndexStatus.READY
            or revision.revision != chunk.revision
            or revision.recorded_at != chunk.recorded_at
            or revision.title != chunk.meeting_title
        ):
            raise NotFoundError("Chunk not found")
    return ChunkPreview.from_chunk(chunk)
