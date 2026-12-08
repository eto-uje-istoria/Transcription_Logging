"""Job execution boundary with heartbeat, fencing and recoverable transcript checkpoints."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from threading import Event, Thread
from time import perf_counter
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.application.jobs import JobQueue
from app.application.meetings import require_meeting
from app.application.publication import PublicationService, read_revision
from app.core.exceptions import ConflictError, LeaseLostError, PipelineError, RetryableError
from app.core.text import normalize_for_search
from app.db.base import utc_now
from app.db.models import (
    IndexMetadata,
    IndexStatus,
    Job,
    JobType,
    Meeting,
    MeetingReference,
    MeetingRevision,
    MeetingStatus,
    Stage,
)
from app.domain.documents import (
    PreviousMeetingMention,
    SummaryDocument,
    TranscriptContent,
    TranscriptDocument,
)
from app.llm.speaker_names import participant_tags
from app.output.documents import read_documents, revision_bytes
from app.rag.index import RevisionIndex
from app.rag.linker import ReferenceLinker
from app.storage.files import FileStorage

if TYPE_CHECKING:
    from app.application.pipeline import MeetingTranscriptionPipeline

logger = logging.getLogger(__name__)


class Worker:
    """Claim and execute one heavy job at a time."""

    def __init__(
        self,
        queue: JobQueue,
        storage: FileStorage,
        pipeline: MeetingTranscriptionPipeline,
        index: RevisionIndex | None = None,
        linker: ReferenceLinker | None = None,
    ):
        """Bind the queue, private storage and worker-owned ML pipeline."""
        self.queue = queue
        self.storage = storage
        self.pipeline = pipeline
        self.index = index
        self.linker = linker
        self.publication = PublicationService(storage, queue)
        self.handlers: dict[JobType, Callable[[Job], None]] = {
            JobType.PROCESS_MEETING: self._process,
            JobType.REGENERATE_SUMMARY: self._regenerate,
            JobType.REINDEX_MEETING: self._derive,
            JobType.RELINK_MEETING: self._derive,
            JobType.DELETE_MEETING: self._delete,
            JobType.REBUILD_INDEX: self._rebuild,
        }

    def run(self, stopping: Event) -> None:
        """Poll until shutdown, allowing the running job to finish or be recovered."""
        while not stopping.is_set():
            try:
                worked = self.run_once()
            except OperationalError:
                logger.warning("SQLite temporarily unavailable to the worker")
                worked = False
            if not worked:
                stopping.wait(self.queue.settings.worker_poll_seconds)

    def run_once(self) -> bool:
        """Claim and execute a job, returning false when the queue is idle."""
        job = self.queue.claim()
        if job is None:
            return False
        stopping = Event()
        heartbeat = Thread(
            target=self._heartbeat, args=(job, stopping), daemon=True, name="job-heartbeat"
        )
        heartbeat.start()
        started = perf_counter()
        log_context = {
            "job_id": str(job.id),
            "meeting_id": str(job.meeting_id),
            "attempt": job.attempts,
        }
        try:
            handler = self.handlers.get(job.type)
            if handler is None:
                raise PipelineError("This job type is unavailable")
            handler(job)
            logger.info(
                "Job completed", extra={**log_context, "duration_seconds": perf_counter() - started}
            )
        except LeaseLostError:
            logger.warning("Job lease lost", extra=log_context)
        except RetryableError as exc:
            self._fail(
                job, "provider_unavailable", str(exc), retryable=True, retry_after=exc.retry_after
            )
        except (PipelineError, ConflictError) as exc:
            self._fail(job, type(exc).__name__, str(exc), retryable=False)
        except Exception:
            # Exception messages and locals may contain provider data or transcript text.
            logger.exception("Unexpected job failure", extra=log_context)
            self._fail(job, "processing_failed", "Meeting job failed", retryable=False)
        finally:
            stopping.set()
            heartbeat.join()
        return True

    def _fail(
        self,
        job: Job,
        code: str,
        message: str,
        *,
        retryable: bool,
        retry_after: float = 0,
    ) -> None:
        logger.warning(
            "Job failure",
            extra={
                "job_id": str(job.id),
                "meeting_id": str(job.meeting_id),
                "attempt": job.attempts,
                "error_code": code,
            },
        )
        try:
            self.queue.fail(job, code, message, retryable=retryable, retry_after=retry_after)
        except LeaseLostError:
            logger.warning("Lease expired before failure was saved", extra={"job_id": str(job.id)})

    def _heartbeat(self, job: Job, stopping: Event) -> None:
        while not stopping.wait(self.queue.settings.worker_heartbeat_seconds):
            try:
                if not self.queue.heartbeat(job):
                    return
            except OperationalError:
                logger.warning("Could not renew the worker lease", extra={"job_id": str(job.id)})

    def _process(self, job: Job) -> None:
        if job.meeting_id is None or job.target_revision_id is None or job.lease_token is None:
            raise ConflictError("Process job lacks a meeting, revision or lease")
        meeting_id, revision_id, attempt_id = (
            job.meeting_id,
            job.target_revision_id,
            job.lease_token,
        )
        with self.queue.factory() as session:
            meeting = require_meeting(session, meeting_id)
            revision = session.get(MeetingRevision, revision_id)
            if revision is None or meeting.draft_revision_id != revision_id:
                raise ConflictError("The target revision is no longer active")

        relative = f"meetings/{meeting_id}/revisions/{revision_id}"
        try:
            paths = self.storage.revision_files(meeting_id, revision_id, relative)
        except FileNotFoundError:
            paths = None
        if paths:
            # A crash can happen after rename and before SQLite commits the pointer.
            transcript, summary = read_documents(paths)
            self.queue.progress(job, Stage.FINALIZING)
            self.queue.finish(
                job, lambda session, _: self._complete(session, job, transcript, summary, relative)
            )
            self.storage.remove_work(meeting_id, revision_id)
            return

        try:
            checkpoint = self.storage.transcript_checkpoint(meeting_id, revision_id)
            content = TranscriptContent.model_validate_json(checkpoint.read_bytes())
        except FileNotFoundError:
            checkpoint = self.storage.work_dir(meeting_id, revision_id) / "transcript.json"
            source = self.storage.original(meeting_id, meeting.audio_path)
            work = self.storage.work_dir(meeting_id, attempt_id)
            try:
                content = self.pipeline.transcribe(
                    meeting_id,
                    source,
                    work,
                    denoise=meeting.denoise,
                    language=meeting.language,
                    num_speakers=meeting.num_speakers,
                    report=lambda stage, progress: self.queue.progress(job, stage, progress),
                    stt_cache=checkpoint.parent,
                    checkpoint=lambda path, value: self._checkpoint(job, path, value),
                )
                self._checkpoint(job, checkpoint, content.model_dump_json().encode())
            finally:
                self.storage.remove_work(meeting_id, attempt_id)

        self.queue.progress(job, Stage.SUMMARIZING)
        summary_content, mentions = self.pipeline.summarize(meeting_id, content.turns)
        now = utc_now()
        metadata = {
            "meeting_id": meeting_id,
            "revision": revision.revision,
            "title": revision.title,
            "recorded_at": revision.recorded_at,
            "updated_at": now,
        }
        transcript = TranscriptDocument.model_validate(
            content.model_dump() | metadata | {"mentions": mentions}
        )
        summary = SummaryDocument.model_validate(
            summary_content.model_dump()
            | metadata
            | {
                "participants": content.participants,
                "references_to_previous_meetings": mentions,
            }
        )
        self.queue.progress(job, Stage.WRITING)
        with self.storage.stage_revision(
            meeting_id, revision_id, revision_bytes(transcript, summary)
        ) as staging:
            self.queue.progress(job, Stage.FINALIZING)
            self.queue.finish(
                job,
                lambda session, _: self._complete(
                    session, job, transcript, summary, staging.commit()
                ),
            )
        self.storage.remove_work(meeting_id, revision_id)

    def _checkpoint(self, job: Job, path: Path, value: bytes) -> None:
        with self.storage.staged_bytes(path, value) as pending:
            self.queue.checkpoint(job, lambda: pending.replace(path))

    def _complete(
        self,
        session: Session,
        job: Job,
        transcript: TranscriptDocument,
        summary: SummaryDocument,
        path: str,
    ) -> None:
        if job.meeting_id is None or job.target_revision_id is None:
            raise ConflictError("The target revision is no longer active")
        meeting = require_meeting(session, job.meeting_id)
        revision = session.get(MeetingRevision, job.target_revision_id)
        if revision is None or meeting.draft_revision_id != revision.id:
            raise ConflictError("The target revision is no longer active")
        if any(
            item.meeting_id != meeting.id
            or item.revision != revision.revision
            or item.title != revision.title
            or item.recorded_at != revision.recorded_at
            for item in (transcript, summary)
        ):
            raise ConflictError("Stored artifacts do not belong to the target revision")
        revision.artifact_path = path
        revision.participants_json = [
            person.model_dump(mode="json") for person in transcript.participants
        ]
        revision.mentions_json = [item.model_dump(mode="json") for item in transcript.mentions]
        revision.tags_json = participant_tags(transcript.participants)
        revision.tags_normalized = [normalize_for_search(name) for name in revision.tags_json]
        revision.transcript_updated_at = transcript.updated_at
        revision.summary_updated_at = summary.updated_at
        meeting.duration_seconds = transcript.duration_seconds
        meeting.language = transcript.language
        meeting.stage = Stage.FINALIZING
        meeting.status = MeetingStatus.COMPLETED
        if self.index:
            self.queue.enqueue(
                session, JobType.REINDEX_MEETING, meeting.id, revision.id, respect_limit=False
            )

    def _derive(self, job: Job) -> None:
        linker = self.linker
        if self.index is None or linker is None:
            raise PipelineError("Vector indexing is unavailable")
        with self.queue.factory() as session:
            revision = self._active_revision(session, job)
            if revision is not None:
                previous = session.scalar(
                    select(MeetingRevision.id)
                    .where(
                        MeetingRevision.meeting_id == revision.meeting_id,
                        MeetingRevision.revision < revision.revision,
                        MeetingRevision.index_status == IndexStatus.READY,
                    )
                    .order_by(MeetingRevision.revision.desc())
                    .limit(1)
                )
        if revision is None:
            self.queue.finish(job, lambda *_: None)
            return
        transcript, summary = read_revision(self.storage, revision)
        indexed = job.type == JobType.REINDEX_MEETING or revision.index_status != IndexStatus.READY
        if indexed:
            self.queue.progress(job, Stage.INDEXING)
            self.index.build(revision.id, transcript, summary, reuse_revision_id=previous)
        self.queue.progress(job, Stage.LINKING)
        mentions = (
            self.pipeline.summarizer.extract_mentions(revision.meeting_id, transcript.turns)
            if revision.mentions_dirty
            else [PreviousMeetingMention.model_validate(item) for item in revision.mentions_json]
        )
        links = linker.resolve(transcript, mentions)

        def finish(session: Session, _: Job) -> None:
            current = self._active_revision(session, job)
            if current is None:
                return
            if current.link_generation != revision.link_generation:
                raise RetryableError("Public targets changed during link validation")
            current.mentions_json = [item.model_dump(mode="json") for item in mentions]
            current.mentions_dirty = False
            if indexed:
                current.indexed_at = utc_now()
                current.index_status = IndexStatus.READY
            linker.replace(session, current, links)

        self.queue.finish(job, finish)

    def _regenerate(self, job: Job) -> None:
        with self.queue.factory() as session:
            previous = self._active_revision(session, job)
            if previous is None:
                raise ConflictError("The target revision is no longer active")
        transcript, old_summary = read_revision(self.storage, previous)
        self.queue.progress(job, Stage.SUMMARIZING)
        summary_content, mentions = self.pipeline.summarize(previous.meeting_id, transcript.turns)
        transcript = transcript.model_copy(
            update={"revision": previous.revision + 1, "mentions": mentions}
        )
        summary = old_summary.model_copy(
            update={
                **summary_content.model_dump(),
                "revision": previous.revision + 1,
                "updated_at": utc_now(),
                "references_to_previous_meetings": mentions,
            }
        )
        identifier = uuid4()
        self.queue.progress(job, Stage.WRITING)
        with self.storage.stage_revision(
            previous.meeting_id, identifier, revision_bytes(transcript, summary)
        ) as staging:

            def finish(session: Session, _: Job) -> None:
                self.publication.persist(
                    session,
                    previous,
                    transcript,
                    summary,
                    identifier,
                    staging.commit(),
                    description=previous.description,
                )

            self.queue.finish(job, finish)

    def _delete(self, job: Job) -> None:
        if job.meeting_id is None or self.index is None:
            raise ConflictError("The meeting cleanup request is invalid")
        meeting_id = job.meeting_id
        with self.queue.factory() as session:
            meeting = session.get(Meeting, meeting_id)
            if meeting is None or meeting.deleted_at is None:
                raise ConflictError("Meeting cleanup requires a deletion marker")
        self.index.qdrant.delete("meeting_id", meeting_id)
        try:
            self.storage.remove_meeting(meeting_id)
        except OSError as exc:
            raise RetryableError("Meeting files are temporarily unavailable for cleanup") from exc

        def finish(session: Session, persistent: Job) -> None:
            current = session.get(Meeting, meeting_id)
            if current is not None:
                current.draft_revision_id = None
                persistent.meeting_id = None
                session.flush()
                session.delete(current)

        self.queue.finish(job, finish)

    def _rebuild(self, job: Job) -> None:
        if self.index is None:
            raise PipelineError("Vector indexing is unavailable")
        active = (
            select(MeetingRevision)
            .join(
                Meeting,
                or_(
                    Meeting.published_revision_id == MeetingRevision.id,
                    Meeting.draft_revision_id == MeetingRevision.id,
                ),
            )
            .where(Meeting.deleted_at.is_(None), MeetingRevision.artifact_path.is_not(None))
        )
        self.queue.progress(job, Stage.INDEXING)
        with self.queue.factory() as session:
            revisions = list(session.scalars(active))

        def start(session: Session) -> None:
            session.execute(update(MeetingRevision).values(index_status=IndexStatus.PENDING))
            session.execute(delete(MeetingReference))
            session.execute(
                delete(IndexMetadata).where(
                    IndexMetadata.collection == self.queue.settings.qdrant_collection
                )
            )

        self.queue.owned_transaction(job, start)
        self.index.qdrant.drop_collection()
        for revision in revisions:
            self.queue.progress(job, Stage.INDEXING)
            transcript, summary = read_revision(self.storage, revision)
            self.index.build(revision.id, transcript, summary, rebuilding=True)

        def finish(session: Session, _: Job) -> None:
            metadata = session.get(IndexMetadata, self.queue.settings.qdrant_collection)
            if metadata is not None:
                metadata.rebuild_status = IndexStatus.READY
            indexed = {revision.id for revision in revisions}
            for current in session.scalars(active):
                if current.id in indexed:
                    current.index_status = IndexStatus.READY
                    current.indexed_at = utc_now()
                    self.queue.enqueue(
                        session,
                        JobType.RELINK_MEETING,
                        current.meeting_id,
                        current.id,
                        respect_limit=False,
                    )

        self.queue.finish(job, finish)

    @staticmethod
    def _active_revision(session: Session, job: Job) -> MeetingRevision | None:
        if job.meeting_id is None or job.target_revision_id is None:
            return None
        meeting = session.get(Meeting, job.meeting_id)
        if (
            meeting is None
            or meeting.deleted_at is not None
            or job.target_revision_id
            not in {meeting.draft_revision_id, meeting.published_revision_id}
        ):
            return None
        return session.get(MeetingRevision, job.target_revision_id)
