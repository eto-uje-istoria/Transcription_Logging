"""Resolve participant names from verified evidence across the whole transcript."""

import re
from collections import defaultdict
from collections.abc import Sequence
from uuid import UUID

from pydantic import Field, ValidationError

from app.core.config import PROJECT_ROOT, Settings
from app.core.text import normalize_for_search
from app.domain.documents import (
    Confidence,
    DocumentModel,
    NonBlank,
    Participant,
    SpeakerEvidence,
    Turn,
)
from app.llm.client import InvalidModelOutput, PolzaLLM
from app.llm.context import transcript_blocks
from app.llm.prompts import XmlPromptTemplate

_SELF_INTRO = re.compile(r"(?i)\b(меня зовут|мо[её] имя|my name is|i am|i['’]m|я\s*[-—–])")
_INTRODUCED = re.compile(r"(?i)\b(это|представляю|познакомьтесь|this is|please meet)\s+")


class Candidate(DocumentModel):
    """Untrusted model suggestion for one labeled speaker."""

    speaker_id: NonBlank
    name: NonBlank = Field(max_length=180)
    confidence: Confidence
    evidence: list[SpeakerEvidence] = Field(min_length=1, max_length=12)


class CandidateResponse(DocumentModel):
    """Provider result for one bounded transcript context block."""

    candidates: list[Candidate] = Field(max_length=100)


class SpeakerNameResolver:
    """Accept an unambiguous supported name while preserving manual identities."""

    def __init__(self, settings: Settings, llm: PolzaLLM):
        """Bind the LLM and reusable XML prompt."""
        self.budget = settings.llm_context_chars
        self.llm = llm
        self.prompt = XmlPromptTemplate(PROJECT_ROOT / "app" / "prompts" / "speaker_resolution.xml")

    def resolve(self, turns: list[Turn], participants: Sequence[Participant]) -> list[Participant]:
        """Validate quotes and speaker attribution before accepting candidate names."""
        by_id = {turn.id: (index, turn) for index, turn in enumerate(turns)}
        speakers = {person.speaker_id for person in participants if person.source != "manual"}
        candidates: dict[str, dict[str, list[Candidate]]] = defaultdict(lambda: defaultdict(list))
        for context in transcript_blocks(turns, self.budget):
            try:
                response = CandidateResponse.model_validate(
                    self.llm.json_call(
                        self.prompt.section("system"),
                        self.prompt.render("candidates", transcript=context),
                    )
                )
            except ValidationError as exc:
                raise InvalidModelOutput("Invalid speaker resolution response") from exc
            for candidate in response.candidates:
                if candidate.speaker_id in speakers and self._supported(candidate, by_id):
                    candidates[candidate.speaker_id][normalize_for_search(candidate.name)].append(
                        candidate
                    )

        result = []
        for person in participants:
            if person.source == "manual":
                result.append(person)
                continue
            names = candidates.get(person.speaker_id, {})
            if len(names) != 1:
                result.append(Participant(speaker_id=person.speaker_id))
                continue
            matching = next(iter(names.values()))
            preferred = max(
                matching, key=lambda item: (item.confidence == "high", len(item.evidence))
            )
            evidence = {
                (item.turn_id, item.quote, item.type): item
                for candidate in matching
                for item in candidate.evidence
            }
            result.append(
                Participant(
                    speaker_id=person.speaker_id,
                    name=preferred.name,
                    source="llm",
                    confidence=preferred.confidence,
                    evidence=sorted(
                        evidence.values(), key=lambda item: (item.timestamp, str(item.turn_id))
                    )[:12],
                )
            )
        return result

    @staticmethod
    def _supported(candidate: Candidate, by_id: dict[UUID, tuple[int, Turn]]) -> bool:
        if candidate.confidence not in {"high", "medium"}:
            return False
        name = re.compile(r"(?<!\w)" + re.escape(candidate.name) + r"(?!\w)", re.IGNORECASE)
        direct = re.compile(r"(?i)^\s*" + re.escape(candidate.name) + r"\s*[,!?:]")
        quotes = []
        for evidence in candidate.evidence:
            if evidence.turn_id not in by_id:
                return False
            index, turn = by_id[evidence.turn_id]
            if evidence.quote not in turn.text or abs(evidence.timestamp - turn.start) > 0.1:
                return False
            quotes.append((index, turn, evidence))

        own = [
            (index, evidence)
            for index, turn, evidence in quotes
            if turn.speaker_id == candidate.speaker_id
        ]
        for _, evidence in own:
            if (
                evidence.type == "self_intro"
                and _SELF_INTRO.search(evidence.quote)
                and name.search(evidence.quote)
            ):
                return True

        for index, turn, evidence in quotes:
            if turn.speaker_id == candidate.speaker_id or not name.search(evidence.quote):
                continue
            introduced = _INTRODUCED.search(evidence.quote)
            valid_address = (
                evidence.type == "introduced"
                and introduced is not None
                and name.match(evidence.quote, introduced.end()) is not None
            ) or (
                evidence.type == "address_and_reply" and direct.search(evidence.quote) is not None
            )
            if valid_address and any(
                0 < own_index - index <= 3
                and answer.type == evidence.type
                and by_id[answer.turn_id][1].start - turn.end <= 20
                for own_index, answer in own
            ):
                return True
        context = [(turn, evidence) for _, turn, evidence in quotes if evidence.type == "context"]
        return (
            candidate.confidence == "high"
            and len({turn.id for turn, _ in context}) >= 3
            and any(turn.speaker_id == candidate.speaker_id for turn, _ in context)
            and len(
                {
                    turn.speaker_id
                    for turn, evidence in context
                    if turn.speaker_id != candidate.speaker_id and direct.search(evidence.quote)
                }
            )
            >= 2
        )


def participant_tags(participants: Sequence[Participant]) -> list[str]:
    """Deduplicate display names by normalized spelling and exclude unknown labels."""
    names: dict[str, str] = {}
    for participant in participants:
        if participant.name and participant.source in {"llm", "manual"}:
            key = normalize_for_search(participant.name)
            if not re.fullmatch(r"speaker[_ -]?\d+", key):
                names.setdefault(key, participant.name)
    return list(names.values())
