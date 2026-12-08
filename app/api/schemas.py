"""Published FastAPI contract models, validation rules and OpenAPI examples."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, SecretStr

from app.application.reading import PublicationStatus, ReferenceView
from app.db.models import IndexStatus, JobStatus, JobType, MeetingStatus, Stage
from app.domain.documents import (
    DocumentModel,
    NonBlank,
    Participant,
    PreviousMeetingMention,
    SummaryContent,
    SummaryDocument,
    TranscriptDocument,
)


class HealthResponse(BaseModel):
    """Minimal liveness or readiness information."""

    status: str
    service: str
    version: str


class APIErrorInfo(BaseModel):
    """Machine-readable failure metadata without provider data or private paths."""

    code: str = Field(examples=["conflict"])
    message: str = Field(examples=["The draft revision changed"])
    request_id: str = Field(description="Identifier for locating this failure in service logs")
    details: list[dict[str, str]] | None = Field(
        default=None, description="Optional field locations and issue types for validation errors"
    )


class APIErrorResponse(BaseModel):
    """Uniform failure envelope for public and administrative requests."""

    error: APIErrorInfo


class LoginRequest(BaseModel):
    """Administrator credentials passed in a JSON body."""

    model_config = ConfigDict(extra="forbid")
    username: str = Field(
        min_length=1, max_length=64, description="Bootstrap administrator username"
    )
    password: SecretStr = Field(min_length=1, max_length=1024, description="Administrator password")


class TokenResponse(BaseModel):
    """A short-lived access token and its lifetime in seconds."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Access token lifetime in seconds", examples=[3600])


class AdminIdentity(BaseModel):
    """Public fields of the authenticated administrator."""

    username: str


class ExpectedRevision(BaseModel):
    """Require the revision most recently observed by the editor."""

    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1, description="Current draft revision", examples=[2])


def calendar_date(value: object) -> object:
    """Prevent date-only API inputs from being coerced from Unix timestamps."""
    if (
        type(value) is date
        or isinstance(value, str)
        and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)
    ):
        return value
    raise ValueError("Expected a date in YYYY-MM-DD format")


DateOnly = Annotated[date, BeforeValidator(calendar_date)]


class UploadFields(DocumentModel):
    """Meeting metadata accompanying the multipart original audio."""

    title: NonBlank = Field(max_length=300, description="Meeting title", examples=["Планирование"])
    recorded_at: DateOnly = Field(description="Date of actual recording", examples=["2026-12-01"])
    description: str | None = Field(
        default=None, max_length=4000, description="Optional meeting description"
    )
    num_speakers: int | None = Field(
        default=None, ge=1, le=100, description="Expected number of speakers if known", examples=[2]
    )
    denoise: bool = Field(True, description="Enable audio denoising before transcription")
    language: str | None = Field(
        default=None,
        pattern=r"^[a-z]{2,3}(-[A-Z]{2})?$",
        description="Language hint. Null lets the speech provider detect the language.",
        examples=["ru"],
    )


class QueuedMeeting(BaseModel):
    """IDs and polling endpoint of a queued meeting."""

    meeting_id: UUID
    job_id: UUID
    status: Literal["QUEUED"] = "QUEUED"
    publication_status: Literal["DRAFT"] = "DRAFT"

    status_url: str = Field(description="Relative endpoint for administrative progress")


class JobDetail(BaseModel):
    """Sanitized state of a persistent work item."""

    model_config = ConfigDict(from_attributes=True)
    id: UUID
    meeting_id: UUID | None
    type: JobType
    status: JobStatus
    stage: Stage | None
    progress: dict[str, int | str] | None
    attempts: int
    max_attempts: int
    available_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    last_error: str | None = Field(description="Sanitized description of the last failed attempt")


class MeetingStatusResponse(BaseModel):
    """Administrative processing metadata for one meeting."""

    meeting_id: UUID
    job_id: UUID | None
    status: MeetingStatus
    stage: Stage | None = Field(description="Most recent processing stage, if assigned")
    progress: dict[str, int | str] | None = Field(
        description="Stage-specific counters, if available",
        examples=[{"completed": 4, "total": 12, "unit": "audio_chunks"}],
    )
    publication_status: Literal["DRAFT", "PUBLISHED"]
    revision: int | None
    updated_at: datetime
    error: dict[str, str | None] | None


class MetadataPatch(ExpectedRevision):
    """Editable title, time of recording, and description."""

    title: NonBlank | None = Field(default=None, max_length=300)
    recorded_at: DateOnly | None = Field(
        default=None, description="Date of actual recording. Omit to keep the current date."
    )
    description: str | None = Field(
        default=None, max_length=4000, description="Null clears the description. Omit to keep it."
    )


class TurnEdit(DocumentModel):
    """Text replacement for an existing stable turn."""

    id: UUID
    text: NonBlank = Field(
        max_length=100_000,
        description="Replacement text. Turn timestamps and speaker ID are preserved.",
        examples=["Исправленная реплика."],
    )


class TranscriptPatch(ExpectedRevision):
    """Transcript text replacements scoped to one draft."""

    turns: list[TurnEdit] = Field(min_length=1, max_length=10_000)


class ParticipantEdit(DocumentModel):
    """A manual speaker label override, with explicit null for an unnamed speaker."""

    speaker_id: NonBlank = Field(max_length=100)
    name: NonBlank | None = Field(
        max_length=180, description="Manual display name. Null keeps the speaker unnamed."
    )


class ParticipantsPatch(ExpectedRevision):
    """Manual participant updates scoped to one draft."""

    participants: list[ParticipantEdit] = Field(min_length=1, max_length=100)


class SummaryEdit(ExpectedRevision, SummaryContent):
    """Replace editable Summary text while preserving server-owned references."""


class RegenerateRequest(ExpectedRevision):
    """Confirm replacement of the current Summary."""

    confirm_overwrite: bool = Field(False, description="Allow regeneration of the existing Summary")


class PublishRequest(ExpectedRevision):
    """Publish a ready draft, with optional acceptance of stale editable Summary text."""

    confirm_stale_summary: bool = Field(
        False, description="Publish with the current Summary after transcript or participant edits"
    )


class MeetingItem(DocumentModel):
    """Metadata for a single visible snapshot."""

    id: UUID
    title: str
    recorded_at: date = Field(description="Calendar date of the recording", examples=["2026-12-01"])
    description: str | None
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None = Field(description="Publication time in UTC, if published")
    status: MeetingStatus
    publication_status: PublicationStatus
    revision: int
    participants: list[Participant]
    tags: list[str]
    duration_seconds: float | None = Field(description="Verified audio duration in seconds")
    available_documents: list[Literal["transcript", "summary"]]


class DraftMeetingItem(MeetingItem):
    """Additional status fields that are only visible to the administrator."""

    index_status: IndexStatus
    summary_stale: bool
    active_job: JobDetail | None = None
    error: dict[str, str | None] | None = None


class MeetingList(DocumentModel):
    """Stable paginated list of meetings."""

    items: list[DraftMeetingItem | MeetingItem]
    total: int = Field(description="Total visible meetings matching the requested filters")
    limit: int = Field(examples=[20])
    offset: int = Field(examples=[0])


class TranscriptResponse(TranscriptDocument):
    """Canonical transcript rendered with currently visible reference links."""

    references: list[ReferenceView]
    references_updated_at: datetime | None


class SummaryResponse(SummaryDocument):
    """Canonical Summary rendered with currently visible reference links."""

    references: list[ReferenceView]
    references_updated_at: datetime | None


class ReferencesResponse(DocumentModel):
    """Confirmed links and, for drafts, unresolved mentions."""

    references: list[ReferenceView]
    unresolved_mentions: list[PreviousMeetingMention] = Field(default_factory=list)
