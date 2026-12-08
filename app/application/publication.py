"""Use optimistic revisions to keep editable drafts and published snapshots consistent."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid4

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.application.jobs import ACTIVE_STATUSES, JobQueue, writer_transaction
from app.application.meetings import require_meeting
from app.core.exceptions import ConflictError, NotFoundError
from app.core.text import normalize_for_search
from app.db.base import utc_now
from app.db.models import IndexStatus, Job, JobType, Meeting, MeetingReference, MeetingRevision
from app.domain.documents import Participant, SummaryContent, SummaryDocument, TranscriptDocument
from app.llm.speaker_names import participant_tags
from app.output.documents import read_documents, revision_bytes
from app.storage.files import FileStorage


@dataclass(frozen=True)
class MetadataEdit:
    """Optional meeting metadata changes with explicit nullable description."""

    title: str | None = None
    recorded_at: date | None = None
    description: str | None = None
    set_description: bool = False


@dataclass(frozen=True)
class RevisionEdits:
    """Validated editable values for one optimistic mutation."""

    metadata: MetadataEdit | None = None
    texts: dict[UUID, str] | None = None
    names: dict[str, str | None] | None = None
    summary: SummaryContent | None = None


def select_revision(session: Session, meeting: Meeting, *, draft: bool) -> MeetingRevision:
    """Select exactly one active revision, with no draft fallback to public readers."""
    identifier = meeting.draft_revision_id if draft else meeting.published_revision_id
    revision = session.get(MeetingRevision, identifier) if identifier else None
    if revision is None:
        raise NotFoundError("Meeting not found")
    return revision


def draft_at(
    session: Session, meeting_id: UUID, expected: int, *, guard_jobs: bool = True
) -> MeetingRevision:
    """Reject writes against stale state or while another active job owns the draft."""
    meeting = require_meeting(session, meeting_id)
    revision = select_revision(session, meeting, draft=True)
    if revision.revision != expected:
        raise ConflictError("The draft revision changed")
    if (
        guard_jobs
        and session.scalar(
            select(Job.id)
            .where(
                Job.meeting_id == meeting_id,
                Job.status.in_(ACTIVE_STATUSES),
                Job.target_revision_id == revision.id,
                Job.type != JobType.RELINK_MEETING,
            )
            .limit(1)
        )
        is not None
    ):
        raise ConflictError("Another job is active for this draft")
    return revision


def read_revision(
    storage: FileStorage,
    revision: MeetingRevision,
) -> tuple[TranscriptDocument, SummaryDocument]:
    """Read both canonical documents and check their ownership against SQLite."""
    if not revision.artifact_path:
        raise ConflictError("Meeting documents are not ready")
    try:
        transcript, summary = read_documents(
            storage.revision_files(
                revision.meeting_id,
                revision.id,
                revision.artifact_path,
            )
        )
    except (OSError, ValueError) as exc:
        raise ConflictError("Meeting documents are unavailable") from exc
    if any(
        item.meeting_id != revision.meeting_id
        or item.revision != revision.revision
        or item.title != revision.title
        or item.recorded_at != revision.recorded_at
        for item in (transcript, summary)
    ):
        raise ConflictError("Meeting documents do not match the selected revision")
    return transcript, summary


class PublicationService:
    """Stage edit results and switch public readers to one approved snapshot."""

    def __init__(self, storage: FileStorage, queue: JobQueue):
        """Bind the storage and queue shared by the API and worker."""
        self.storage = storage
        self.queue = queue

    def edit(self, meeting_id: UUID, expected: int, changes: RevisionEdits) -> MeetingRevision:
        """Make a new working revision; preserve old public text and manual Summary."""
        with self.queue.factory() as session:
            previous = draft_at(session, meeting_id, expected)
        transcript, summary = read_revision(self.storage, previous)
        metadata = changes.metadata or MetadataEdit()
        texts, names = changes.texts or {}, changes.names or {}
        if not set(texts) <= {turn.id for turn in transcript.turns}:
            raise NotFoundError("One or more transcript turns are unknown")
        if not set(names) <= {person.speaker_id for person in transcript.participants}:
            raise NotFoundError("One or more speaker IDs are unknown")
        now = utc_now()
        common = {
            "revision": expected + 1,
            "title": metadata.title or previous.title,
            "recorded_at": metadata.recorded_at or previous.recorded_at,
        }
        changed_turn_ids = {
            turn.id for turn in transcript.turns if turn.id in texts and texts[turn.id] != turn.text
        }
        participants = []
        for person in transcript.participants:
            if person.speaker_id in names:
                # A manual null explicitly keeps the person unnamed across later reprocessing.
                new_person = Participant(
                    speaker_id=person.speaker_id, name=names[person.speaker_id], source="manual"
                )
            elif any(item.turn_id in changed_turn_ids for item in person.evidence):
                new_person = Participant(speaker_id=person.speaker_id)
            else:
                new_person = person
            participants.append(new_person)
        display_names = {person.speaker_id: person.name for person in participants}
        transcript_changed = bool(changed_turn_ids or participants != transcript.participants)
        metadata_changed = (common["title"], common["recorded_at"]) != (
            previous.title,
            previous.recorded_at,
        )
        summary_changed = changes.summary is not None
        mentions = [
            item for item in transcript.mentions if item.source_turn_id not in changed_turn_ids
        ]
        transcript = transcript.model_copy(
            update={
                **common,
                "participants": participants,
                "mentions": mentions,
                "updated_at": now
                if transcript_changed or metadata_changed
                else transcript.updated_at,
                "turns": [
                    turn.model_copy(
                        update={
                            "text": texts.get(turn.id, turn.text),
                            "speaker_name": display_names.get(turn.speaker_id),
                        }
                    )
                    for turn in transcript.turns
                ],
            }
        )
        summary = summary.model_copy(
            update={
                **(changes.summary.model_dump() if changes.summary else {}),
                **common,
                "participants": participants,
                "references_to_previous_meetings": mentions,
                "updated_at": now if summary_changed or metadata_changed else summary.updated_at,
            }
        )
        with self.storage.stage_revision(
            meeting_id, uuid4(), revision_bytes(transcript, summary)
        ) as staging:
            with writer_transaction(self.queue.factory) as session:
                current = draft_at(session, meeting_id, expected)
                return self.persist(
                    session,
                    current,
                    transcript,
                    summary,
                    UUID(staging.destination.name),
                    staging.commit(),
                    description=metadata.description
                    if metadata.set_description
                    else previous.description,
                    summary_stale=False
                    if summary_changed
                    else previous.summary_stale or transcript_changed,
                    mentions_dirty=previous.mentions_dirty or bool(changed_turn_ids),
                    preserved_mentions=previous.mentions_json if not changed_turn_ids else None,
                )

    def persist(
        self,
        session: Session,
        previous: MeetingRevision,
        transcript: TranscriptDocument,
        summary: SummaryDocument,
        revision_id: UUID,
        artifact_path: str,
        *,
        description: str | None,
        summary_stale: bool = False,
        mentions_dirty: bool = False,
        preserved_mentions: list[dict[str, object]] | None = None,
    ) -> MeetingRevision:
        """Write a staged draft and enqueue derivation inside the caller's fenced transaction."""
        meeting = require_meeting(session, previous.meeting_id)
        if meeting.draft_revision_id != previous.id or transcript.revision != previous.revision + 1:
            raise ConflictError("The draft revision changed")
        tags = participant_tags(transcript.participants)
        revision = MeetingRevision(
            id=revision_id,
            meeting_id=previous.meeting_id,
            revision=transcript.revision,
            title=transcript.title,
            title_normalized=normalize_for_search(transcript.title),
            recorded_at=transcript.recorded_at,
            description=description,
            artifact_path=artifact_path,
            participants_json=[
                person.model_dump(mode="json") for person in transcript.participants
            ],
            tags_json=tags,
            tags_normalized=[normalize_for_search(name) for name in tags],
            mentions_json=(
                preserved_mentions
                if preserved_mentions is not None
                else [item.model_dump(mode="json") for item in transcript.mentions]
            ),
            mentions_dirty=mentions_dirty,
            summary_stale=summary_stale,
            transcript_updated_at=transcript.updated_at,
            summary_updated_at=summary.updated_at,
        )
        session.add(revision)
        session.flush()
        meeting.draft_revision_id = revision.id
        self.queue.enqueue(
            session, JobType.REINDEX_MEETING, meeting.id, revision.id, respect_limit=False
        )
        return revision

    def request_job(
        self, meeting_id: UUID, expected: int, operation: JobType, *, confirm: bool = False
    ) -> Job:
        """Queue a reindex or explicitly confirmed Summary regeneration."""
        with writer_transaction(self.queue.factory) as session:
            revision = draft_at(session, meeting_id, expected)
            if operation == JobType.REGENERATE_SUMMARY and revision.artifact_path and not confirm:
                raise ConflictError("Confirm overwrite of the current Summary")
            if not revision.artifact_path:
                raise ConflictError("Meeting documents are not ready")
            return self.queue.enqueue(session, operation, meeting_id, revision.id)

    def publish(self, meeting_id: UUID, expected: int, *, confirm_stale: bool) -> MeetingRevision:
        """Atomically switch public reads to a fully indexed, coherent revision."""
        with self.queue.factory() as session:
            draft = draft_at(session, meeting_id, expected)
        read_revision(self.storage, draft)
        with writer_transaction(self.queue.factory) as session:
            revision = draft_at(session, meeting_id, expected)
            if revision.index_status != IndexStatus.READY or revision.mentions_dirty:
                raise ConflictError("Wait for the current revision index and references")
            if revision.summary_stale and not confirm_stale:
                raise ConflictError("Refresh the Summary or confirm publication with stale Summary")
            meeting = require_meeting(session, meeting_id)
            if meeting.published_revision_id == revision.id:
                return revision
            former = (
                select_revision(session, meeting, draft=False)
                if meeting.published_revision_id
                else None
            )
            meeting.published_revision_id = revision.id
            meeting.published_at = utc_now()
            self.enqueue_incoming(
                session,
                meeting_id,
                min(revision.recorded_at, former.recorded_at) if former else revision.recorded_at,
            )
            return revision

    def unpublish(self, meeting_id: UUID, expected: int) -> None:
        """Remove the public pointer immediately and queue potentially affected sources."""
        with writer_transaction(self.queue.factory) as session:
            draft_at(session, meeting_id, expected, guard_jobs=False)
            meeting = require_meeting(session, meeting_id)
            if meeting.published_revision_id is None:
                return
            former = select_revision(session, meeting, draft=False)
            meeting.published_revision_id = None
            meeting.published_at = None
            self.enqueue_incoming(session, meeting_id, former.recorded_at)

    def delete(self, meeting_id: UUID, expected: int) -> Job:
        """Tombstone first, remove visible links, and queue idempotent physical cleanup."""
        with writer_transaction(self.queue.factory) as session:
            existing = session.get(Meeting, meeting_id)
            if existing is not None and existing.deleted_at is not None:
                return self.queue.enqueue(
                    session, JobType.DELETE_MEETING, meeting_id, None, respect_limit=False
                )
            draft_at(session, meeting_id, expected)
            if (
                session.scalar(
                    select(Job.id)
                    .where(Job.meeting_id == meeting_id, Job.status.in_(ACTIVE_STATUSES))
                    .limit(1)
                )
                is not None
            ):
                raise ConflictError("Wait for active work before deleting this meeting")
            meeting = require_meeting(session, meeting_id)
            former = (
                select_revision(session, meeting, draft=False)
                if meeting.published_revision_id
                else None
            )
            meeting.deleted_at = utc_now()
            meeting.published_revision_id = None
            meeting.published_at = None
            session.execute(
                delete(MeetingReference).where(
                    or_(
                        MeetingReference.source_meeting_id == meeting_id,
                        MeetingReference.target_meeting_id == meeting_id,
                    )
                )
            )
            if former:
                self.enqueue_incoming(session, meeting_id, former.recorded_at)
            return self.queue.enqueue(
                session, JobType.DELETE_MEETING, meeting_id, None, respect_limit=False
            )

    def enqueue_incoming(self, session: Session, target_meeting_id: UUID, after: date) -> None:
        """Coalesce relinks for later draft and public sources with saved mentions."""
        candidates = session.scalars(
            select(MeetingRevision)
            .join(
                Meeting,
                or_(
                    Meeting.draft_revision_id == MeetingRevision.id,
                    Meeting.published_revision_id == MeetingRevision.id,
                ),
            )
            .where(
                Meeting.id != target_meeting_id,
                Meeting.deleted_at.is_(None),
                MeetingRevision.recorded_at > after,
                MeetingRevision.artifact_path.is_not(None),
                MeetingRevision.mentions_json != [],
            )
            .execution_options(yield_per=100)
        )
        for revision in candidates:
            revision.link_generation += 1
            self.queue.enqueue(
                session,
                JobType.RELINK_MEETING,
                revision.meeting_id,
                revision.id,
                respect_limit=False,
            )
