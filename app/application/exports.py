"""Cache export renderings by immutable revision and active reference set."""

import stat
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore

from app.application.publication import read_revision
from app.application.reading import ReferenceView
from app.core.config import Settings
from app.core.exceptions import RetryableError
from app.db.models import MeetingRevision
from app.output.exporters import RENDERER_VERSION, ExportFormat, render_document
from app.rag.chunking import DocumentType
from app.storage.files import FileStorage


class ExportService:
    """Protect cache writes and bound document rendering concurrency."""

    def __init__(self, settings: Settings, storage: FileStorage):
        """Bind render settings and private artifact storage to the API."""
        self.settings = settings
        self.storage = storage
        self.slots = BoundedSemaphore(1)

    def cached(
        self,
        revision: MeetingRevision,
        refs: list[ReferenceView],
        kind: DocumentType,
        format: ExportFormat,
    ) -> Path:
        """Return a complete cached file, rendering atomically on cache miss."""
        directory = self.storage.export_directory(revision.meeting_id, revision.id)
        imprint = sha256()
        imprint.update(f"{RENDERER_VERSION}:{format}:{self.settings.public_base_url}".encode())
        if format == "pdf":
            for font in (self.settings.pdf_font_regular, self.settings.pdf_font_bold):
                try:
                    imprint.update(f"{font}:{font.stat().st_mtime_ns}".encode())
                except OSError as exc:
                    raise RetryableError("PDF fonts are unavailable") from exc
        for link in refs:
            imprint.update(link.model_dump_json().encode())
        destination = directory / f"{kind}-{imprint.hexdigest()}.{format}"
        if self._usable(destination):
            return destination
        if not self.slots.acquire(timeout=10):
            raise RetryableError("Export generation is busy")
        try:
            if self._usable(destination):
                return destination
            transcript, summary = read_revision(self.storage, revision)
            document = transcript if kind == "transcript" else summary
            content = render_document(document, refs, self.settings, format)
            with self.storage.staged_bytes(destination, content) as pending:
                pending.replace(destination)
            self.storage.prune_exports(directory, destination)
            return destination
        finally:
            self.slots.release()

    @staticmethod
    def _usable(path: Path) -> bool:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size > 0
