"""Create durable drafts and resolve administrative views of processing."""

from dataclasses import dataclass
from datetime import date
from typing import BinaryIO
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.application.jobs import ACTIVE_STATUSES, JobQueue, writer_transaction
from app.core.exceptions import ConflictError, NotFoundError
from app.core.text import normalize_for_search
from app.db.models import Job, JobStatus, JobType, Meeting, MeetingRevision, MeetingStatus
from app.storage.files import FileStorage


@dataclass(frozen=True)
class UploadMetadata:
    """Capture validated metadata separately from the original audio stream."""

    title: str
    recorded_at: date
    description: str | None = None
    num_speakers: int | None = None
    denoise: bool = True
    language: str | None = None


def require_meeting(session: Session, meeting_id: UUID) -> Meeting:
    """Get an existing meeting whose public access has not been revoked by deletion."""
    meeting = session.get(Meeting, meeting_id)
    if meeting is None or meeting.deleted_at is not None:
        raise NotFoundError("Meeting not found")
    return meeting


class MeetingService:
    """Coordinate meeting uploads with SQLite metadata and the job queue."""

    def __init__(self, storage: FileStorage, queue: JobQueue):
        """Bind local storage and the durable queue."""
        self.storage = storage
        self.queue = queue

    def upload(self, file: BinaryIO, filename: str | None, metadata: UploadMetadata) -> Job:
        """Save validated audio and atomically create the meeting, revision and job."""
        meeting_id = uuid4()
        try:
            original = self.storage.store_audio(meeting_id, file, filename)
            with writer_transaction(self.queue.factory) as session:
                meeting = Meeting(
                    id=meeting_id,
                    original_filename=original.filename,
                    audio_path=original.relative_path,
                    audio_sha256=original.sha256,
                    duration_seconds=original.duration_seconds,
                    language=metadata.language,
                    num_speakers=metadata.num_speakers,
                    denoise=metadata.denoise,
                )
                session.add(meeting)
                session.flush()
                revision = MeetingRevision(
                    meeting_id=meeting_id,
                    revision=1,
                    title=metadata.title,
                    title_normalized=normalize_for_search(metadata.title),
                    recorded_at=metadata.recorded_at,
                    description=metadata.description,
                )
                session.add(revision)
                session.flush()
                meeting.draft_revision_id = revision.id
                return self.queue.enqueue(session, JobType.PROCESS_MEETING, meeting_id, revision.id)
        except Exception:
            self.storage.remove_meeting(meeting_id)
            raise

    def retry(self, meeting_id: UUID, expected_revision: int) -> Job:
        """Requeue the latest failed job for the active revision without duplicating it."""
        with writer_transaction(self.queue.factory) as session:
            meeting = require_meeting(session, meeting_id)
            revision = (
                session.get(MeetingRevision, meeting.draft_revision_id)
                if meeting.draft_revision_id
                else None
            )
            if revision is None or revision.revision != expected_revision:
                raise ConflictError("The draft revision changed")
            latest = session.scalars(
                select(Job)
                .where(
                    Job.meeting_id == meeting.id,
                    Job.target_revision_id == revision.id,
                )
                .order_by(Job.created_at.desc(), Job.id)
            ).first()
            if latest is not None and latest.status in ACTIVE_STATUSES:
                if latest.type == JobType.PROCESS_MEETING:
                    return latest
                raise ConflictError("Another job is active")
            if latest is None or latest.status != JobStatus.FAILED:
                raise ConflictError("There is no failed job for the current draft")
            job = self.queue.enqueue(session, latest.type, meeting_id, revision.id)
            if job.type == JobType.PROCESS_MEETING:
                meeting.status = MeetingStatus.QUEUED
                meeting.error_code = meeting.error_message = None
            return job
