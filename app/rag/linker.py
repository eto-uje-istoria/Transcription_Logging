"""Resolve verified past-meeting mentions to evidence and persist visible links."""

import json
import math
from dataclasses import dataclass
from datetime import date
from uuid import UUID, uuid5

from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.config import PROJECT_ROOT, Settings
from app.db.base import utc_now
from app.db.models import IndexStatus, Meeting, MeetingReference, MeetingRevision
from app.domain.documents import DocumentModel, NonBlank, PreviousMeetingMention, TranscriptDocument
from app.llm.client import PolzaLLM, validated_json
from app.llm.prompts import XmlPromptTemplate
from app.rag.chunking import Chunk, date_key
from app.rag.index import RevisionIndex


class EvidenceCandidate(DocumentModel):
    """A model-proposed exact quote from a known Qdrant result."""

    chunk_id: UUID
    quote: NonBlank


class ValidationResult(DocumentModel):
    """Bounded validation output: an empty list is a valid result."""

    confirmed: list[EvidenceCandidate] = Field(max_length=100)


@dataclass(frozen=True)
class ConfirmedLink:
    """A validated proposal ready for a final SQLite visibility check."""

    mention: PreviousMeetingMention
    chunk: Chunk
    score: float
    quote: str


class ReferenceLinker:
    """Search active published targets and confirm evidence with Polza."""

    def __init__(self, settings: Settings, index: RevisionIndex, llm: PolzaLLM):
        """Bind a verified vector index and the reference validation prompt."""
        self.settings = settings
        self.index = index
        self.llm = llm
        self.prompt = XmlPromptTemplate(
            PROJECT_ROOT / "app" / "prompts" / "reference_validation.xml"
        )

    def resolve(
        self, transcript: TranscriptDocument, mentions: list[PreviousMeetingMention]
    ) -> list[ConfirmedLink]:
        """Return verified suggestions; callers retain the current set if this phase fails."""
        if not mentions:
            return []
        targets = self._eligible(transcript.meeting_id, transcript.recorded_at)
        if not targets:
            return []
        metadata = self.index.metadata()
        if metadata is None or metadata.rebuild_status != IndexStatus.READY:
            return []
        turns = {turn.id: index for index, turn in enumerate(transcript.turns)}
        result = []
        for mention in mentions:
            position = turns.get(mention.source_turn_id)
            if position is None or mention.mention not in transcript.turns[position].text:
                continue
            excerpt = " ".join(
                turn.text[:350] for turn in transcript.turns[max(0, position - 1) : position + 2]
            )
            query_bytes = "\n".join((mention.mention, mention.semantic_hint, excerpt)).encode()
            query = query_bytes[: self.settings.embedding_max_input_tokens].decode(errors="ignore")
            (vector,) = self.index.embedding.encode([query], metadata.dimension)
            candidates = self.index.qdrant.query(
                vector,
                list(targets),
                transcript.meeting_id,
                date_key(transcript.recorded_at),
                min(self.settings.rag_top_k * 3, 100),
                self.settings.rag_score_threshold,
            )
            clean = {}
            anchors = set()
            for chunk, score in candidates:
                anchor = (chunk.revision_id, chunk.source_type, chunk.turn_id or chunk.section_key)
                target = targets.get(chunk.revision_id)
                if (
                    not math.isfinite(score)
                    or score < self.settings.rag_score_threshold
                    or target != (chunk.meeting_id, chunk.recorded_at)
                    or chunk.meeting_id == transcript.meeting_id
                    or chunk.recorded_at >= transcript.recorded_at
                    or anchor in anchors
                ):
                    continue
                clean[chunk.chunk_id] = (chunk, score)
                anchors.add(anchor)
                if len(clean) >= self.settings.rag_top_k:
                    break
            if clean:
                result.extend(self._validate(mention, clean))
        return result

    def replace(
        self,
        session: Session,
        source: MeetingRevision,
        links: list[ConfirmedLink],
    ) -> None:
        """Replace a successful link set after checking active target pointers again."""
        session.execute(
            delete(MeetingReference).where(MeetingReference.source_revision_id == source.id)
        )
        for link in links:
            chunk = link.chunk
            target = session.get(Meeting, chunk.meeting_id)
            revision = session.get(MeetingRevision, chunk.revision_id)
            if (
                target is None
                or target.deleted_at is not None
                or target.published_revision_id != chunk.revision_id
                or revision is None
                or revision.meeting_id != target.id
                or revision.recorded_at >= source.recorded_at
            ):
                continue
            session.add(
                MeetingReference(
                    id=uuid5(source.id, f"{link.mention.mention_id}:{chunk.chunk_id}"),
                    source_meeting_id=source.meeting_id,
                    source_revision_id=source.id,
                    source_turn_id=link.mention.source_turn_id,
                    source_timestamp=link.mention.source_timestamp,
                    mention_id=link.mention.mention_id,
                    mention=link.mention.mention,
                    semantic_hint=link.mention.semantic_hint,
                    target_meeting_id=chunk.meeting_id,
                    target_revision_id=chunk.revision_id,
                    target_chunk_id=chunk.chunk_id,
                    target_source_type=chunk.source_type,
                    evidence_quote=link.quote,
                    target_preview=chunk.model_dump(mode="json"),
                    score=link.score,
                )
            )
        source.references_updated_at = utc_now()

    def _eligible(self, meeting_id: UUID, before: date) -> dict[UUID, tuple[UUID, date]]:
        with self.index.factory() as session:
            rows = session.execute(
                select(MeetingRevision.id, Meeting.id, MeetingRevision.recorded_at)
                .join(
                    Meeting,
                    Meeting.published_revision_id == MeetingRevision.id,
                )
                .where(
                    Meeting.id != meeting_id,
                    Meeting.deleted_at.is_(None),
                    MeetingRevision.recorded_at < before,
                    MeetingRevision.index_status == IndexStatus.READY,
                )
            )
            return {revision: (meeting, day) for revision, meeting, day in rows}

    def _validate(
        self,
        mention: PreviousMeetingMention,
        candidates: dict[UUID, tuple[Chunk, float]],
    ) -> list[ConfirmedLink]:
        user_data = {
            "mention": mention.mention,
            "hint": mention.semantic_hint,
            "fragments": [
                {
                    "chunk_id": str(chunk.chunk_id),
                    "text": chunk.text,
                    "title": chunk.meeting_title,
                    "recorded_at": chunk.recorded_at.isoformat(),
                }
                for chunk, _ in candidates.values()
            ],
        }
        response = validated_json(
            self.llm,
            ValidationResult,
            self.prompt.section("system"),
            self.prompt.render("validate", candidates=json.dumps(user_data, ensure_ascii=False)),
            error="Invalid reference validation response",
        )
        links = {}
        for evidence in response.confirmed:
            candidate = candidates.get(evidence.chunk_id)
            if candidate is not None:
                chunk, score = candidate
                if evidence.quote in chunk.text and len(evidence.quote.split()) >= 2:
                    links[evidence.chunk_id] = ConfirmedLink(mention, chunk, score, evidence.quote)
        return sorted(
            links.values(),
            key=lambda link: (-link.score, str(link.chunk.chunk_id)),
        )[: self.settings.rag_max_references_per_mention]
