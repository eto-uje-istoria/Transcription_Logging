"""Import complete historical pipeline results as unpublished revisions."""

import re
from datetime import date
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from pydantic import BaseModel, Field

from app.application.jobs import JobQueue, writer_transaction
from app.core.exceptions import ConflictError
from app.core.text import normalize_for_search
from app.db.base import utc_now
from app.db.models import JobType, Meeting, MeetingRevision, MeetingStatus
from app.domain.documents import (
    NonBlank,
    Participant,
    PreviousMeetingMention,
    SummaryContent,
    SummaryDocument,
    TranscriptDocument,
    Turn,
    turn_id,
)
from app.output.documents import revision_bytes
from app.storage.files import FileStorage
from app.storage.media import probe_audio


class LegacyTurn(BaseModel):
    """Fields shared by the previous JSON writer and the current transcript."""

    speaker: NonBlank
    start: float
    end: float
    text: NonBlank
    overlap: bool = False


class LegacyArtifacts(BaseModel):
    """Required historical content; incidental diagnostic fields are ignored."""

    segments: list[LegacyTurn] = Field(min_length=1)
    summary: dict[str, object]
    stt: dict[str, object] = Field(default_factory=dict)


def import_legacy(
    source: Path,
    title: str,
    recorded_at: date,
    storage: FileStorage,
    queue: JobQueue,
    *,
    dry_run: bool,
) -> UUID:
    """Validate the old container and draft contents, then optionally persist a new snapshot."""
    title = title.strip()
    if not title or len(title) > 300 or not re.fullmatch(r"[a-f0-9]{32}", source.name):
        raise ValueError("Provide a legacy meeting directory ID and a nonblank meeting title")
    input_dir = source / "input"
    output = source / "output" / "result.json"
    if any(path.is_symlink() for path in (source, input_dir, output.parent, output)):
        raise ValueError("Legacy source may not contain symbolic links")
    files = [path for path in input_dir.iterdir() if path.is_file() and not path.is_symlink()]
    if len(files) != 1:
        raise ValueError("Legacy input must contain exactly one regular audio file")
    old = LegacyArtifacts.model_validate_json(output.read_bytes())
    _, duration = probe_audio(files[0].resolve(), storage.settings)
    meeting_id = UUID(hex=source.name)
    revision_id = uuid4()
    now = utc_now()
    turns = [
        Turn(
            id=turn_id(meeting_id, index, item.speaker, item.start, item.end),
            speaker_id=item.speaker,
            start=item.start,
            end=item.end,
            text=item.text,
            overlap=item.overlap,
        )
        for index, item in enumerate(old.segments)
    ]
    if any(turn.end > duration + 0.25 for turn in turns):
        raise ValueError("Historical transcript timestamps exceed the original audio duration")
    participants = [
        Participant(speaker_id=speaker) for speaker in sorted({turn.speaker_id for turn in turns})
    ]
    fields = {
        key: value for key, value in old.summary.items() if key in SummaryContent.model_fields
    }
    fields["suggested_title"] = old.summary.get("title") or None
    summary_content = SummaryContent.model_validate(fields)
    level = old.stt.get("timestamp_level")
    if level not in ("word", "segment", "mixed"):
        raise ValueError("Historical timestamp granularity is unavailable")
    mentions = _mentions(meeting_id, turns, old.summary.get("references_to_previous_meetings"))
    common = {
        "meeting_id": meeting_id,
        "revision": 1,
        "title": title,
        "recorded_at": recorded_at,
        "updated_at": now,
    }
    transcript = TranscriptDocument(
        **common,
        duration_seconds=duration,
        timestamp_level=level,
        participants=participants,
        turns=turns,
        mentions=mentions,
    )
    summary = SummaryDocument(
        **common,
        **summary_content.model_dump(),
        participants=participants,
        references_to_previous_meetings=mentions,
    )
    if dry_run:
        return meeting_id
    with queue.factory() as session:
        if session.get(Meeting, meeting_id) is not None:
            raise ConflictError("This legacy meeting has already been imported")
    # Each invocation uses the historical UUID for duplicate detection. Existing files are never replaced.
    with files[0].open("rb") as file:
        original = storage.store_audio(meeting_id, file, files[0].name)
    try:
        with storage.stage_revision(
            meeting_id, revision_id, revision_bytes(transcript, summary)
        ) as staging:
            with writer_transaction(queue.factory) as session:
                meeting = Meeting(
                    id=meeting_id,
                    original_filename=original.filename,
                    audio_path=original.relative_path,
                    audio_sha256=original.sha256,
                    duration_seconds=duration,
                    status=MeetingStatus.COMPLETED,
                )
                session.add(meeting)
                session.flush()
                revision = MeetingRevision(
                    id=revision_id,
                    meeting_id=meeting_id,
                    revision=1,
                    title=title,
                    title_normalized=normalize_for_search(title),
                    recorded_at=recorded_at,
                    artifact_path=staging.commit(),
                    transcript_updated_at=now,
                    summary_updated_at=now,
                    participants_json=[person.model_dump(mode="json") for person in participants],
                    mentions_json=[item.model_dump(mode="json") for item in mentions],
                )
                session.add(revision)
                session.flush()
                meeting.draft_revision_id = revision_id
                queue.enqueue(
                    session, JobType.REINDEX_MEETING, meeting_id, revision_id, respect_limit=False
                )
    except Exception:
        storage.remove_meeting(meeting_id)
        raise
    return meeting_id


def _mentions(meeting_id: UUID, turns: list[Turn], raw: object) -> list[PreviousMeetingMention]:
    result: dict[UUID, PreviousMeetingMention] = {}
    if not isinstance(raw, list):
        return []
    for candidate in raw:
        if not isinstance(candidate, dict):
            continue
        quote, hint, at = (candidate.get(key) for key in ("mention", "semantic_hint", "time"))
        if not (
            isinstance(quote, str)
            and quote.strip()
            and isinstance(hint, str)
            and hint.strip()
            and isinstance(at, str)
            and at.strip()
        ):
            continue
        try:
            normalized_time = 0
            for component in at.split(":"):
                normalized_time = normalized_time * 60 + int(component)
        except ValueError:
            continue
        matching = [
            turn for turn in turns if quote in turn.text and abs(normalized_time - turn.start) <= 1
        ]
        if len(matching) == 1:
            turn = matching[0]
            identifier = uuid5(meeting_id, f"mention:{turn.id}:{normalize_for_search(quote)}")
            result[identifier] = PreviousMeetingMention(
                mention_id=identifier,
                source_turn_id=turn.id,
                source_timestamp=turn.start,
                mention=quote,
                semantic_hint=hint,
            )
    return list(result.values())
