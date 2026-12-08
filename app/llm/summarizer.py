"""Build a typed protocol through bounded map/reduce and validate source mentions."""

from pathlib import Path
from typing import TypeVar
from uuid import UUID, uuid5

from pydantic import Field

from app.core.config import PROJECT_ROOT, Settings
from app.core.text import normalize_for_search
from app.domain.documents import (
    ActionItem,
    DocumentModel,
    NonBlank,
    PreviousMeetingMention,
    SummaryContent,
    Turn,
)
from app.llm.client import InvalidModelOutput, PolzaLLM, validated_json
from app.llm.context import transcript_blocks
from app.llm.prompts import XmlPromptTemplate

T = TypeVar("T", bound=DocumentModel)


class MentionCandidate(DocumentModel):
    """Untrusted mention and its proposed verbatim source anchor."""

    source_turn_id: UUID
    mention: NonBlank = Field(max_length=1000)
    semantic_hint: NonBlank = Field(max_length=1000)


class MentionsResult(DocumentModel):
    """Provider result for mention extraction."""

    references_to_previous_meetings: list[MentionCandidate] = Field(max_length=100)


class PartialSummary(MentionsResult):
    """Structured extracted facts for one block or intermediate synthesis."""

    goals: list[NonBlank]
    key_points: list[NonBlank]
    decisions: list[NonBlank]
    action_items: list[ActionItem]
    risks: list[NonBlank]
    open_questions: list[NonBlank]


class GeneratedSummary(SummaryContent):
    """The model's final protocol, with its suggested title kept separate."""

    references_to_previous_meetings: list[MentionCandidate] = Field(
        default_factory=list, max_length=100
    )


class MeetingSummarizer:
    """Analyze the complete transcript and keep verified mentions across synthesis."""

    def __init__(self, settings: Settings, llm: PolzaLLM, prompt_path: Path | None = None):
        """Bind context budget, provider adapter, and XML template."""
        self.budget = settings.llm_context_chars
        self.llm = llm
        self.prompt = XmlPromptTemplate(
            prompt_path or PROJECT_ROOT / "app" / "prompts" / "meeting_summary.xml"
        )

    def summarize(
        self,
        meeting_id: UUID,
        turns: list[Turn],
    ) -> tuple[SummaryContent, list[PreviousMeetingMention]]:
        """Map chronological blocks and reduce to a stable, strictly typed Summary."""
        blocks = transcript_blocks(turns, self.budget)
        partials = []
        mentions = []
        for index, block in enumerate(blocks, 1):
            output = self._call(
                PartialSummary,
                self.prompt.render(
                    "block_analysis",
                    block_index=index,
                    total_blocks=len(blocks),
                    transcript=block,
                ),
            )
            mentions.extend(output.references_to_previous_meetings)
            partials.append(output.model_dump_json(exclude={"references_to_previous_meetings"}))
        generated = self._reduce(partials)
        content = SummaryContent.model_validate(
            generated.model_dump(exclude={"references_to_previous_meetings"})
        )
        return content, self._validate_mentions(meeting_id, turns, mentions)

    def extract_mentions(self, meeting_id: UUID, turns: list[Turn]) -> list[PreviousMeetingMention]:
        """Re-extract source anchors without regenerating the editable Summary."""
        mentions = []
        for block in transcript_blocks(turns, self.budget):
            response = self._call(MentionsResult, self.prompt.render("mentions", transcript=block))
            mentions.extend(response.references_to_previous_meetings)
        return self._validate_mentions(meeting_id, turns, mentions)

    def _reduce(self, items: list[str]) -> GeneratedSummary:
        # A group can contain just one large extraction. Ask the reducer to compact it
        # before packing again, and require progress to bound repeated provider calls.
        for _ in range(6):
            current_size = len(",".join(items)) + 2
            if current_size <= self.budget:
                break
            groups: list[list[str]] = [[]]
            size = 2
            for item in items:
                if len(item) + 2 > self.budget:
                    raise InvalidModelOutput("Partial summary exceeds the synthesis context budget")
                needed = len(item) + (1 if groups[-1] else 0)
                if size + needed > self.budget:
                    groups.append([])
                    size = 2
                    needed = len(item)
                groups[-1].append(item)
                size += needed
            items = [
                self._call(
                    PartialSummary,
                    self.prompt.render(
                        "reduce",
                        partials_json="[" + ",".join(group) + "]",
                    ),
                ).model_dump_json(exclude={"references_to_previous_meetings"})
                for group in groups
            ]
            if len(",".join(items)) + 2 >= current_size:
                raise InvalidModelOutput("Summary reduction did not shrink the synthesis input")
        serialized = "[" + ",".join(items) + "]"
        if len(serialized) > self.budget:
            raise InvalidModelOutput("Partial summaries exceed the bounded synthesis depth")
        return self._call(
            GeneratedSummary,
            self.prompt.render("synthesis", partials_json=serialized),
        )

    def _call(self, model: type[T], prompt: str) -> T:
        return validated_json(
            self.llm,
            model,
            self.prompt.section("system"),
            prompt,
            error="Polza protocol output does not match the required schema",
        )

    @staticmethod
    def _validate_mentions(
        meeting_id: UUID,
        turns: list[Turn],
        candidates: list[MentionCandidate],
    ) -> list[PreviousMeetingMention]:
        by_id = {turn.id: turn for turn in turns}
        result: dict[UUID, PreviousMeetingMention] = {}
        for candidate in candidates:
            turn = by_id.get(candidate.source_turn_id)
            if turn is None or candidate.mention not in turn.text:
                continue
            normalized = normalize_for_search(candidate.mention)
            identifier = uuid5(meeting_id, f"mention:{turn.id}:{normalized}")
            result.setdefault(
                identifier,
                PreviousMeetingMention(
                    mention_id=identifier,
                    source_turn_id=turn.id,
                    source_timestamp=turn.start,
                    mention=candidate.mention,
                    semantic_hint=candidate.semantic_hint,
                ),
            )
        return sorted(
            result.values(), key=lambda item: (item.source_timestamp, str(item.mention_id))
        )
