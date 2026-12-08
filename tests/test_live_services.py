"""Opt-in smoke tests for authorized provider requests and the gated CPU model."""

import os
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.polza import create_polza_client
from app.domain.documents import Turn
from app.llm.client import PolzaLLM
from app.llm.summarizer import MeetingSummarizer
from app.rag.embeddings import EmbeddingClient


@pytest.mark.live
def test_polza_structured_summary_and_embeddings() -> None:
    """Check paid Polza operations with a text fixture created for this test."""
    if os.getenv("RUN_POLZA_TEXT_SMOKE") != "1":
        pytest.skip("Set RUN_POLZA_TEXT_SMOKE=1 to authorize requests with synthetic text")
    settings = Settings()
    if not settings.polza_api_key.get_secret_value():
        pytest.fail("POLZA_API_KEY is required for the opted-in live check")
    with create_polza_client(settings) as client:
        vectors = EmbeddingClient(settings, client).encode(
            ["Синтетический текст один", "Синтетический текст два"]
        )
        assert len(vectors) == 2 and len(vectors[0]) == len(vectors[1])
        if settings.embedding_model == "openai/text-embedding-3-large":
            assert len(vectors[0]) == 3072
        turn = Turn(
            id=uuid4(),
            speaker_id="SPEAKER_00",
            start=0,
            end=3,
            text="Решили выпустить тестовый отчёт.",
        )
        summary, references = MeetingSummarizer(settings, PolzaLLM(settings, client)).summarize(
            uuid4(), [turn]
        )
        assert summary.short_summary and not references


@pytest.mark.live
def test_approved_audio_polza_and_cpu_community(tmp_path: Path) -> None:
    """Run on a short audio recording expressly authorized for external processing."""
    if os.getenv("RUN_POLZA_AUDIO_SMOKE") != "1":
        pytest.skip("Set RUN_POLZA_AUDIO_SMOKE=1 and APPROVED_TEST_AUDIO for approved short audio")
    from app.application.pipeline import MeetingTranscriptionPipeline

    approved = os.environ.get("APPROVED_TEST_AUDIO")
    if not approved or not Path(approved).is_file():
        pytest.fail("APPROVED_TEST_AUDIO must select a readable, approved synthetic audio file")
    settings = Settings()
    settings.validate_worker_secrets()
    with create_polza_client(settings) as client:
        pipeline = MeetingTranscriptionPipeline(settings, client)
        result = pipeline.transcribe(
            uuid4(),
            Path(approved).resolve(),
            tmp_path,
            denoise=False,
            num_speakers=None,
            language="ru",
            report=lambda *_: None,
        )
        assert result.turns and result.timestamp_level == "word"
