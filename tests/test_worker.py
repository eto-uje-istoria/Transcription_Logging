"""Verify durable queue ownership and a mocked-ML HTTP-to-worker flow."""

import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from shutil import which
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.application.jobs import JobQueue, writer_transaction
from app.core.config import Settings
from app.core.exceptions import LeaseLostError, RetryableError
from app.core.security import AdminAuth
from app.db.base import utc_now
from app.db.models import Job, JobStatus, JobType, Meeting, MeetingRevision, Stage
from app.db.session import sessions, sqlite_engine, upgrade_database
from app.domain.documents import Participant, SummaryContent, TranscriptContent, Turn
from app.main import create_app
from app.storage.files import FileStorage
from app.worker.runner import Worker


def test_concurrent_claim_and_expired_fence(tmp_path: Path) -> None:
    """Two independent callers can claim at most one lease, including after recovery."""
    settings = Settings(_env_file=None, data_dir=tmp_path)
    engine = sqlite_engine(settings)
    upgrade_database(engine)
    factory = sessions(engine)
    queue = JobQueue(factory, settings)
    with writer_transaction(factory) as session:
        job = queue.enqueue(session, JobType.REBUILD_INDEX, None, None)
        assert queue.enqueue(session, JobType.REBUILD_INDEX, None, None).id == job.id
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: queue.claim(), range(2)))
    (claimed,) = [item for item in results if item is not None]
    with factory.begin() as session:
        persistent = session.get(Job, claimed.id)
        assert persistent
        persistent.leased_until = utc_now() - timedelta(seconds=1)
    recovered = queue.claim()
    assert recovered and recovered.lease_token != claimed.lease_token and recovered.attempts == 2
    with pytest.raises(LeaseLostError):
        queue.finish(claimed, lambda *_: pytest.fail("stale worker committed"))
    queue.finish(recovered, lambda *_: None)
    assert queue.claim() is None
    engine.dispose()


class FixturePipeline:
    """Emit one synthetic turn and fail the first summary attempt."""

    calls = 0
    summaries = 0

    def transcribe(self, *args, report, **kwargs) -> TranscriptContent:
        """Simulate recorded transcript content without contacting ML providers."""
        self.calls += 1
        report(Stage.TRANSCRIBING, {"completed": 1, "total": 1, "unit": "audio_chunks"})
        return TranscriptContent(
            duration_seconds=1,
            timestamp_level="word",
            language="ru",
            participants=[Participant(speaker_id="SPEAKER_00")],
            turns=[
                Turn(id=uuid4(), speaker_id="SPEAKER_00", start=0, end=1, text="План согласован.")
            ],
        )

    def summarize(self, *_):
        """Fail once and confirm that the next attempt will reuse the transcript."""
        self.summaries += 1
        if self.summaries == 1:
            raise RetryableError("Temporary synthetic error")
        return SummaryContent(short_summary="План", detailed_summary="План согласован."), []


def test_upload_worker_and_summary_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recover from provider failure and from a rollback after the atomic rename."""
    if not which("ffprobe"):
        pytest.skip("FFprobe is required for the local audio integration check")
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        jwt_secret="test secret with enough different characters 0123456789",
        admin_password="test administrator password",
    )
    engine = sqlite_engine(settings)
    upgrade_database(engine)
    factory = sessions(engine)
    AdminAuth(settings, factory).bootstrap()
    queue = JobQueue(factory, settings)
    pipeline = FixturePipeline()
    worker = Worker(queue, FileStorage(settings), pipeline)
    source = BytesIO()
    with wave.open(source, "wb") as stream:
        stream.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0\1" * 16_000)
    with TestClient(create_app(settings)) as client:
        token = client.post(
            "/v1/auth/login",
            json={
                "username": "admin",
                "password": "test administrator password",
            },
        ).json()["access_token"]
        response = client.post(
            "/v1/meetings",
            files={"file": ("sample.wav", source.getvalue())},
            data={
                "title": "Проверка",
                "recorded_at": "2026-12-01",
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 202, response.text
        result = response.json()
        auth = {"Authorization": f"Bearer {token}"}
        meeting_url = f"/v1/meetings/{result['meeting_id']}"
        assert (
            client.delete(meeting_url, params={"expected_revision": 1}, headers=auth).status_code
            == 409
        )
        assert pipeline.calls == 0
        assert worker.run_once()
        with factory.begin() as session:
            record = session.get(Job, UUID(result["job_id"]))
            assert record and record.status == JobStatus.QUEUED
            record.available_at = utc_now() - timedelta(seconds=1)

        def rollback(*_):
            raise RetryableError("Synthetic rollback after durable rename")

        with monkeypatch.context() as interrupted:
            interrupted.setattr(worker, "_complete", rollback)
            assert worker.run_once()
        with factory.begin() as session:
            record = session.get(Job, UUID(result["job_id"]))
            assert record and record.status == JobStatus.QUEUED
            revision = session.get(MeetingRevision, record.target_revision_id)
            assert revision and revision.artifact_path is None
            on_disk = f"meetings/{revision.meeting_id}/revisions/{revision.id}"
            assert (
                len(FileStorage(settings).revision_files(revision.meeting_id, revision.id, on_disk))
                == 4
            )
            record.available_at = utc_now() - timedelta(seconds=1)
        assert client.get(f"{meeting_url}/transcript").status_code == 404

        assert worker.run_once()
        status = client.get(result["status_url"], headers={"Authorization": f"Bearer {token}"})
        assert status.json()["status"] == "COMPLETED"
        assert status.json()["publication_status"] == "DRAFT"
        assert pipeline.calls == 1 and pipeline.summaries == 2
        meeting_id = UUID(result["meeting_id"])
        with factory() as session:
            meeting = session.get(Meeting, meeting_id)
            assert meeting and meeting.draft_revision_id
            revision = session.get(MeetingRevision, meeting.draft_revision_id)
            assert revision and revision.artifact_path
            assert (
                len(
                    FileStorage(settings).revision_files(
                        meeting_id, revision.id, revision.artifact_path
                    )
                )
                == 4
            )
    engine.dispose()
