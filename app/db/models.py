"""Persistence models for snapshots, work leases and reference metadata."""

from datetime import date, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Enum,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, UTCDateTime, utc_now


class MeetingStatus(StrEnum):
    """Operational status independent of publication."""

    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class JobStatus(StrEnum):
    """Persistent state of one execution request."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class JobType(StrEnum):
    """Operations executed by the single worker."""

    PROCESS_MEETING = "PROCESS_MEETING"
    REGENERATE_SUMMARY = "REGENERATE_SUMMARY"
    REINDEX_MEETING = "REINDEX_MEETING"
    RELINK_MEETING = "RELINK_MEETING"
    DELETE_MEETING = "DELETE_MEETING"
    REBUILD_INDEX = "REBUILD_INDEX"


class Stage(StrEnum):
    """Progress milestones exposed to administrators."""

    PREPROCESSING = "PREPROCESSING"
    DIARIZATION = "DIARIZATION"
    TRANSCRIBING = "TRANSCRIBING"
    ALIGNING = "ALIGNING"
    RESOLVING_SPEAKERS = "RESOLVING_SPEAKERS"
    SUMMARIZING = "SUMMARIZING"
    WRITING = "WRITING"
    LINKING = "LINKING"
    INDEXING = "INDEXING"
    FINALIZING = "FINALIZING"


class IndexStatus(StrEnum):
    """Availability of a snapshot's derived index."""

    PENDING = "PENDING"
    READY = "READY"
    FAILED = "FAILED"


class Meeting(Base):
    """Owns the original audio, processing state and both active snapshots."""

    __tablename__ = "meetings"
    __table_args__ = (
        # A pointer must refer to a revision owned by this exact meeting.
        ForeignKeyConstraint(
            ["id", "draft_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            name="fk_meeting_draft_revision",
            use_alter=True,
        ),
        ForeignKeyConstraint(
            ["id", "published_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            name="fk_meeting_published_revision",
            use_alter=True,
        ),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds > 0", name="positive_duration"
        ),
        CheckConstraint("stt_backend = 'polza'", name="polza_backend"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    original_filename: Mapped[str] = mapped_column(String(255))
    audio_path: Mapped[str] = mapped_column(String(255))
    audio_sha256: Mapped[str] = mapped_column(String(64))
    duration_seconds: Mapped[float | None]
    language: Mapped[str | None] = mapped_column(String(12))
    num_speakers: Mapped[int | None]
    denoise: Mapped[bool] = mapped_column(Boolean, default=True)
    stt_backend: Mapped[str] = mapped_column(String(16), default="polza")
    status: Mapped[MeetingStatus] = mapped_column(
        Enum(MeetingStatus, create_constraint=True), default=MeetingStatus.QUEUED, index=True
    )
    stage: Mapped[Stage | None] = mapped_column(Enum(Stage, create_constraint=True))
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(String(500))
    draft_revision_id: Mapped[UUID | None] = mapped_column(Uuid)
    published_revision_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)
    published_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class MeetingRevision(Base):
    """Revision metadata and pointers to immutable canonical JSON documents."""

    __tablename__ = "meeting_revisions"
    __table_args__ = (
        UniqueConstraint("meeting_id", "revision"),
        UniqueConstraint("meeting_id", "id", name="uq_meeting_revision_owner"),
        CheckConstraint("revision >= 1", name="positive_revision"),
        Index("ix_meeting_revisions_date_meeting", "recorded_at", "meeting_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    meeting_id: Mapped[UUID] = mapped_column(ForeignKey("meetings.id", ondelete="CASCADE"))
    revision: Mapped[int]
    title: Mapped[str] = mapped_column(String(300))
    title_normalized: Mapped[str] = mapped_column(String(600), index=True)
    recorded_at: Mapped[date]
    description: Mapped[str | None] = mapped_column(Text)
    artifact_path: Mapped[str | None] = mapped_column(String(255))
    participants_json: Mapped[list[dict[str, object]]] = mapped_column(JSON, default=list)
    tags_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    tags_normalized: Mapped[list[str]] = mapped_column(JSON, default=list)
    mentions_json: Mapped[list[dict[str, object]]] = mapped_column(JSON, default=list)
    mentions_dirty: Mapped[bool] = mapped_column(Boolean, default=False)
    link_generation: Mapped[int] = mapped_column(Integer, default=0)
    summary_stale: Mapped[bool] = mapped_column(Boolean, default=False)
    transcript_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    summary_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    references_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    indexed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)
    index_status: Mapped[IndexStatus] = mapped_column(
        Enum(IndexStatus, create_constraint=True), default=IndexStatus.PENDING
    )
    schema_version: Mapped[int] = mapped_column(Integer, default=1)


class Job(Base):
    """Queue record with a fenced lease and deduplication for unfinished work."""

    __tablename__ = "jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "target_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            name="fk_jobs_target_revision",
        ),
        Index("ix_jobs_available", "status", "available_at"),
        Index(
            "uq_jobs_active_dedup",
            "dedup_key",
            unique=True,
            sqlite_where=text("status IN ('QUEUED', 'RUNNING')"),
        ),
        CheckConstraint("attempts >= 0 AND max_attempts >= 1", name="attempt_limits"),
        CheckConstraint(
            "meeting_id IS NOT NULL OR target_revision_id IS NULL", name="revision_owner"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    meeting_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("meetings.id", ondelete="CASCADE"), index=True
    )
    target_revision_id: Mapped[UUID | None] = mapped_column(Uuid, index=True)
    type: Mapped[JobType] = mapped_column(Enum(JobType, create_constraint=True))
    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, create_constraint=True), default=JobStatus.QUEUED
    )
    stage: Mapped[Stage | None] = mapped_column(Enum(Stage, create_constraint=True))
    progress: Mapped[dict[str, int | str] | None] = mapped_column(JSON)
    attempts: Mapped[int] = mapped_column(default=0)
    max_attempts: Mapped[int]
    available_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    leased_until: Mapped[datetime | None] = mapped_column(UTCDateTime())
    heartbeat_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    lease_token: Mapped[UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_error: Mapped[str | None] = mapped_column(String(500))
    dedup_key: Mapped[str] = mapped_column(String(160))


class MeetingReference(Base):
    """Confirmed evidence linking a source mention to an earlier revision chunk."""

    __tablename__ = "meeting_references"
    __table_args__ = (
        ForeignKeyConstraint(
            ["source_meeting_id", "source_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["target_meeting_id", "target_revision_id"],
            ["meeting_revisions.meeting_id", "meeting_revisions.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("source_revision_id", "mention_id", "target_chunk_id"),
        Index("ix_meeting_references_source", "source_meeting_id", "source_revision_id"),
        Index("ix_meeting_references_target", "target_meeting_id", "target_revision_id"),
        CheckConstraint("source_meeting_id <> target_meeting_id", name="no_self_link"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    source_meeting_id: Mapped[UUID]
    source_revision_id: Mapped[UUID]
    mention_id: Mapped[UUID]
    source_turn_id: Mapped[UUID | None]
    source_timestamp: Mapped[float | None]
    mention: Mapped[str] = mapped_column(Text)
    semantic_hint: Mapped[str] = mapped_column(Text)
    target_meeting_id: Mapped[UUID]
    target_revision_id: Mapped[UUID]
    target_chunk_id: Mapped[UUID]
    target_source_type: Mapped[str] = mapped_column(String(16))
    evidence_quote: Mapped[str] = mapped_column(Text)
    target_preview: Mapped[dict[str, object]] = mapped_column(JSON)
    score: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    validation_status: Mapped[str] = mapped_column(String(16), default="confirmed")


class AdminUser(Base):
    """Persist the single bootstrap identity and its password hash."""

    __tablename__ = "admin_users"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utc_now, onupdate=utc_now)


class IndexMetadata(Base):
    """Identify the embedding space and chunk schema of the single collection."""

    __tablename__ = "index_metadata"
    __table_args__ = (CheckConstraint("dimension > 0", name="positive_dimension"),)

    collection: Mapped[str] = mapped_column(String(128), primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(128))
    dimension: Mapped[int]
    distance: Mapped[str] = mapped_column(String(16))
    chunk_schema_version: Mapped[int]
    chunk_max_bytes: Mapped[int]
    rebuild_status: Mapped[IndexStatus] = mapped_column(Enum(IndexStatus, create_constraint=True))
