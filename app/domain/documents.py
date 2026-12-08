"""Canonical meeting content shared by the worker, API and export renderers."""

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Timestamp = Annotated[
    float, Field(ge=0, allow_inf_nan=False, description="Seconds from recording start")
]
EvidenceType = Literal["self_intro", "introduced", "address_and_reply", "context"]
Confidence = Literal["high", "medium", "low", "unknown"]


class DocumentModel(BaseModel):
    """Disallow undeclared fields in canonical and provider-derived documents."""

    model_config = ConfigDict(extra="forbid")


class SpeakerEvidence(DocumentModel):
    """A verbatim quote associated with a source turn."""

    turn_id: UUID
    timestamp: Timestamp
    quote: NonBlank
    type: EvidenceType


class Participant(DocumentModel):
    """One diarization label and the current supported or manual name."""

    speaker_id: NonBlank
    name: NonBlank | None = None
    source: Literal["unknown", "llm", "manual"] = "unknown"
    confidence: Confidence = "unknown"
    evidence: list[SpeakerEvidence] = Field(default_factory=list)


class Turn(DocumentModel):
    """A stable timestamped transcript turn on the meeting timeline."""

    id: UUID
    speaker_id: NonBlank
    speaker_name: NonBlank | None = None
    start: Timestamp
    end: Timestamp
    text: NonBlank
    overlap: bool = False

    @model_validator(mode="after")
    def validate_order(self) -> "Turn":
        """Reject reversed timestamps."""
        if self.end < self.start:
            raise ValueError("turn end precedes its start")
        return self


class Overlap(DocumentModel):
    """An interval with more than one diarized speaker."""

    start: Timestamp
    end: Timestamp
    speakers: list[str]


class DiarizationInterval(DocumentModel):
    """A speaker interval on the regular or exclusive audio timeline."""

    speaker_id: NonBlank
    start: Timestamp
    end: Timestamp


class TranscriptContent(DocumentModel):
    """Replayable checkpoint containing the parts unaffected by summary failure."""

    duration_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    language: str | None = None
    timestamp_level: Literal["word", "segment", "mixed"]
    participants: list[Participant]
    turns: list[Turn] = Field(min_length=1)
    overlaps: list[Overlap] = Field(default_factory=list)
    diarization_regular: list[DiarizationInterval] = Field(default_factory=list)
    diarization_exclusive: list[DiarizationInterval] = Field(default_factory=list)


class ActionItem(DocumentModel):
    """A stated task with nullable owner and deadline."""

    task: NonBlank
    owner: NonBlank | None = None
    deadline: NonBlank | None = None
    evidence_time: str | None = None


class PreviousMeetingMention(DocumentModel):
    """An exact quote with a verified source anchor."""

    mention_id: UUID
    source_turn_id: UUID
    source_timestamp: Timestamp
    mention: NonBlank
    semantic_hint: NonBlank


class SummaryContent(DocumentModel):
    """Structured editable protocol text without meeting metadata."""

    suggested_title: NonBlank | None = None
    short_summary: str
    detailed_summary: str
    goals: list[NonBlank] = Field(default_factory=list)
    key_points: list[NonBlank] = Field(default_factory=list)
    decisions: list[NonBlank] = Field(default_factory=list)
    action_items: list[ActionItem] = Field(default_factory=list)
    risks: list[NonBlank] = Field(default_factory=list)
    open_questions: list[NonBlank] = Field(default_factory=list)


class DocumentMetadata(DocumentModel):
    """Snapshot metadata attached to both document types."""

    schema_version: Literal[1] = 1
    meeting_id: UUID
    revision: int = Field(ge=1)
    title: NonBlank
    recorded_at: date
    updated_at: datetime


class TranscriptDocument(DocumentMetadata, TranscriptContent):
    """Canonical JSON representation of a complete transcript revision."""

    mentions: list[PreviousMeetingMention] = Field(default_factory=list)


class SummaryDocument(DocumentMetadata, SummaryContent):
    """Canonical JSON representation of a structured Summary revision."""

    participants: list[Participant]
    references_to_previous_meetings: list[PreviousMeetingMention] = Field(default_factory=list)


def turn_id(meeting_id: UUID, position: int, speaker: str, start: float, end: float) -> UUID:
    """Create a stable turn ID for identical alignment output across retries."""
    return uuid5(meeting_id, f"turn:{position}:{speaker}:{start:.6f}:{end:.6f}")
