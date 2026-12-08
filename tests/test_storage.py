"""Verify upload and revision storage with disposable synthetic data."""

import hashlib
import shutil
import wave
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import Settings
from app.core.exceptions import AudioProcessingError, UploadTooLarge
from app.storage.files import FileStorage


def test_original_is_probed_and_kept_byte_for_byte(tmp_path: Path) -> None:
    """Validate container bytes and ignore the user-controlled filename extension."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        pytest.skip("FFprobe is required for the local audio integration check")
    audio = BytesIO()
    with wave.open(audio, "wb") as stream:
        stream.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0\1" * 8000)
    original = audio.getvalue()
    storage = FileStorage(Settings(_env_file=None, data_dir=tmp_path, ffprobe_path=ffprobe))
    meeting_id = uuid4()
    stored = storage.store_audio(meeting_id, BytesIO(original), "../Тестовая запись.exe")
    assert stored.filename == "Тестовая запись.exe"
    assert stored.relative_path.endswith("/original.wav")
    assert stored.duration_seconds == 0.5
    assert stored.sha256 == hashlib.sha256(original).hexdigest()
    assert storage.original(meeting_id, stored.relative_path).read_bytes() == original
    with pytest.raises(ValueError):
        storage.original(uuid4(), stored.relative_path)

    with pytest.raises(AudioProcessingError):
        storage.store_audio(uuid4(), BytesIO(b"invalid audio"), "invalid.wav")
    assert not list(tmp_path.rglob("*.upload"))


def test_failed_upload_and_incomplete_revision_leave_no_partial_files(tmp_path: Path) -> None:
    """Ensure rejected uploads and invalid staging directories never become usable files."""
    storage = FileStorage(Settings(_env_file=None, data_dir=tmp_path, max_upload_size_mb=1))
    meeting_id = uuid4()
    revision_id = uuid4()
    with pytest.raises(UploadTooLarge):
        storage.store_audio(meeting_id, BytesIO(b"\0" * (1024 * 1024 + 1)), "test")
    assert not list(tmp_path.rglob("*.upload"))
    assert not list(tmp_path.rglob("original.*"))
    files = {
        f"{kind}.{suffix}": b"sample"
        for kind in ("transcript", "summary")
        for suffix in ("md", "json")
    }
    with pytest.raises(ValueError):
        storage.write_revision(meeting_id, revision_id, files | {"summary.md": b""})
    assert not list(tmp_path.rglob("*.staging"))
    path = storage.write_revision(meeting_id, revision_id, files)
    assert {
        name: item.read_bytes()
        for name, item in storage.revision_files(meeting_id, revision_id, path).items()
    } == files
    with pytest.raises(OSError):
        storage.write_revision(meeting_id, revision_id, files)
    storage.remove_meeting(meeting_id)
    storage.remove_meeting(meeting_id)
    assert not (tmp_path / "meetings" / str(meeting_id)).exists()
