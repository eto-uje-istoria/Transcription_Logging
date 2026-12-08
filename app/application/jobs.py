"""Persist job claims, progress and retries in short, fenced SQLite transactions."""

import logging
import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.exceptions import ConflictError, LeaseLostError, QueueFullError
from app.db.base import utc_now
from app.db.models import (
    IndexMetadata,
    IndexStatus,
    Job,
    JobStatus,
    JobType,
    Meeting,
    MeetingRevision,
    MeetingStatus,
    Stage,
)

ACTIVE_STATUSES = (JobStatus.QUEUED, JobStatus.RUNNING)
logger = logging.getLogger(__name__)


@contextmanager
def writer_transaction(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Reserve SQLite's writer slot before reading state used in a write decision."""
    with factory.begin() as session:
        # A deferred snapshot cannot always be promoted after another writer commits.
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        yield session


class JobQueue:
    """Manage a single active worker lease and idempotent job requests."""

    def __init__(self, factory: sessionmaker[Session], settings: Settings):
        """Bind the persistent queue to the shared SQLite database."""
        self.factory = factory
        self.settings = settings

    def enqueue(
        self,
        session: Session,
        job_type: JobType,
        meeting_id: UUID | None,
        target_revision_id: UUID | None,
        *,
        respect_limit: bool = True,
    ) -> Job:
        """Deduplicate an active request in the caller's writer transaction."""
        key = f"{job_type}:{meeting_id}:{target_revision_id}"
        existing = session.scalar(
            select(Job).where(Job.dedup_key == key, Job.status.in_(ACTIVE_STATUSES))
        )
        if existing:
            return existing
        if (
            respect_limit
            and (
                session.scalar(
                    select(func.count()).select_from(Job).where(Job.status.in_(ACTIVE_STATUSES))
                )
                or 0
            )
            >= self.settings.max_pending_jobs
        ):
            raise QueueFullError("The processing queue is full")
        job = Job(
            meeting_id=meeting_id,
            target_revision_id=target_revision_id,
            type=job_type,
            max_attempts=self.settings.job_max_attempts,
            dedup_key=key,
        )
        session.add(job)
        session.flush()
        return job

    def claim(self, now: datetime | None = None) -> Job | None:
        """Recover exhausted leases and claim the earliest eligible job atomically."""
        now = now or utc_now()
        with writer_transaction(self.factory) as session:
            if (
                session.scalar(
                    select(Job.id)
                    .where(
                        Job.status == JobStatus.RUNNING,
                        Job.leased_until > now,
                    )
                    .limit(1)
                )
                is not None
            ):
                return None

            expired = (Job.status == JobStatus.RUNNING) & (Job.leased_until <= now)
            for exhausted in session.scalars(
                select(Job).where(expired, Job.attempts >= Job.max_attempts)
            ):
                self._mark_failure(
                    session, exhausted, now, "lease_expired", "Worker lease expired", retry_at=None
                )

            eligible = or_(expired, (Job.status == JobStatus.QUEUED) & (Job.available_at <= now))
            first = (
                select(Job.id)
                .where(eligible, Job.attempts < Job.max_attempts)
                .order_by(Job.available_at, Job.created_at, Job.id)
                .limit(1)
                .scalar_subquery()
            )
            job = session.scalars(
                update(Job)
                .where(Job.id == first, eligible)
                .values(
                    status=JobStatus.RUNNING,
                    leased_until=now + self._lease_duration,
                    heartbeat_at=now,
                    started_at=now,
                    lease_token=uuid4(),
                    attempts=Job.attempts + 1,
                    progress=None,
                    stage=None,
                    finished_at=None,
                )
                .returning(Job)
            ).first()
            if job is not None and job.type == JobType.PROCESS_MEETING:
                try:
                    meeting = self._target_meeting(session, job)
                except ConflictError:
                    self._mark_failure(
                        session,
                        job,
                        now,
                        "stale_revision",
                        "The target revision is no longer active",
                        retry_at=None,
                    )
                    return None
                meeting.status = MeetingStatus.PROCESSING
                meeting.stage = None
                meeting.error_code = meeting.error_message = None
            return job

    def heartbeat(self, claim: Job) -> bool:
        """Extend an unexpired lease; return false when another execution owns it."""
        now = utc_now()
        with self.factory.begin() as session:
            renewed = session.scalar(
                update(Job)
                .where(*self._fence(claim, now))
                .values(
                    heartbeat_at=now,
                    leased_until=now + self._lease_duration,
                )
                .returning(Job.id)
            )
            return renewed is not None

    def progress(
        self, claim: Job, stage: Stage, progress: dict[str, int | str] | None = None
    ) -> None:
        """Persist a progress milestone only for the current unexpired execution."""
        with writer_transaction(self.factory) as session:
            job = self._leased_job(session, claim, utc_now())
            job.stage = stage
            job.progress = progress
            if job.type == JobType.PROCESS_MEETING:
                self._target_meeting(session, job).stage = stage
        logger.info(
            "Job stage",
            extra={
                "job_id": str(claim.id),
                "meeting_id": str(claim.meeting_id),
                "stage": stage.value,
                "attempt": claim.attempts,
                "count": progress.get("completed") if progress else None,
            },
        )

    def finish(self, claim: Job, apply_result: Callable[[Session, Job], None]) -> None:
        """Commit a fenced application result together with successful job status."""
        with writer_transaction(self.factory) as session:
            now = utc_now()
            job = self._leased_job(session, claim, now)
            apply_result(session, job)
            job.status = JobStatus.SUCCEEDED
            job.finished_at = now
            job.leased_until = None
            job.lease_token = None
            job.last_error = None

    def checkpoint(self, claim: Job, commit_file: Callable[[], object]) -> None:
        """Commit a small atomic filesystem change only under the current lease."""
        with writer_transaction(self.factory) as session:
            self._leased_job(session, claim, utc_now())
            commit_file()

    def owned_transaction(self, claim: Job, change: Callable[[Session], None]) -> None:
        """Apply an intermediate database change under the current fenced lease."""
        with writer_transaction(self.factory) as session:
            self._leased_job(session, claim, utc_now())
            change(session)

    def fail(
        self,
        claim: Job,
        code: str,
        message: str,
        *,
        retryable: bool,
        retry_after: float = 0,
    ) -> None:
        """Record a safe failure or release the job after a bounded retry delay."""
        with writer_transaction(self.factory) as session:
            now = utc_now()
            job = self._leased_job(session, claim, now)
            delay = min(600, max(retry_after, 2**job.attempts + random.random()))
            retry_at = (
                now + timedelta(seconds=delay)
                if retryable and job.attempts < job.max_attempts
                else None
            )
            self._mark_failure(session, job, now, code, message, retry_at=retry_at)

    def _mark_failure(
        self,
        session: Session,
        job: Job,
        now: datetime,
        code: str,
        message: str,
        *,
        retry_at: datetime | None,
    ) -> None:
        job.status = JobStatus.QUEUED if retry_at else JobStatus.FAILED
        job.finished_at = None if retry_at else now
        job.available_at = retry_at or job.available_at
        job.lease_token = None
        job.leased_until = None
        job.last_error = message
        if retry_at is None and job.type == JobType.REBUILD_INDEX:
            metadata = session.get(IndexMetadata, self.settings.qdrant_collection)
            if metadata is not None:
                metadata.rebuild_status = IndexStatus.FAILED
        if retry_at is None and job.type == JobType.REINDEX_MEETING and job.target_revision_id:
            revision = session.get(MeetingRevision, job.target_revision_id)
            if revision is not None and revision.index_status != IndexStatus.READY:
                revision.index_status = IndexStatus.FAILED
        if job.type == JobType.PROCESS_MEETING and job.meeting_id:
            meeting = session.get(Meeting, job.meeting_id)
            if meeting is not None and meeting.draft_revision_id == job.target_revision_id:
                meeting.status = MeetingStatus.QUEUED if retry_at else MeetingStatus.FAILED
                meeting.error_code = code
                meeting.error_message = message

    def _leased_job(self, session: Session, claim: Job, now: datetime) -> Job:
        job = session.scalar(select(Job).where(*self._fence(claim, now)))
        if job is None:
            raise LeaseLostError("Worker no longer owns this execution")
        return job

    @staticmethod
    def _fence(claim: Job, now: datetime) -> tuple:
        return (
            Job.id == claim.id,
            Job.status == JobStatus.RUNNING,
            Job.lease_token == claim.lease_token,
            Job.leased_until > now,
        )

    @staticmethod
    def _target_meeting(session: Session, job: Job) -> Meeting:
        meeting = session.get(Meeting, job.meeting_id) if job.meeting_id is not None else None
        if (
            meeting is None
            or meeting.deleted_at
            or meeting.draft_revision_id != job.target_revision_id
        ):
            raise ConflictError("The target revision is no longer active")
        return meeting

    @property
    def _lease_duration(self) -> timedelta:
        return timedelta(seconds=self.settings.worker_lease_seconds)
