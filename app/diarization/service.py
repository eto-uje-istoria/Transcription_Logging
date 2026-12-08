"""CPU Pyannote adapter preserving regular and exclusive diarization timelines."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from threading import Lock
from typing import Any

import soundfile as sf
import torch
from pyannote.audio import Pipeline

from app.core.config import Settings
from app.core.exceptions import DiarizationError
from app.domain.models import DiarizationResult, OverlapRegion, SpeakerSegment


class PyannoteDiarizationService:
    """Lazily loads Community-1 once and serializes access to the shared model."""

    def __init__(self, settings: Settings):
        """Defer loading one gated Community-1 model until the worker uses it."""
        self.settings = settings
        self._pipeline: Pipeline | None = None
        self._model_lock = Lock()

    def run(self, audio_path: Path, num_speakers: int | None) -> DiarizationResult:
        """Diarize the full canonical timeline and preserve simultaneous speech."""
        try:
            with self._model_lock:
                pipeline = self._get_pipeline()
                waveform, sample_rate = self._load_audio(audio_path)
                device = torch.device(self.settings.diarization_device)
                waveform = waveform.to(device)

                kwargs: dict[str, Any] = {}
                if num_speakers is not None:
                    kwargs["num_speakers"] = num_speakers

                output: Any = pipeline(
                    {"waveform": waveform, "sample_rate": sample_rate},
                    **kwargs,
                )
        except Exception as exc:
            raise DiarizationError("Pyannote diarization failed") from exc

        exclusive = self._annotation_to_segments(output.exclusive_speaker_diarization)
        regular = self._annotation_to_segments(output.speaker_diarization)
        overlaps = self._detect_overlaps(regular)
        return DiarizationResult(exclusive, regular, overlaps)

    def prefetch(self) -> None:
        """Load the one processor model and warm the Hugging Face disk cache."""
        with self._model_lock:
            self._get_pipeline()

    def _get_pipeline(self) -> Pipeline:
        if self._pipeline is None:
            token = self.settings.hf_token.get_secret_value().strip()
            if not token:
                raise DiarizationError("HF_TOKEN is required for pyannote Community-1")
            pipeline = Pipeline.from_pretrained(
                self.settings.diarization_model,
                token=token,
            )
            if pipeline is None:
                raise DiarizationError(
                    "Community-1 is unavailable for the configured Hugging Face credentials"
                )
            pipeline.to(torch.device(self.settings.diarization_device))
            self._pipeline = pipeline
        return self._pipeline

    @staticmethod
    def _load_audio(audio_path: Path) -> tuple[torch.Tensor, int]:
        audio, sample_rate = sf.read(
            audio_path,
            dtype="float32",
            always_2d=True,
        )
        return torch.from_numpy(audio.T).contiguous(), sample_rate

    @staticmethod
    def _annotation_to_segments(annotation: Any) -> list[SpeakerSegment]:
        segments: list[SpeakerSegment] = []
        for turn, _, speaker in annotation.itertracks(yield_label=True):
            segments.append(
                SpeakerSegment(
                    speaker=str(speaker),
                    start=float(turn.start),
                    end=float(turn.end),
                )
            )
        segments.sort(key=lambda item: (item.start, item.end, item.speaker))
        return segments

    @staticmethod
    def _detect_overlaps(segments: list[SpeakerSegment]) -> list[OverlapRegion]:
        events: dict[float, list[tuple[int, str]]] = {}
        for segment in segments:
            events.setdefault(segment.start, []).append((+1, segment.speaker))
            events.setdefault(segment.end, []).append((-1, segment.speaker))

        active: Counter[str] = Counter()
        overlaps: list[OverlapRegion] = []
        previous_time: float | None = None

        for current_time in sorted(events):
            active_speakers = sorted(s for s, count in active.items() if count > 0)
            if (
                previous_time is not None
                and current_time > previous_time
                and len(active_speakers) >= 2
            ):
                overlaps.append(
                    OverlapRegion(
                        start=previous_time,
                        end=current_time,
                        speakers=active_speakers,
                    )
                )

            # End events first at identical timestamps to avoid artificial overlap.
            for delta, speaker in sorted(events[current_time], key=lambda item: item[0]):
                active[speaker] += delta
                if active[speaker] <= 0:
                    del active[speaker]
            previous_time = current_time

        merged: list[OverlapRegion] = []
        for region in overlaps:
            if (
                merged
                and merged[-1].speakers == region.speakers
                and abs(merged[-1].end - region.start) < 1e-6
            ):
                merged[-1].end = region.end
            else:
                merged.append(region)
        return merged
