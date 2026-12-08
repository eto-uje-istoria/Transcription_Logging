"""Assign global STT timestamps to exclusive diarization turns and overlaps."""

from __future__ import annotations

import re

from app.core.config import Settings
from app.core.text import append_token, cleanup_text, overlap_duration
from app.domain.models import AlignedSegment, DiarizationResult, SpeakerSegment, STTUnit


class TranscriptAligner:
    """Group adjacent recognized units while keeping original speaker labels."""

    def __init__(self, settings: Settings):
        """Bind timing thresholds controlling same-speaker gaps and micro-turns."""
        self.settings = settings

    def align(
        self,
        units: list[STTUnit],
        diarization: DiarizationResult,
    ) -> list[AlignedSegment]:
        """Return ordered speaker turns with overlap annotations."""
        if not units:
            raise RuntimeError("STT returned no timestamped units")
        if not diarization.exclusive_segments:
            raise RuntimeError("Diarization returned no exclusive segments")

        aligned: list[AlignedSegment] = []
        for unit in units:
            speaker = self._find_speaker(unit, diarization.exclusive_segments)
            is_overlap = self._is_overlap(unit, diarization)

            if aligned:
                previous = aligned[-1]
                gap = unit.start - previous.end
                if previous.speaker == speaker and gap <= self.settings.max_same_speaker_gap:
                    previous.end = max(previous.end, unit.end)
                    previous.text = append_token(previous.text, unit.text)
                    previous.overlap = previous.overlap or is_overlap
                    continue

            aligned.append(
                AlignedSegment(
                    speaker=speaker,
                    start=unit.start,
                    end=unit.end,
                    text=unit.text,
                    overlap=is_overlap,
                )
            )

        for segment in aligned:
            segment.text = cleanup_text(segment.text)
        return self._repair_micro_turns(aligned)

    @staticmethod
    def _distance_to_segment(timestamp: float, segment: SpeakerSegment) -> float:
        if segment.start <= timestamp <= segment.end:
            return 0.0
        if timestamp < segment.start:
            return segment.start - timestamp
        return timestamp - segment.end

    def _find_speaker(
        self,
        unit: STTUnit,
        segments: list[SpeakerSegment],
    ) -> str:
        best_speaker: str | None = None
        best_overlap = 0.0
        for segment in segments:
            if segment.start > unit.end:
                break
            if segment.end < unit.start:
                continue
            current = overlap_duration(
                unit.start,
                unit.end,
                segment.start,
                segment.end,
            )
            if current > best_overlap:
                best_overlap = current
                best_speaker = segment.speaker

        if best_speaker is not None:
            return best_speaker

        midpoint = (unit.start + unit.end) / 2
        nearest = min(
            segments,
            key=lambda segment: self._distance_to_segment(midpoint, segment),
        )
        return nearest.speaker

    @staticmethod
    def _is_overlap(unit: STTUnit, diarization: DiarizationResult) -> bool:
        midpoint = (unit.start + unit.end) / 2
        for region in diarization.overlaps:
            if region.start > midpoint:
                break
            if region.start <= midpoint <= region.end:
                return True
        return False

    def _repair_micro_turns(
        self,
        segments: list[AlignedSegment],
    ) -> list[AlignedSegment]:
        if len(segments) < 3:
            return segments

        result = segments[:]
        forward_glue = {
            "с",
            "и",
            "но",
            "а",
            "в",
            "на",
            "по",
            "к",
            "из",
            "за",
            "для",
            "что",
            "если",
            "как",
            "то",
        }

        changed = True
        while changed and len(result) >= 3:
            changed = False
            new_result: list[AlignedSegment] = []
            i = 0
            while i < len(result):
                current = result[i]
                duration = current.end - current.start
                token_count = len(current.text.split())

                if (
                    0 < i < len(result) - 1
                    and duration <= self.settings.micro_turn_max_seconds
                    and token_count <= 2
                ):
                    previous = result[i - 1]
                    following = result[i + 1]
                    if previous.speaker == following.speaker:
                        previous.end = max(previous.end, current.end)
                        previous.text = append_token(previous.text, current.text)
                        previous.overlap = previous.overlap or current.overlap
                        changed = True
                        i += 1
                        continue

                    cleaned = re.sub(r"[^\wёЁ-]", "", current.text.lower())
                    if token_count == 1 and cleaned in forward_glue:
                        following.start = min(following.start, current.start)
                        following.text = cleanup_text(append_token(current.text, following.text))
                        following.overlap = following.overlap or current.overlap
                        changed = True
                        i += 1
                        continue

                new_result.append(current)
                i += 1
            result = new_result

        collapsed: list[AlignedSegment] = []
        for segment in result:
            if (
                collapsed
                and collapsed[-1].speaker == segment.speaker
                and segment.start - collapsed[-1].end <= self.settings.max_same_speaker_gap
            ):
                collapsed[-1].end = max(collapsed[-1].end, segment.end)
                collapsed[-1].text = cleanup_text(append_token(collapsed[-1].text, segment.text))
                collapsed[-1].overlap = collapsed[-1].overlap or segment.overlap
            else:
                collapsed.append(segment)
        return collapsed
