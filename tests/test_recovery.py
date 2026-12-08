"""Verify backup and restore on an isolated app data root."""

import json
import wave
from datetime import date
from os import utime
from pathlib import Path
from shutil import which
from time import time
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.application.jobs import JobQueue
from app.application.legacy_import import import_legacy
from app.application.retention import prune_derived
from app.core.config import Settings
from app.db.models import Meeting, MeetingRevision
from app.db.session import sessions, sqlite_engine, upgrade_database
from app.rag.qdrant import QdrantIndex
from app.storage.backup import create_backup, restore_backup
from app.storage.files import FileStorage


def test_prune_removes_only_old_generated_staging(tmp_path: Path) -> None:
    """Dry-run and reap stale staging without touching originals or recent uploads."""
    settings = Settings(_env_file=None, data_dir=tmp_path)
    engine = sqlite_engine(settings)
    upgrade_database(engine)
    identifier = uuid4()
    root = tmp_path / "meetings" / str(identifier)
    audio = root / "audio"
    audio.mkdir(parents=True)
    staging = root / "revisions" / f".{uuid4()}.{uuid4()}.staging"
    staging.mkdir(parents=True)
    interrupted = audio / f".{uuid4()}.upload"
    recent = audio / f".{uuid4()}.upload"
    original = audio / "original.wav"
    unknown = audio / ".keep.upload"
    for path in (interrupted, recent, original, unknown, staging / "summary.json"):
        path.write_bytes(b"synthetic file bytes")
    old = time() - 3 * 24 * 3600
    for path in (interrupted, staging, original, unknown):
        utime(path, (old, old))
    queue = JobQueue(sessions(engine), settings)
    storage = FileStorage(settings)
    qdrant = Mock(spec=QdrantIndex)
    assert prune_derived(queue, storage, qdrant, apply=False) == 2
    assert interrupted.exists() and staging.exists()
    assert prune_derived(queue, storage, qdrant, apply=True) == 2
    assert not interrupted.exists() and not staging.exists()
    assert recent.exists() and original.exists() and unknown.exists()
    qdrant.delete.assert_not_called()
    engine.dispose()


def test_backup_restore_preserves_database_and_original(tmp_path: Path) -> None:
    """Restore a consistent local copy without touching the source data."""
    data = tmp_path / "source"
    backup = tmp_path / "backup"
    restored = tmp_path / "new"
    engine = sqlite_engine(Settings(_env_file=None, data_dir=data))
    upgrade_database(engine)
    with sessions(engine).begin() as session:
        meeting = Meeting(
            original_filename="test.wav", audio_path="from-fixture", audio_sha256="b" * 64
        )
        session.add(meeting)
    relative = Path("meetings") / str(meeting.id) / "audio" / "original.wav"
    (data / relative).parent.mkdir(parents=True)
    (data / relative).write_bytes(b"synthetic file bytes")
    create_backup(engine, data, backup)
    restore_backup(backup, restored)
    with pytest.raises(ValueError):
        restore_backup(backup, restored)
    new_engine = sqlite_engine(Settings(_env_file=None, data_dir=restored))
    with sessions(new_engine)() as session:
        copied = session.get(Meeting, meeting.id)
        assert copied and copied.original_filename == meeting.original_filename
    assert (restored / relative).read_bytes() == (data / relative).read_bytes()
    new_engine.dispose()
    engine.dispose()


def test_legacy_import_dry_run_and_draft_preserve_source(tmp_path: Path) -> None:
    """Validate an old result and persist only after explicit import confirmation."""
    if not which("ffprobe"):
        pytest.skip("FFprobe is required for the local audio integration check")
    identifier = uuid4()
    source = tmp_path / identifier.hex
    (source / "input").mkdir(parents=True)
    (source / "output").mkdir()
    with wave.open(str(source / "input" / "sample.wav"), "wb") as stream:
        stream.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0\1" * 16_000)
    output = source / "output" / "result.json"
    output.write_text(
        json.dumps(
            {
                "segments": [
                    {
                        "speaker": "SPEAKER_00",
                        "start": 0.1,
                        "end": 0.9,
                        "text": "Решили на прошлой встрече.",
                    }
                ],
                "stt": {"timestamp_level": "word"},
                "summary": {
                    "title": "Старый заголовок",
                    "short_summary": "",
                    "detailed_summary": "Итог",
                    "references_to_previous_meetings": [
                        {
                            "mention": "на прошлой встрече",
                            "time": "00:00",
                            "semantic_hint": "решение",
                        }
                    ],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    original = output.read_bytes()
    settings = Settings(_env_file=None, data_dir=tmp_path / "new-data")
    engine = sqlite_engine(settings)
    upgrade_database(engine)
    factory = sessions(engine)
    queue = JobQueue(factory, settings)
    storage = FileStorage(settings)
    options = (source, "Новый заголовок", date(2026, 12, 1), storage, queue)
    assert import_legacy(*options, dry_run=True) == identifier
    with factory() as session:
        assert session.get(Meeting, identifier) is None
    assert import_legacy(*options, dry_run=False) == identifier
    with factory() as session:
        meeting = session.get(Meeting, identifier)
        assert meeting and meeting.draft_revision_id and meeting.published_revision_id is None
        revision = session.get(MeetingRevision, meeting.draft_revision_id)
        assert (
            revision
            and revision.recorded_at == date(2026, 12, 1)
            and len(revision.mentions_json) == 1
        )
    assert output.read_bytes() == original
    engine.dispose()
