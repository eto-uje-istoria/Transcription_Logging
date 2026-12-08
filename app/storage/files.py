"""Own path construction and atomic writes beneath the private data volume."""

import hashlib
import os
import shutil
import stat
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import time
from typing import BinaryIO
from uuid import UUID, uuid4

from app.core.config import Settings
from app.core.exceptions import AudioProcessingError, UploadTooLarge
from app.storage.media import probe_audio

_DOCUMENT_FILES = frozenset({"transcript.json", "transcript.md", "summary.json", "summary.md"})
_AUDIO_TYPES = {
    "aac": "aac",
    "aiff": "aiff",
    "amr": "amr",
    "ape": "ape",
    "asf": "wma",
    "au": "au",
    "caf": "caf",
    "flac": "flac",
    "matroska": "mka",
    "mov": "m4a",
    "mp3": "mp3",
    "ogg": "ogg",
    "rm": "ra",
    "tak": "tak",
    "wav": "wav",
    "wv": "wv",
}


@dataclass(frozen=True)
class StoredAudio:
    """Verified audio metadata for persistence with the meeting."""

    relative_path: str
    filename: str
    sha256: str
    duration_seconds: float


@dataclass(frozen=True)
class StagedRevision:
    """Prepared artifacts whose final rename can run inside a fenced transaction."""

    pending: Path
    destination: Path
    relative_path: str

    def commit(self) -> str:
        """Rename onto the immutable revision path without replacing an earlier result."""
        self.pending.rename(self.destination)
        return self.relative_path


def safe_filename(value: str | None) -> str:
    """Clean untrusted metadata for labels and UTF-8 download filenames."""
    name = (value or "").replace("\\", "/").rsplit("/", 1)[-1]
    normalized = unicodedata.normalize("NFC", name)
    safe = "".join(
        char if (char.isalnum() or char in " ._-()") else "_" for char in normalized
    ).strip(" .")
    return safe[:180].rstrip(" .") or "audio"


class FileStorage:
    """Store originals, work files and revision documents with UUID-scoped paths."""

    def __init__(self, settings: Settings):
        """Bind storage to the configured private, local volume."""
        self.root = settings.data_dir.absolute()
        self.settings = settings

    def store_audio(self, meeting_id: UUID, file: BinaryIO, filename: str | None) -> StoredAudio:
        """Stream, hash, and probe an upload before exposing a stable original path."""
        directory = self._path(("meetings", str(meeting_id), "audio"), create=True)
        pending = directory / f".{uuid4()}.upload"
        size = 0
        sha256 = hashlib.sha256()
        try:
            with pending.open("xb") as output:
                while block := file.read(1024 * 1024):
                    size += len(block)
                    if size > self.settings.max_upload_size_mb * 1024 * 1024:
                        raise UploadTooLarge("Uploaded audio exceeds the configured size limit")
                    sha256.update(block)
                    output.write(block)
                output.flush()
                os.fsync(output.fileno())
            if not size:
                raise AudioProcessingError("Uploaded audio is empty")
            container, duration = probe_audio(pending, self.settings)
            extension = _AUDIO_TYPES.get(container, "media")
            destination = directory / f"original.{extension}"
            # A hard link publishes a fully written file while refusing to replace an original.
            os.link(pending, destination)
            return StoredAudio(
                destination.relative_to(self.root).as_posix(),
                safe_filename(filename),
                sha256.hexdigest(),
                duration,
            )
        finally:
            pending.unlink(missing_ok=True)

    def original(self, meeting_id: UUID, relative_path: str) -> Path:
        """Resolve only a checked original belonging to the requested meeting."""
        filename = relative_path.rsplit("/", 1)[-1]
        expected = f"meetings/{meeting_id}/audio/{filename}"
        if relative_path != expected or filename not in {
            f"original.{extension}" for extension in (*_AUDIO_TYPES.values(), "media")
        }:
            raise ValueError("Invalid original audio path")
        return self._path(("meetings", str(meeting_id), "audio", filename), leaf_file=True)

    def work_dir(self, meeting_id: UUID, job_id: UUID) -> Path:
        """Open an isolated workspace for a job or fenced execution attempt."""
        return self._path(("meetings", str(meeting_id), "work", str(job_id)), create=True)

    def transcript_checkpoint(self, meeting_id: UUID, revision_id: UUID) -> Path:
        """Resolve a private transcript checkpoint when one has been written."""
        return self._path(
            ("meetings", str(meeting_id), "work", str(revision_id), "transcript.json"),
            leaf_file=True,
        )

    def write_revision(
        self, meeting_id: UUID, revision_id: UUID, files: Mapping[str, bytes]
    ) -> str:
        """Commit a complete immutable revision directory by same-volume rename."""
        with self.stage_revision(meeting_id, revision_id, files) as staging:
            return staging.commit()

    @contextmanager
    def stage_revision(
        self,
        meeting_id: UUID,
        revision_id: UUID,
        files: Mapping[str, bytes],
    ) -> Iterator[StagedRevision]:
        """Stage a revision and clean it up if the DB never calls commit."""
        if set(files) != _DOCUMENT_FILES:
            raise ValueError("A revision requires all four canonical documents")
        revisions = self._path(("meetings", str(meeting_id), "revisions"), create=True)
        staging = revisions / f".{revision_id}.{uuid4()}.staging"
        staging.mkdir()
        try:
            for name, content in files.items():
                if not content:
                    raise ValueError("Empty revision document")
                with (staging / name).open("xb") as output:
                    output.write(content)
                    output.flush()
                    os.fsync(output.fileno())
            destination = revisions / str(revision_id)
            yield StagedRevision(
                staging, destination, destination.relative_to(self.root).as_posix()
            )
        finally:
            if staging.exists():
                shutil.rmtree(staging)

    def remove_work(self, meeting_id: UUID, work_id: UUID) -> None:
        """Clean one completed or superseded workspace without touching other jobs."""
        try:
            folder = self._path(("meetings", str(meeting_id), "work", str(work_id)))
        except FileNotFoundError:
            return
        shutil.rmtree(folder)

    def remove_revision(self, meeting_id: UUID, revision_id: UUID) -> None:
        """Remove an inactive revision after authority and retention checks by the caller."""
        try:
            folder = self._path(("meetings", str(meeting_id), "revisions", str(revision_id)))
        except FileNotFoundError:
            return
        shutil.rmtree(folder)

    @staticmethod
    @contextmanager
    def staged_bytes(destination: Path, content: bytes) -> Iterator[Path]:
        """Write and flush a document next to its eventual atomic destination."""
        pending = destination.with_name(f".{destination.name}.{uuid4()}.tmp")
        try:
            with pending.open("xb") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            yield pending
        finally:
            pending.unlink(missing_ok=True)

    def revision_files(
        self, meeting_id: UUID, revision_id: UUID, relative_path: str
    ) -> dict[str, Path]:
        """Resolve a complete stored revision and reject links and mismatched paths."""
        parts = ("meetings", str(meeting_id), "revisions", str(revision_id))
        if relative_path != "/".join(parts):
            raise ValueError("Invalid revision path")
        return {
            name: self._path((*parts, name), leaf_file=True) for name in sorted(_DOCUMENT_FILES)
        }

    def export_directory(self, meeting_id: UUID, revision_id: UUID) -> Path:
        """Create a private cache directory inside a verified revision."""
        parts = ("meetings", str(meeting_id), "revisions", str(revision_id))
        self._path(parts)
        return self._path((*parts, "exports"), create=True)

    @staticmethod
    def prune_exports(directory: Path, keep: Path) -> None:
        """Remove aged cache files while retaining files that might still be streaming."""
        cutoff = time() - 24 * 3600
        for item in directory.iterdir():
            if item != keep and item.suffix in {".pdf", ".docx", ".md", ".tmp"}:
                try:
                    info = item.lstat()
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                        item.unlink()
                except (FileNotFoundError, PermissionError):
                    # A different request or a download can race an optional eviction.
                    continue

    def remove_meeting(self, meeting_id: UUID) -> None:
        """Remove a tombstoned meeting after the caller fences concurrent work."""
        try:
            folder = self._path(("meetings", str(meeting_id)))
        except FileNotFoundError:
            return
        shutil.rmtree(folder)

    def _path(
        self, parts: tuple[str, ...], *, create: bool = False, leaf_file: bool = False
    ) -> Path:
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
        _check_node(self.root, leaf_file=False)
        path = self.root
        for index, part in enumerate(parts):
            path = path / part
            if create:
                path.mkdir(exist_ok=True)
            _check_node(path, leaf_file=leaf_file and index == len(parts) - 1)
        return path


def _check_node(path: Path, *, leaf_file: bool) -> None:
    info = path.lstat()
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    expected_type = stat.S_ISREG if leaf_file else stat.S_ISDIR
    if reparse or stat.S_ISLNK(info.st_mode) or not expected_type(info.st_mode):
        raise ValueError("Unsafe filesystem entry in private meeting storage")
