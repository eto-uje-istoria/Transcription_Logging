"""Worker-owned orchestration of the existing audio-to-meeting algorithms."""

import logging
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from openai import OpenAI

from app.alignment.service import TranscriptAligner
from app.audio.chunker import AudioChunker
from app.audio.preprocessor import AudioPreprocessor
from app.core.config import Settings
from app.core.exceptions import DiarizationError
from app.db.models import Stage
from app.diarization.service import PyannoteDiarizationService
from app.domain.documents import (
    DiarizationInterval,
    Overlap,
    Participant,
    PreviousMeetingMention,
    SummaryContent,
    TranscriptContent,
    Turn,
    turn_id,
)
from app.llm.client import InvalidModelOutput, PolzaLLM
from app.llm.speaker_names import SpeakerNameResolver
from app.llm.summarizer import MeetingSummarizer
from app.stt.polza import PolzaWhisperTranscriber

Progress = Callable[[Stage, dict[str, int | str] | None], None]
logger = logging.getLogger(__name__)


class MeetingTranscriptionPipeline:
    """Reuse one CPU diarizer and one Polza connection pool in the worker."""

    def __init__(self, settings: Settings, client: OpenAI):
        """Bind adapters without downloading the model until used or prefetched."""
        self.preprocessor = AudioPreprocessor(settings)
        self.chunker = AudioChunker(settings)
        self.diarizer = PyannoteDiarizationService(settings)
        self.stt = PolzaWhisperTranscriber(settings, client)
        self.aligner = TranscriptAligner(settings)
        llm = PolzaLLM(settings, client)
        self.names = SpeakerNameResolver(settings, llm)
        self.summarizer = MeetingSummarizer(settings, llm)

    def transcribe(
        self,
        meeting_id: UUID,
        source: Path,
        work: Path,
        *,
        denoise: bool,
        num_speakers: int | None,
        language: str | None,
        report: Progress,
        stt_cache: Path | None = None,
        checkpoint: Callable[[Path, bytes], None] | None = None,
    ) -> TranscriptContent:
        """Run media preparation, STT, diarization alignment and speaker resolution."""
        report(Stage.PREPROCESSING, None)
        artifacts = self.preprocessor.preprocess(source, work, enable_denoise=denoise)
        report(Stage.DIARIZATION, None)
        diarization = self.diarizer.run(artifacts.canonical_path, num_speakers)
        if not diarization.exclusive_segments:
            raise DiarizationError("No speech regions were detected")
        chunks = self.chunker.create_chunks(artifacts.enhanced_path, work)
        report(Stage.TRANSCRIBING, {"completed": 0, "total": len(chunks), "unit": "audio_chunks"})
        transcription = self.stt.transcribe(
            chunks,
            language=language or "ru",
            progress=lambda completed, total: report(
                Stage.TRANSCRIBING, {"completed": completed, "total": total, "unit": "audio_chunks"}
            ),
            cache=stt_cache,
            checkpoint=checkpoint,
        )
        report(Stage.ALIGNING, None)
        segments = self.aligner.align(transcription.units, diarization)
        turns = [
            Turn(
                id=turn_id(meeting_id, index, segment.speaker, segment.start, segment.end),
                speaker_id=segment.speaker,
                text=segment.text,
                start=segment.start,
                end=segment.end,
                overlap=segment.overlap,
            )
            for index, segment in enumerate(segments)
            if segment.text.strip()
        ]
        participants = [
            Participant(speaker_id=speaker)
            for speaker in sorted(
                {
                    segment.speaker
                    for segment in diarization.regular_segments + diarization.exclusive_segments
                }
            )
        ]
        report(Stage.RESOLVING_SPEAKERS, None)
        try:
            participants = self.names.resolve(turns, participants)
        except InvalidModelOutput:
            # Unknown labels preserve provenance when an optional inference is unusable.
            logger.warning(
                "Speaker names unresolved because the provider response failed validation"
            )
        names = {participant.speaker_id: participant.name for participant in participants}
        return TranscriptContent(
            duration_seconds=artifacts.duration,
            language=language or "ru",
            timestamp_level=transcription.timestamp_level,
            participants=participants,
            turns=[
                turn.model_copy(update={"speaker_name": names.get(turn.speaker_id)})
                for turn in turns
            ],
            overlaps=[
                Overlap(start=item.start, end=item.end, speakers=item.speakers)
                for item in diarization.overlaps
            ],
            diarization_regular=[
                DiarizationInterval(speaker_id=item.speaker, start=item.start, end=item.end)
                for item in diarization.regular_segments
            ],
            diarization_exclusive=[
                DiarizationInterval(speaker_id=item.speaker, start=item.start, end=item.end)
                for item in diarization.exclusive_segments
            ],
        )

    def summarize(
        self,
        meeting_id: UUID,
        turns: list[Turn],
    ) -> tuple[SummaryContent, list[PreviousMeetingMention]]:
        """Create a protocol and independently anchored previous-meeting mentions."""
        return self.summarizer.summarize(meeting_id, turns)
