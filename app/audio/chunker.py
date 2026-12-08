"""Select quiet cut points while preserving sample-exact audio coverage."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import soundfile as sf

from app.core.config import Settings
from app.domain.models import AudioChunk


class AudioChunker:
    """Silence-aware chunks that always stay below the 3-minute STT API limit."""

    def __init__(self, settings: Settings):
        """Bind chunk duration, boundary search and energy frame limits."""
        self.settings = settings

    def create_chunks(self, audio_path: Path, work_dir: Path) -> list[AudioChunk]:
        """Write contiguous PCM WAV chunks with original timeline offsets."""
        audio, sample_rate = sf.read(audio_path, dtype="float32", always_2d=False)
        if audio.ndim > 1:
            audio = audio.mean(axis=1)

        total_samples = len(audio)
        max_samples = int(self.settings.stt_chunk_seconds * sample_rate)
        search_samples = int(self.settings.chunk_boundary_search_seconds * sample_rate)
        frame_samples = max(
            1,
            int(self.settings.chunk_energy_frame_seconds * sample_rate),
        )

        chunks_dir = work_dir / "chunks"
        chunks_dir.mkdir(parents=True, exist_ok=True)

        chunks: list[AudioChunk] = []
        start = 0
        index = 0

        while start < total_samples:
            hard_end = min(start + max_samples, total_samples)
            if hard_end < total_samples:
                boundary = self._find_quiet_boundary(
                    audio,
                    start,
                    hard_end,
                    search_samples,
                    frame_samples,
                )
            else:
                boundary = hard_end

            min_progress = min(max_samples, int(30 * sample_rate))
            # A quiet frame too close to the previous cut can create many tiny chunks.
            if boundary <= start + min_progress // 2:
                boundary = hard_end

            chunk_audio = audio[start:boundary]
            chunk_path = chunks_dir / f"chunk_{index:04d}.wav"
            sf.write(chunk_path, chunk_audio, sample_rate, subtype="PCM_16")

            chunk = AudioChunk(
                index=index,
                path=chunk_path,
                start=start / sample_rate,
                end=boundary / sample_rate,
            )
            if chunk.duration >= 180.0:
                raise RuntimeError(
                    f"Internal error: chunk {index} is {chunk.duration:.2f}s; must be <180s"
                )

            chunks.append(chunk)
            start = boundary
            index += 1

        if not chunks:
            raise RuntimeError("Audio chunking produced no chunks")
        return chunks

    @staticmethod
    def _find_quiet_boundary(
        audio: np.ndarray,
        start: int,
        hard_end: int,
        search_samples: int,
        frame_samples: int,
    ) -> int:
        search_start = max(start, hard_end - search_samples)
        region = audio[search_start:hard_end]
        if len(region) <= frame_samples:
            return hard_end

        best_rms = math.inf
        best_boundary = hard_end
        for offset in range(0, len(region) - frame_samples + 1, frame_samples):
            frame = region[offset : offset + frame_samples]
            rms = float(np.sqrt(np.mean(np.square(frame), dtype=np.float64)))
            if rms < best_rms:
                best_rms = rms
                best_boundary = search_start + offset + frame_samples
        return min(best_boundary, hard_end)
