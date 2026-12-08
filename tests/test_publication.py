"""Verify publication, revision boundaries and linking on an actual Qdrant instance."""

import json
import os
import socket
import subprocess
import time
import wave
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from shutil import which
from tempfile import TemporaryDirectory
from uuid import uuid4, uuid5

import httpx
import pytest
from fastapi.testclient import TestClient
from test_exports import export_settings

from app.application.jobs import JobQueue, writer_transaction
from app.core.config import Settings
from app.core.exceptions import PipelineError, RetryableError
from app.core.security import AdminAuth
from app.db.base import utc_now
from app.db.models import Job, JobStatus, JobType
from app.db.session import sessions, sqlite_engine, upgrade_database
from app.domain.documents import (
    Participant,
    PreviousMeetingMention,
    SummaryContent,
    TranscriptContent,
    Turn,
)
from app.main import create_app
from app.rag.index import RevisionIndex
from app.rag.linker import ReferenceLinker
from app.rag.qdrant import QdrantIndex
from app.storage.files import FileStorage
from app.worker.runner import Worker


@pytest.fixture
def qdrant_url():
    """Use a disposable Qdrant server via Compose or an opt-in local executable."""
    if existing := os.environ.get("QDRANT_TEST_URL"):
        yield existing
        return
    executable = os.environ.get("QDRANT_TEST_EXECUTABLE")
    if not executable:
        pytest.skip("Set QDRANT_TEST_URL or QDRANT_TEST_EXECUTABLE for real Qdrant tests")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    # Qdrant segment filenames are long on Windows. Keep its temporary root short.
    with (
        TemporaryDirectory(prefix="qd-") as directory,
        (Path(directory) / "server.log").open("wb") as log,
    ):
        process = subprocess.Popen(
            [executable],
            cwd=directory,
            stdout=log,
            stderr=subprocess.STDOUT,
            env=os.environ
            | {
                "QDRANT__TELEMETRY_DISABLED": "true",
                "QDRANT__SERVICE__HOST": "127.0.0.1",
                "QDRANT__SERVICE__HTTP_PORT": str(port),
                "QDRANT__SERVICE__GRPC_PORT": "0",
            },
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            with httpx.Client(timeout=1, trust_env=False) as client:
                for _ in range(60):
                    if process.poll() is not None:
                        pytest.fail(
                            f"Disposable Qdrant failed to start (exit {process.returncode})"
                        )
                    try:
                        if client.get(url + "/readyz").status_code == 200:
                            break
                    except httpx.RequestError:
                        pass
                    time.sleep(0.1)
                else:
                    pytest.fail("Disposable Qdrant did not become ready")
            yield url
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


class FixtureEmbeddings:
    """Controlled matching scores; the real service exercises vector REST operations."""

    def encode(self, texts, dimension=None):
        assert dimension in {None, 3}
        return [[1.0, 0.0, 0.0] for _ in texts]


class FixtureValidator:
    """Propose quotes for actual evidence and one deliberately unsupported match."""

    def __init__(self) -> None:
        self.calls = 0

    def json_call(self, _, prompt, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return {"confirmed": [{"chunk_id": "INVALID", "quote": "Невалидный ответ."}]}
        data, _ = json.JSONDecoder().raw_decode(prompt[prompt.index("{") :])
        quote = "Согласовали Qdrant для индекса."
        return {
            "confirmed": [
                {"chunk_id": item["chunk_id"], "quote": quote}
                for item in data["fragments"]
                if "Qdrant" in item["text"]
            ]
        }


class FixturePipeline:
    """Produce synthetic documents and verify edit-derived mention extraction."""

    def __init__(self):
        self.ordinal = 0
        self.summarizer = self
        self.next_text = None

    def transcribe(self, meeting_id, *_, **__):
        self.ordinal += 1
        text = self.next_text or (
            "Как решили на прошлой встрече, используем Qdrant."
            if self.ordinal == 1
            else "Согласовали Qdrant для индекса."
        )
        self.next_text = None
        return TranscriptContent(
            duration_seconds=1,
            timestamp_level="word",
            language="ru",
            participants=[Participant(speaker_id="SPEAKER_00", name="Анна", source="manual")],
            turns=[
                Turn(
                    id=uuid5(meeting_id, "fixture-turn"),
                    speaker_id="SPEAKER_00",
                    speaker_name="Анна",
                    start=0,
                    end=1,
                    text=text,
                )
            ],
        )

    def summarize(self, meeting_id, turns):
        return SummaryContent(
            short_summary="Черновой текст", detailed_summary="Итог."
        ), self.extract_mentions(meeting_id, turns)

    def extract_mentions(self, meeting_id, turns):
        turn = turns[0]
        quote = next(
            (
                candidate
                for candidate in (
                    "Как решили на прошлой встрече",
                    "Оставляем согласованный вариант",
                )
                if candidate in turn.text
            ),
            None,
        )
        if quote is None:
            return []
        return [
            PreviousMeetingMention(
                mention_id=uuid5(meeting_id, "fixture-mention"),
                source_turn_id=turn.id,
                source_timestamp=0,
                mention=quote,
                semantic_hint="Qdrant",
            )
        ]


@pytest.mark.integration
def test_late_publication_and_edit_flow(tmp_path: Path, qdrant_url: str, monkeypatch) -> None:
    """Run real Qdrant upsert/search/delete while mocking paid model calls."""
    if which("ffprobe") is None:
        pytest.skip("FFprobe is required for the local audio integration check")
    fonts = export_settings()
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "app",
        qdrant_url=qdrant_url,
        qdrant_collection="test_" + uuid4().hex[:12],
        jwt_secret="test secret with enough different characters 0123456789",
        admin_password="test administrator password",
        pdf_font_regular=fonts.pdf_font_regular,
        pdf_font_bold=fonts.pdf_font_bold,
    )
    engine = sqlite_engine(settings)
    upgrade_database(engine)
    factory = sessions(engine)
    AdminAuth(settings, factory).bootstrap()
    queue = JobQueue(factory, settings)
    source = BytesIO()
    with wave.open(source, "wb") as stream:
        stream.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0\1" * 16_000)

    with (
        httpx.Client(base_url=qdrant_url, trust_env=False) as http,
        TestClient(create_app(settings)) as client,
    ):
        qdrant = QdrantIndex(settings, http)
        index = RevisionIndex(settings, factory, FixtureEmbeddings(), qdrant)
        validator = FixtureValidator()
        pipeline = FixturePipeline()
        worker = Worker(
            queue,
            FileStorage(settings),
            pipeline,
            index,
            ReferenceLinker(settings, index, validator),
        )
        login = client.post(
            "/v1/auth/login", json={"username": "admin", "password": "test administrator password"}
        )
        admin = {"Authorization": f"Bearer {login.json()['access_token']}"}

        def drain() -> None:
            for _ in range(24):
                if not worker.run_once():
                    return
            pytest.fail("Disposable queue did not drain")

        def upload(title, recorded_at, text=None):
            pipeline.next_text = text
            response = client.post(
                "/v1/meetings",
                headers=admin,
                files={"file": ("sample.wav", source.getvalue())},
                data={"title": title, "recorded_at": recorded_at},
            )
            assert response.status_code == 202, response.text
            drain()
            return "/v1/meetings/" + response.json()["meeting_id"]

        try:
            newer = upload("Проверка 100% архитектуры", "2026-12-05")
            assert client.get(newer).status_code == 404
            assert client.get(newer + "?view=draft").status_code == 401
            assert (
                client.post(
                    newer + "/publish", headers=admin, json={"expected_revision": 1}
                ).status_code
                == 200
            )
            assert client.get(newer + "/references").json()["references"] == []

            older = upload("Прошлое решение", "2026-11-25")
            assert client.get(newer + "/references").json()["references"] == []
            assert (
                client.post(
                    older + "/publish", headers=admin, json={"expected_revision": 1}
                ).status_code
                == 200
            )
            drain()
            (reference,) = client.get(newer + "/references").json()["references"]
            assert validator.calls == 2
            chunk_url = "/v1/chunks/" + reference["target"]["chunk_id"]
            assert client.get(chunk_url).json()["text"] == "Согласовали Qdrant для индекса."
            assert (
                client.get("/v1/meetings", params={"q": "100%", "participant": "АННА"}).json()[
                    "total"
                ]
                == 1
            )
            assert client.get(older + "/audio").status_code == 401
            for kind in ("summary", "transcript"):
                for export_format in ("pdf", "docx", "md"):
                    downloaded = client.get(
                        newer + f"/exports/{kind}", params={"format": export_format}
                    )
                    assert downloaded.status_code == 200 and downloaded.content
                    assert "filename*=utf-8''" in downloaded.headers["Content-Disposition"]
                    assert downloaded.headers["Cache-Control"] == "no-store"
            markdown_url = newer + "/exports/summary?format=md"
            before = client.get(markdown_url).content
            assert "Прошлое решение" in before.decode()
            assert client.get(markdown_url).content == before
            assert (
                client.post(
                    older + "/unpublish", headers=admin, json={"expected_revision": 1}
                ).status_code
                == 204
            )
            assert "Прошлое решение" not in client.get(markdown_url).content.decode()
            assert client.get(chunk_url).status_code == 404
            assert (
                client.post(
                    older + "/publish", headers=admin, json={"expected_revision": 1}
                ).status_code
                == 200
            )
            drain()
            with writer_transaction(factory) as session:
                queue.enqueue(session, JobType.REBUILD_INDEX, None, None)
            drain()
            assert client.get(chunk_url).status_code == 200

            edit = client.put(
                newer + "/summary",
                headers=admin,
                json={
                    "expected_revision": 1,
                    "short_summary": "Ручной текст",
                    "detailed_summary": "Проверено.",
                },
            )
            assert edit.status_code == 200, edit.text
            original_upsert = qdrant.upsert

            def partial_upsert(pairs):
                original_upsert(pairs[:1])
                raise RetryableError("Synthetic interruption after a real point upsert")

            with monkeypatch.context() as patch:
                patch.setattr(qdrant, "upsert", partial_upsert)
                assert worker.run_once()
            with writer_transaction(factory) as session:
                (failed,) = [
                    job
                    for job in session.query(Job).filter_by(status=JobStatus.QUEUED)
                    if job.last_error
                ]
                failed.available_at = utc_now() - timedelta(seconds=1)
            assert client.get(newer + "/summary").json()["short_summary"] == "Черновой текст"
            drain()
            assert client.get(newer + "/summary").json()["short_summary"] == "Черновой текст"
            draft = client.get(newer + "/transcript?view=draft", headers=admin).json()
            edited = client.patch(
                newer + "/transcript",
                headers=admin,
                json={
                    "expected_revision": 2,
                    "turns": [{"id": draft["turns"][0]["id"], "text": "Исправленная реплика."}],
                },
            )
            assert edited.status_code == 200 and edited.json()["summary_stale"]
            drain()
            assert (
                client.get(newer + "/summary?view=draft", headers=admin).json()["short_summary"]
                == "Ручной текст"
            )
            assert (
                client.post(
                    newer + "/publish", headers=admin, json={"expected_revision": 3}
                ).status_code
                == 409
            )
            publish = client.post(
                newer + "/publish",
                headers=admin,
                json={
                    "expected_revision": 3,
                    "confirm_stale_summary": True,
                },
            )
            assert publish.status_code == 200, publish.text
            assert client.get(newer + "/summary").json()["short_summary"] == "Ручной текст"
            assert client.get(newer + "/references").json()["references"] == []
            assert (
                client.post(
                    newer + "/regenerate-summary",
                    headers=admin,
                    json={
                        "expected_revision": 3,
                    },
                ).status_code
                == 409
            )
            assert (
                client.post(
                    newer + "/regenerate-summary",
                    headers=admin,
                    json={
                        "expected_revision": 3,
                        "confirm_overwrite": True,
                    },
                ).status_code
                == 202
            )
            drain()
            assert client.get(newer + "/summary").json()["short_summary"] == "Ручной текст"
            assert (
                client.get(newer + "/summary?view=draft", headers=admin).json()["short_summary"]
                == "Черновой текст"
            )
            assert (
                client.patch(
                    newer,
                    headers=admin,
                    json={"expected_revision": 3, "title": "Устаревшая правка"},
                ).status_code
                == 409
            )
            edited_names = client.patch(
                newer + "/participants",
                headers=admin,
                json={
                    "expected_revision": 4,
                    "participants": [{"speaker_id": "SPEAKER_00", "name": "Елена"}],
                },
            )
            assert edited_names.status_code == 200 and edited_names.json()["tags"] == ["Елена"]
            assert client.get(newer).json()["tags"] == ["Анна"]
            drain()
            assert (
                client.post(
                    older + "/unpublish", headers=admin, json={"expected_revision": 1}
                ).status_code
                == 204
            )
            assert client.get(chunk_url).status_code == 404
            assert (
                client.delete(older, headers=admin, params={"expected_revision": 1}).status_code
                == 202
            )
            drain()
            assert client.get(older + "?view=draft", headers=admin).status_code == 404
            assert client.get(chunk_url).status_code == 404
            assert index.metadata().dimension == 3
            with pytest.raises(PipelineError, match="incompatible"):
                qdrant.ensure(2)

            first = upload("Первое решение", "2026-12-01")
            second = upload("Второе решение", "2026-12-02")
            similar = upload("Похожая тема", "2026-12-03", "Только предложили Qdrant для отчёта.")
            same_day = upload("Та же дата", "2026-12-10")
            future = upload("Будущая встреча", "2026-12-11")
            for candidate in (first, second, similar, same_day, future):
                assert (
                    client.post(
                        candidate + "/publish", headers=admin, json={"expected_revision": 1}
                    ).status_code
                    == 200
                )
            drain()
            implicit = upload(
                "Продолжение", "2026-12-10", "Оставляем согласованный вариант, используем Qdrant."
            )
            assert (
                client.post(
                    implicit + "/publish", headers=admin, json={"expected_revision": 1}
                ).status_code
                == 200
            )
            links = client.get(implicit + "/references").json()["references"]
            assert len(links) == 2
            assert {link["source"]["mention"] for link in links} == {
                "Оставляем согласованный вариант"
            }
            targets = {link["target"]["meeting_id"]: link["target"] for link in links}
            first_id = first.rsplit("/", 1)[1]
            assert set(targets) == {first_id, second.rsplit("/", 1)[1]}
            old_chunk = "/v1/chunks/" + targets[first_id]["chunk_id"]
            assert client.get(old_chunk).status_code == 200

            assert (
                client.patch(
                    first + "/transcript",
                    headers=admin,
                    json={
                        "expected_revision": 1,
                        "turns": [
                            {"id": targets[first_id]["turn_id"], "text": "Решение пересмотрели."}
                        ],
                    },
                ).status_code
                == 200
            )
            assert client.get(old_chunk).status_code == 200
            drain()
            assert (
                client.post(
                    first + "/publish",
                    headers=admin,
                    json={"expected_revision": 2, "confirm_stale_summary": True},
                ).status_code
                == 200
            )
            assert client.get(old_chunk).status_code == 404
            drain()
            links = client.get(implicit + "/references").json()["references"]
            assert [link["target"]["meeting_id"] for link in links] == [second.rsplit("/", 1)[1]]
            assert (
                client.patch(
                    second,
                    headers=admin,
                    json={"expected_revision": 1, "title": "Уточнённое решение"},
                ).status_code
                == 200
            )
            drain()
            assert (
                client.post(
                    second + "/publish", headers=admin, json={"expected_revision": 2}
                ).status_code
                == 200
            )
            drain()
            (link,) = client.get(implicit + "/references").json()["references"]
            assert link["target"]["meeting_title"] == "Уточнённое решение"
        finally:
            qdrant.drop_collection()
    engine.dispose()
