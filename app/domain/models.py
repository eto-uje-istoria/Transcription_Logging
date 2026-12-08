"""Intermediate audio, diarization and transcription records used by ML adapters."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass
class AudioArtifacts:
    """Canonical and enhanced WAV paths with a common duration and sample rate."""

    canonical_path: Path
    enhanced_path: Path
    duration: float
    sample_rate: int


@dataclass
class AudioChunk:
    """A temporary WAV with its start and end on the full recording timeline."""

    index: int
    path: Path
    start: float
    end: float

    @property
    def duration(self) -> float:
        """Return the chunk duration in seconds."""
        return self.end - self.start


@dataclass
class SpeakerSegment:
    """A speaker interval on the canonical recording timeline in seconds."""

    speaker: str
    start: float
    end: float


@dataclass
class OverlapRegion:
    """Groups speakers active during a shared interval."""

    start: float
    end: float
    speakers: list[str]


@dataclass
class STTUnit:
    """A word or fallback segment from one audio chunk, with global offsets."""

    text: str
    start: float
    end: float
    chunk_index: int


@dataclass
class AlignedSegment:
    """Consecutive STT units assigned to one speaker."""

    speaker: str
    start: float
    end: float
    text: str
    overlap: bool = False


@dataclass
class DiarizationResult:
    """Regular and exclusive Pyannote timelines and derived speaker overlaps."""

    exclusive_segments: list[SpeakerSegment]
    regular_segments: list[SpeakerSegment]
    overlaps: list[OverlapRegion]


@dataclass
class TranscriptionResult:
    """Ordered STT units and their overall timestamp granularity."""

    units: list[STTUnit]
    timestamp_level: Literal["word", "segment", "mixed"]
