"""Validate Polza Whisper timestamps and project them onto the recording timeline."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any, Literal

from openai import APIError, OpenAI, omit
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.core.exceptions import TranscriptionError
from app.core.polza import provider_error
from app.core.text import append_token, response_to_dict
from app.domain.models import AudioChunk, STTUnit, TranscriptionResult

logger = logging.getLogger(__name__)


class ChunkTranscript(BaseModel):
    """Normalized checkpoint for one exact audio chunk and provider configuration."""

    units: list[STTUnit]
    timestamp_level: Literal["word", "segment", "none"]


class PolzaWhisperTranscriber:
    """Whisper-1 via Polza.ai with word timestamps and global-time projection."""

    def __init__(self, settings: Settings, client: OpenAI):
        self.settings = settings
        self.client = client

    def transcribe(
        self,
        chunks: list[AudioChunk],
        *,
        language: str | None,
        progress: Callable[[int, int], None],
        cache: Path | None = None,
        checkpoint: Callable[[Path, bytes], None] | None = None,
    ) -> TranscriptionResult:
        """Transcribe chunks in order and mark segment fallback explicitly."""
        all_units: list[STTUnit] = []
        timestamp_levels: set[Literal["word", "segment"]] = set()

        for index, chunk in enumerate(chunks, 1):
            cached = cache / self._cache_filename(chunk, language) if cache else None
            recovered = self._read_checkpoint(cached, chunk)
            if recovered is None:
                recovered = self._request_chunk(chunk, language)
                if checkpoint is not None and cached is not None:
                    checkpoint(cached, recovered.model_dump_json().encode())
            if recovered.timestamp_level != "none":
                timestamp_levels.add(recovered.timestamp_level)
            all_units.extend(recovered.units)
            progress(index, len(chunks))

        if not all_units:
            raise TranscriptionError("The recording contains no recognized speech")
        all_units.sort(key=lambda unit: (unit.start, unit.end))
        timestamp_level: Literal["word", "segment", "mixed"] = (
            "mixed" if len(timestamp_levels) > 1 else next(iter(timestamp_levels))
        )
        return TranscriptionResult(
            units=all_units,
            timestamp_level=timestamp_level,
        )

    def _cache_filename(self, chunk: AudioChunk, language: str | None) -> str:
        with chunk.path.open("rb") as audio:
            digest = file_digest(audio, "sha256").hexdigest()
        metadata = f"1:{self.settings.stt_model}:{language}:{chunk.index}:{chunk.start}:{chunk.end}:{digest}"
        return f"stt-{sha256(metadata.encode()).hexdigest()}.json"

    @staticmethod
    def _read_checkpoint(path: Path | None, chunk: AudioChunk) -> ChunkTranscript | None:
        if path is None or path.is_symlink() or not path.is_file():
            return None
        try:
            saved = ChunkTranscript.model_validate_json(path.read_bytes())
        except (FileNotFoundError, ValidationError):
            return None
        if all(
            unit.chunk_index == chunk.index
            and chunk.start <= unit.start <= unit.end <= chunk.end
            and unit.text.strip()
            for unit in saved.units
        ) and ((saved.timestamp_level == "none") == (not saved.units)):
            return saved
        return None

    def _request_chunk(self, chunk: AudioChunk, language: str | None) -> ChunkTranscript:
        """Call Whisper once and validate the shape before the worker can cache it."""
        try:
            with chunk.path.open("rb") as audio:
                logger.info(
                    "Provider call",
                    extra={"provider": "polza", "operation": "transcription", "count": 1},
                )
                response = self.client.audio.transcriptions.create(
                    model=self.settings.stt_model,
                    file=audio,
                    language=language.split("-")[0] if language else omit,
                    response_format="verbose_json",
                    timestamp_granularities=["word", "segment"],
                )
        except APIError as exc:
            raise provider_error(exc) from exc

        data = response_to_dict(response)
        text = data.get("text")
        if not isinstance(text, str):
            raise TranscriptionError(f"STT chunk {chunk.index} has an invalid text field")
        chunk_text = text.strip()
        units, level = self._parse_units(data, chunk)
        if not units and chunk_text:
            raise TranscriptionError(f"STT chunk {chunk.index} returned text without timestamps")
        if units and level == "word":
            self._restore_punctuation(chunk_text, units)
        return ChunkTranscript(units=units, timestamp_level=level)

    @staticmethod
    def _parse_units(
        data: dict[str, Any],
        chunk: AudioChunk,
    ) -> tuple[list[STTUnit], Literal["word", "segment", "none"]]:
        def parse_item(item: dict[str, Any]) -> STTUnit | None:
            text = item.get("word") or item.get("text")
            start = item.get("start")
            end = item.get("end")
            if not isinstance(text, str) or not text.strip():
                return None
            if (
                not isinstance(start, int | float)
                or not isinstance(end, int | float)
                or isinstance(start, bool)
                or isinstance(end, bool)
                or not math.isfinite(start)
                or not math.isfinite(end)
            ):
                raise TranscriptionError("STT returned nonnumeric or nonfinite timestamps")
            if not (0 <= start <= end <= chunk.duration + 0.25):
                raise TranscriptionError("STT returned timestamps outside the audio chunk")
            # Whisper can round the final timestamp to a frame just beyond the cut.
            return STTUnit(
                text=text.strip(),
                start=min(chunk.end, chunk.start + start),
                end=min(chunk.end, chunk.start + end),
                chunk_index=chunk.index,
            )

        raw_words = data.get("words")
        if isinstance(raw_words, list):
            units = [
                unit
                for item in raw_words
                if isinstance(item, dict)
                for unit in [parse_item(item)]
                if unit is not None
            ]
            if units:
                return units, "word"

        raw_segments = data.get("segments")
        if isinstance(raw_segments, list):
            word_units: list[STTUnit] = []
            for segment in raw_segments:
                if not isinstance(segment, dict):
                    continue
                words = segment.get("words")
                if not isinstance(words, list):
                    continue
                for word in words:
                    if isinstance(word, dict):
                        unit = parse_item(word)
                        if unit:
                            word_units.append(unit)
            if word_units:
                return word_units, "word"

            segment_units = [
                unit
                for item in raw_segments
                if isinstance(item, dict)
                for unit in [parse_item(item)]
                if unit is not None
            ]
            if segment_units:
                return segment_units, "segment"

        return [], "none"

    @staticmethod
    def _normalise_word(text: str) -> str:
        return re.sub(r"[^\wёЁ]+", "", text.lower()).replace("ё", "е")

    def _restore_punctuation(self, full_text: str, units: list[STTUnit]) -> None:
        if not full_text or not units:
            return

        tokens = re.findall(r"[\wЁё]+(?:[-'’][\wЁё]+)*|[^\w\s]", full_text)
        unit_index = 0
        last_matched: int | None = None

        for token in tokens:
            normalised = self._normalise_word(token)
            if not normalised:
                if last_matched is not None and not units[last_matched].text.endswith(token):
                    units[last_matched].text = append_token(
                        units[last_matched].text,
                        token,
                    )
                continue

            match_index: int | None = None
            for candidate in range(unit_index, min(unit_index + 6, len(units))):
                if self._normalise_word(units[candidate].text) == normalised:
                    match_index = candidate
                    break
            if match_index is None:
                continue
            last_matched = match_index
            unit_index = match_index + 1
