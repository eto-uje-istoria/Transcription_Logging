"""Verify evidence, audio time projection and provider response validation without paid services."""

import json
import wave
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from openai import OpenAI
from test_exports import sample_documents

from app.alignment.service import TranscriptAligner
from app.audio.chunker import AudioChunker
from app.audio.preprocessor import AudioPreprocessor
from app.core.config import Settings
from app.core.exceptions import PipelineError, RetryableError, TranscriptionError
from app.domain.documents import Participant, Turn
from app.domain.models import AudioChunk, DiarizationResult, OverlapRegion, SpeakerSegment
from app.llm.context import transcript_blocks
from app.llm.speaker_names import SpeakerNameResolver, participant_tags
from app.llm.summarizer import MeetingSummarizer, MentionCandidate, PartialSummary
from app.rag.chunking import make_chunks
from app.rag.embeddings import EmbeddingClient
from app.stt.polza import PolzaWhisperTranscriber


def test_audio_boundaries_cover_recording_with_quiet_cut(tmp_path: Path) -> None:
    """Canonical WAV chunks cover a synthetic recording with no gaps or duplicate samples."""
    source = tmp_path / "signal.wav"
    with wave.open(str(source), "wb") as stream:
        stream.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\x00\x10\x00\xf0" * (28 * 8000))
        stream.writeframes(b"\0\0" * (16_000))
        stream.writeframes(b"\x00\x10\x00\xf0" * (6 * 8000))
    settings = Settings(_env_file=None, stt_chunk_seconds=30)
    work = tmp_path / "work"
    artifacts = AudioPreprocessor(settings).preprocess(source, work, enable_denoise=False)
    chunks = AudioChunker(settings).create_chunks(artifacts.enhanced_path, work)
    assert artifacts.sample_rate == 16_000 and artifacts.duration == 35
    assert len(chunks) == 2 and chunks[0].start == 0
    assert 28 < chunks[0].end <= 29 and chunks[0].end == chunks[1].start
    assert chunks[-1].end == 35 and all(chunk.duration < 180 for chunk in chunks)


def test_stt_offsets_punctuation_fallback_and_overlap() -> None:
    """Keep global timing and punctuation consistent on word and segment responses."""
    settings = Settings(_env_file=None)
    chunk = AudioChunk(1, Path("synthetic.wav"), 170, 172)
    adapter = PolzaWhisperTranscriber(settings, None)
    units, level = adapter._parse_units(
        {
            "words": [
                {"word": "Да", "start": 0.1, "end": 0.4},
                {"word": "верно", "start": 0.5, "end": 1.0},
            ]
        },
        chunk,
    )
    adapter._restore_punctuation("Да, верно.", units)
    speaker = SpeakerSegment("SPEAKER_00", 170.0, 172.0)
    result = TranscriptAligner(settings).align(
        units,
        DiarizationResult(
            [speaker],
            [speaker],
            [OverlapRegion(170.2, 170.3, ["SPEAKER_00", "SPEAKER_01"])],
        ),
    )
    assert level == "word" and len(result) == 1
    assert (result[0].start, result[0].end, result[0].text, result[0].overlap) == (
        170.1,
        171.0,
        "Да, верно.",
        True,
    )
    fallback, level = adapter._parse_units(
        {"segments": [{"text": "Итог.", "start": 0, "end": 2.01}]}, chunk
    )
    assert level == "segment" and fallback[0].end == chunk.end
    with pytest.raises(TranscriptionError):
        adapter._parse_units({"words": [{"word": "Да", "start": 0, "end": float("nan")}]}, chunk)


def test_speaker_evidence_after_intro_and_conflicts() -> None:
    """Resolve late evidence, preserve manual overrides and reject third parties."""
    settings = Settings(_env_file=None)
    intro = Turn(id=uuid4(), speaker_id="SPEAKER_00", start=195, end=199, text="Меня зовут Анна.")
    conflicting = Turn(
        id=uuid4(), speaker_id="SPEAKER_00", start=200, end=202, text="Меня зовут Ольга."
    )
    third_party = Turn(
        id=uuid4(), speaker_id="SPEAKER_01", start=203, end=204, text="Обсудили ответ Марии."
    )
    manual = Participant(speaker_id="SPEAKER_02", name="АННА", source="manual")
    people = [
        Participant(speaker_id=intro.speaker_id),
        Participant(speaker_id=third_party.speaker_id),
        manual,
    ]

    def candidate(turn, name):
        return {
            "speaker_id": turn.speaker_id,
            "name": name,
            "confidence": "high",
            "evidence": [
                {
                    "turn_id": str(turn.id),
                    "timestamp": turn.start,
                    "quote": turn.text,
                    "type": "self_intro",
                }
            ],
        }

    output = [candidate(intro, "Анна"), candidate(third_party, "Марии")]
    llm = SimpleNamespace(json_call=lambda *_: {"candidates": output})
    resolver = SpeakerNameResolver(settings, llm)
    resolved = resolver.resolve([intro, third_party], people)
    assert [person.name for person in resolved] == ["Анна", None, "АННА"]
    assert participant_tags(resolved) == ["Анна"]
    output.append(candidate(conflicting, "Ольга"))
    assert resolver.resolve([intro, conflicting, third_party], people)[0].name is None


def test_direct_address_needs_an_attributed_reply() -> None:
    """Keep ambiguous direct addresses unknown, even when a name appears in the source."""
    address = Turn(
        id=uuid4(), speaker_id="SPEAKER_00", start=4, end=5, text="Анна, у тебя есть ответ?"
    )
    reply = Turn(id=uuid4(), speaker_id="SPEAKER_01", start=5, end=6, text="Да, согласна.")
    people = [Participant(speaker_id=turn.speaker_id) for turn in (address, reply)]

    def evidence(turn):
        return {
            "turn_id": str(turn.id),
            "timestamp": turn.start,
            "quote": turn.text,
            "type": "address_and_reply",
        }

    supporting = [evidence(address), evidence(reply)]
    llm = SimpleNamespace(
        json_call=lambda *_: {
            "candidates": [
                {
                    "speaker_id": reply.speaker_id,
                    "name": "Анна",
                    "confidence": "medium",
                    "evidence": supporting,
                }
            ]
        }
    )
    resolver = SpeakerNameResolver(Settings(_env_file=None), llm)
    assert resolver.resolve([address, reply], people)[1].name == "Анна"
    supporting.pop()
    assert resolver.resolve([address, reply], people)[1].name is None


def test_context_and_mention_anchors_are_bounded_and_exact() -> None:
    """Retain a long turn in bounded blocks and reject invented evidence."""
    item = Turn(
        id=uuid4(), speaker_id="SPEAKER_00", start=10, end=50, text="Прошлая встреча. " * 4000
    )
    blocks = transcript_blocks([item], 5000)
    assert len(blocks) > 2 and max(map(len, blocks)) <= 5000
    assert all(
        record["turn_id"] == str(item.id) for block in blocks for record in json.loads(block)
    )
    correct = MentionCandidate(
        source_turn_id=item.id, mention="Прошлая встреча.", semantic_hint="ранее"
    )
    invented = MentionCandidate(
        source_turn_id=item.id, mention="Выдуманная цитата", semantic_hint="ранее"
    )
    mentions = MeetingSummarizer._validate_mentions(uuid4(), [item], [correct, invented, correct])
    assert len(mentions) == 1 and mentions[0].source_timestamp == 10


def test_embedding_response_order_and_dimension() -> None:
    """Reorder indexed floats and reject inconsistent batch responses."""
    settings = Settings(_env_file=None)
    data = [
        SimpleNamespace(index=1, embedding=[0.0, 1.0]),
        SimpleNamespace(index=0, embedding=[1.0, 0.0]),
    ]
    response = SimpleNamespace(model=settings.embedding_model, data=data)
    client = SimpleNamespace(embeddings=SimpleNamespace(create=lambda **_: response))
    embedding = EmbeddingClient(settings, client)
    assert embedding.encode(["one", "two"], 2) == [[1.0, 0.0], [0.0, 1.0]]
    data[0].embedding.append(0)
    with pytest.raises(PipelineError):
        embedding.encode(["one", "two"], 2)


def test_embedding_retry_is_deferred_to_the_job_queue() -> None:
    """Propagate Retry-After from the adapter without an immediate extra provider call."""
    requests = []

    def too_many_requests(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "9"})

    settings = Settings(_env_file=None)
    with OpenAI(
        api_key="fixture",
        base_url="https://provider.test/v1",
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(too_many_requests)),
    ) as client:
        with pytest.raises(RetryableError) as failure:
            EmbeddingClient(settings, client).encode(["тест"], 3072)
    assert failure.value.retry_after == 9
    assert len(requests) == 1 and requests[0].url.path == "/v1/embeddings"


def test_synthesis_compacts_individually_large_partials() -> None:
    """Reduce large individual inputs before final synthesis without skipping any item."""
    settings = Settings(_env_file=None, llm_context_chars=5000)
    base = {
        "goals": [],
        "key_points": [],
        "decisions": [],
        "action_items": [],
        "risks": [],
        "open_questions": [],
        "references_to_previous_meetings": [],
    }

    def complete(_, prompt: str, **kwargs):
        fragments = json.loads(prompt[prompt.rindex('[{"goals"') :])
        values = [part["key_points"][0].split()[0] for part in fragments]
        assert len(json.dumps(fragments, separators=(",", ":"), ensure_ascii=False)) <= 5000
        output = base | {"key_points": values}
        if "short_summary" in prompt:
            return output | {"short_summary": "Готово", "detailed_summary": "Готово"}
        return output

    parts = [
        PartialSummary.model_validate(
            base | {"key_points": [label + " " + "подробность " * 300]}
        ).model_dump_json(exclude={"references_to_previous_meetings"})
        for label in ("первый", "второй", "третий")
    ]
    summary = MeetingSummarizer(settings, SimpleNamespace(json_call=complete))._reduce(parts)
    assert summary.key_points == ["первый", "второй", "третий"]


def test_chunk_ids_and_offsets_survive_reindex() -> None:
    """Split only long text and verify exact visible fragments and stable source anchors."""
    transcript, summary, _ = sample_documents()
    original = transcript.turns[0]
    extended = original.model_copy(update={"text": "Полное предложение с кириллицей. " * 70})
    transcript = transcript.model_copy(update={"turns": [extended]})
    identifier = uuid4()
    chunks = list(make_chunks(identifier, transcript, summary, 128))
    assert chunks == list(make_chunks(identifier, transcript, summary, 128))
    per_turn = [chunk for chunk in chunks if chunk.source_type == "transcript"]
    assert len(per_turn) > 1 and len({chunk.chunk_id for chunk in chunks}) == len(chunks)
    assert all(
        chunk.turn_id == original.id
        and chunk.text == extended.text[chunk.char_start : chunk.char_end]
        and chunk.start == original.start
        and len(chunk.text.encode()) <= 128
        for chunk in per_turn
    )
    assert all(
        chunk.start is None and chunk.section_key
        for chunk in chunks
        if chunk.source_type == "summary"
    )
