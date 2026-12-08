"""HTTP entry points for submitting and following administrative work."""

from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy import select
from starlette.datastructures import UploadFile

from app.api.dependencies import publication_service, require_admin
from app.api.routes.documents import meeting_item
from app.api.schemas import (
    DraftMeetingItem,
    ExpectedRevision,
    JobDetail,
    MeetingItem,
    MeetingStatusResponse,
    MetadataPatch,
    ParticipantsPatch,
    PublishRequest,
    QueuedMeeting,
    RegenerateRequest,
    SummaryEdit,
    TranscriptPatch,
    UploadFields,
)
from app.application.meetings import MeetingService, UploadMetadata, require_meeting
from app.application.publication import MetadataEdit, PublicationService, RevisionEdits
from app.core.exceptions import NotFoundError
from app.db.models import Job, JobType, MeetingRevision
from app.domain.documents import SummaryContent
from app.storage.files import safe_filename

router = APIRouter(prefix="/v1/meetings", tags=["meetings"])
jobs_router = APIRouter(prefix="/v1/jobs", tags=["jobs"], dependencies=[Depends(require_admin)])
_Admin = Annotated[str, Depends(require_admin)]


def meeting_service(request: Request) -> MeetingService:
    """Return the meeting service configured for the API process."""
    return cast(MeetingService, request.app.state.meeting_service)


_Service = Annotated[MeetingService, Depends(meeting_service)]
_Publication = Annotated[PublicationService, Depends(publication_service)]
_UPLOAD_SCHEMA = UploadFields.model_json_schema()
_UPLOAD_SCHEMA["properties"]["file"] = {
    "type": "string",
    "format": "binary",
    "description": "Original audio",
}
_UPLOAD_SCHEMA["required"].append("file")


@router.post(
    "",
    status_code=202,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": _UPLOAD_SCHEMA}},
        },
    },
)
async def upload(request: Request, _admin: _Admin, service: _Service) -> QueuedMeeting:
    """Store the input and queue processing without running any ML in the API."""
    # Parse only after the authorization dependency succeeds, before spooling any upload.
    async with request.form(max_files=1, max_fields=6, max_part_size=20_000) as form:
        if len(form.multi_items()) != len(form):
            raise HTTPException(422, "Repeated multipart fields are not supported")
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise HTTPException(422, "The file part is required")
        try:
            fields = UploadFields.model_validate(
                {key: value for key, value in form.items() if key != "file"}
            )
        except ValidationError as exc:
            raise RequestValidationError(exc.errors()) from exc
        job = await run_in_threadpool(
            service.upload,
            file.file,
            file.filename,
            UploadMetadata(**fields.model_dump()),
        )
    if job.meeting_id is None:
        raise RuntimeError("Upload did not create a meeting")
    return QueuedMeeting(
        meeting_id=job.meeting_id, job_id=job.id, status_url=f"/v1/meetings/{job.meeting_id}/status"
    )


@router.get("/{meeting_id}/status")
def status(meeting_id: UUID, _admin: _Admin, service: _Service) -> MeetingStatusResponse:
    """Expose the current draft processing status and last job stage."""
    with service.queue.factory() as session:
        meeting = require_meeting(session, meeting_id)
        revision = (
            session.get(MeetingRevision, meeting.draft_revision_id)
            if meeting.draft_revision_id
            else None
        )
        job = session.scalars(
            select(Job)
            .where(
                Job.meeting_id == meeting.id,
                Job.target_revision_id == meeting.draft_revision_id,
            )
            .order_by(Job.created_at.desc(), Job.id)
        ).first()
        return MeetingStatusResponse(
            meeting_id=meeting_id,
            status=meeting.status,
            stage=job.stage if job else meeting.stage,
            progress=job.progress if job else None,
            job_id=job.id if job else None,
            publication_status="PUBLISHED" if meeting.published_revision_id else "DRAFT",
            revision=revision.revision if revision else None,
            updated_at=meeting.updated_at,
            error={"code": meeting.error_code, "message": meeting.error_message}
            if meeting.error_code
            else None,
        )


@jobs_router.get("/{job_id}")
def job_detail(job_id: UUID, service: _Service) -> JobDetail:
    """Get status of an administrative background job."""
    with service.queue.factory() as session:
        job = session.get(Job, job_id)
        if job is None:
            raise NotFoundError("Job not found")
        return JobDetail.model_validate(job)


@router.get("/{meeting_id}/audio", response_class=FileResponse)
def audio(meeting_id: UUID, _admin: _Admin, service: _Service) -> FileResponse:
    """Stream the administrator-only original with a safe filename and no cache."""
    with service.queue.factory() as session:
        meeting = require_meeting(session, meeting_id)
        try:
            path = service.storage.original(meeting_id, meeting.audio_path)
        except (FileNotFoundError, ValueError) as exc:
            raise NotFoundError("Original audio not found") from exc
    return FileResponse(
        path,
        filename=safe_filename(meeting.original_filename),
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/{meeting_id}/retry", status_code=202)
def retry(
    meeting_id: UUID,
    payload: ExpectedRevision,
    _admin: _Admin,
    service: _Service,
) -> JobDetail:
    """Requeue the active draft's failed job with an optimistic revision check."""
    return JobDetail.model_validate(service.retry(meeting_id, payload.expected_revision))


def _metadata(
    service: PublicationService, revision: MeetingRevision, *, draft: bool
) -> MeetingItem:
    with service.queue.factory() as session:
        return meeting_item(require_meeting(session, revision.meeting_id), revision, draft=draft)


@router.patch("/{meeting_id}", response_model=DraftMeetingItem)
def edit_metadata(
    meeting_id: UUID,
    payload: MetadataPatch,
    _admin: _Admin,
    service: _Publication,
) -> MeetingItem:
    """Create a new draft with the changed meeting metadata."""
    if payload.model_fields_set == {"expected_revision"}:
        raise HTTPException(422, "Include at least one editable field")
    if ("title" in payload.model_fields_set and payload.title is None) or (
        "recorded_at" in payload.model_fields_set and payload.recorded_at is None
    ):
        raise HTTPException(422, "title and recorded_at cannot be null")
    changes = RevisionEdits(
        metadata=MetadataEdit(
            title=payload.title,
            recorded_at=payload.recorded_at,
            description=payload.description,
            set_description="description" in payload.model_fields_set,
        )
    )
    return _metadata(
        service, service.edit(meeting_id, payload.expected_revision, changes), draft=True
    )


@router.patch("/{meeting_id}/transcript", response_model=DraftMeetingItem)
def edit_transcript(
    meeting_id: UUID,
    payload: TranscriptPatch,
    _admin: _Admin,
    service: _Publication,
) -> MeetingItem:
    """Replace existing turn text while preserving anchors and times."""
    texts = {item.id: item.text for item in payload.turns}
    if len(texts) != len(payload.turns):
        raise HTTPException(422, "Duplicate turn IDs")
    changes = RevisionEdits(texts=texts)
    return _metadata(
        service, service.edit(meeting_id, payload.expected_revision, changes), draft=True
    )


@router.patch("/{meeting_id}/participants", response_model=DraftMeetingItem)
def edit_participants(
    meeting_id: UUID,
    payload: ParticipantsPatch,
    _admin: _Admin,
    service: _Publication,
) -> MeetingItem:
    """Store explicit manual speaker overrides and update participant tags."""
    names = {item.speaker_id: item.name for item in payload.participants}
    if len(names) != len(payload.participants):
        raise HTTPException(422, "Duplicate speaker IDs")
    changes = RevisionEdits(names=names)
    return _metadata(
        service, service.edit(meeting_id, payload.expected_revision, changes), draft=True
    )


@router.put("/{meeting_id}/summary", response_model=DraftMeetingItem)
def edit_summary(
    meeting_id: UUID,
    payload: SummaryEdit,
    _admin: _Admin,
    service: _Publication,
) -> MeetingItem:
    """Replace editable Summary text while preserving transcript and publication."""
    changes = RevisionEdits(
        summary=SummaryContent.model_validate(payload.model_dump(exclude={"expected_revision"}))
    )
    return _metadata(
        service, service.edit(meeting_id, payload.expected_revision, changes), draft=True
    )


@router.post("/{meeting_id}/regenerate-summary", status_code=202)
def regenerate(
    meeting_id: UUID,
    payload: RegenerateRequest,
    _admin: _Admin,
    service: _Publication,
) -> JobDetail:
    """Confirm and queue regeneration while preserving the previous Summary."""
    return JobDetail.model_validate(
        service.request_job(
            meeting_id,
            payload.expected_revision,
            JobType.REGENERATE_SUMMARY,
            confirm=payload.confirm_overwrite,
        )
    )


@router.post("/{meeting_id}/reindex", status_code=202)
def reindex(
    meeting_id: UUID,
    payload: ExpectedRevision,
    _admin: _Admin,
    service: _Publication,
) -> JobDetail:
    """Queue indexing and relinking of the requested draft."""
    return JobDetail.model_validate(
        service.request_job(meeting_id, payload.expected_revision, JobType.REINDEX_MEETING)
    )


@router.post("/{meeting_id}/publish", response_model=MeetingItem)
def publish(
    meeting_id: UUID,
    payload: PublishRequest,
    _admin: _Admin,
    service: _Publication,
) -> MeetingItem:
    """Atomically publish a ready draft after explicit stale Summary confirmation."""
    revision = service.publish(
        meeting_id, payload.expected_revision, confirm_stale=payload.confirm_stale_summary
    )
    return _metadata(service, revision, draft=False)


@router.post("/{meeting_id}/unpublish", status_code=204)
def unpublish(
    meeting_id: UUID,
    payload: ExpectedRevision,
    _admin: _Admin,
    service: _Publication,
) -> Response:
    """Revoke public access immediately while retaining the working draft."""
    service.unpublish(meeting_id, payload.expected_revision)
    return Response(status_code=204)


@router.delete("/{meeting_id}", status_code=202)
def delete_meeting(
    meeting_id: UUID,
    _admin: _Admin,
    service: _Publication,
    expected_revision: Annotated[int, Query(ge=1)],
) -> JobDetail:
    """Tombstone public data and queue physical cleanup."""
    return JobDetail.model_validate(service.delete(meeting_id, expected_revision))
