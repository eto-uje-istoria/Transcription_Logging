"""Reconcile old derived files and vector points while application writers are stopped."""

import re
import shutil
import stat
from datetime import timedelta
from os import stat_result
from pathlib import Path
from uuid import UUID

from sqlalchemy import or_, select, update

from app.application.jobs import ACTIVE_STATUSES, JobQueue, writer_transaction
from app.db.base import utc_now
from app.db.models import Job, Meeting, MeetingRevision
from app.rag.qdrant import QdrantIndex
from app.storage.files import FileStorage

_UUID_TEXT = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"
_UUID = re.compile(_UUID_TEXT)
_UPLOAD = re.compile(rf"\.{_UUID_TEXT}\.upload")
_STAGING = re.compile(rf"\.{_UUID_TEXT}\.{_UUID_TEXT}\.staging")


def prune_derived(
    queue: JobQueue, storage: FileStorage, qdrant: QdrantIndex, *, apply: bool
) -> int:
    """Prune inactive snapshots, work files and interrupted staging older than two days."""
    cutoff = utc_now() - timedelta(days=2)
    with queue.factory() as session:
        meetings = list(session.scalars(select(Meeting)))
        protected = {
            identifier
            for meeting in meetings
            for identifier in (meeting.draft_revision_id, meeting.published_revision_id)
            if identifier
        }
        protected.update(
            item
            for item in session.scalars(
                select(Job.target_revision_id).where(
                    Job.status.in_(ACTIVE_STATUSES),
                    Job.target_revision_id.is_not(None),
                )
            )
            if item is not None
        )
        protected.update(
            item
            for item in session.scalars(
                select(Job.lease_token).where(
                    Job.status.in_(ACTIVE_STATUSES),
                    Job.lease_token.is_not(None),
                )
            )
            if item is not None
        )
        stale = [
            (revision.meeting_id, revision.id)
            for revision in session.scalars(
                select(MeetingRevision).where(MeetingRevision.updated_at < cutoff)
            )
            if revision.id not in protected
        ]
    candidates = set(stale)
    work: set[tuple[UUID, UUID]] = set()
    root = storage.root / "meetings"
    interrupted: list[tuple[Path, bool]] = []
    if _is_real_directory(storage.root) and _is_real_directory(root):
        for meeting_folder in _uuid_folders(root):
            meeting_id = UUID(meeting_folder.name)
            for kind, selected in (("revisions", candidates), ("work", work)):
                for folder in _uuid_folders(meeting_folder / kind):
                    identifier = UUID(folder.name)
                    if identifier not in protected and folder.stat().st_mtime < cutoff.timestamp():
                        selected.add((meeting_id, identifier))
            for kind, pattern, directory in (
                ("audio", _UPLOAD, False),
                ("revisions", _STAGING, True),
            ):
                parent = meeting_folder / kind
                if not _is_real_directory(parent):
                    continue
                for entry in parent.iterdir():
                    if not pattern.fullmatch(entry.name):
                        continue
                    info = entry.lstat()
                    kind_matches = stat.S_ISDIR if directory else stat.S_ISREG
                    # These generated names are never active pointers or original recordings.
                    if (
                        kind_matches(info.st_mode)
                        and not _is_reparse_point(info)
                        and info.st_mtime < cutoff.timestamp()
                    ):
                        interrupted.append((entry, directory))
    count = len(candidates) + len(work) + len(interrupted)
    if not apply:
        return count
    for meeting_id, revision_id in candidates:
        with writer_transaction(queue.factory) as session:
            active = session.scalar(
                select(Meeting.id)
                .where(
                    or_(
                        Meeting.draft_revision_id == revision_id,
                        Meeting.published_revision_id == revision_id,
                    )
                )
                .limit(1)
            )
            queued = session.scalar(
                select(Job.id)
                .where(
                    Job.target_revision_id == revision_id,
                    Job.status.in_(ACTIVE_STATUSES),
                )
                .limit(1)
            )
            if active or queued:
                continue
            revision = session.get(MeetingRevision, revision_id)
            if revision is not None and revision.meeting_id == meeting_id:
                session.execute(
                    update(Job)
                    .where(Job.target_revision_id == revision_id)
                    .values(target_revision_id=None)
                )
                session.delete(revision)
        qdrant.delete("revision_id", revision_id)
        storage.remove_revision(meeting_id, revision_id)
    for meeting_id, work_id in work:
        storage.remove_work(meeting_id, work_id)
    for entry, directory in interrupted:
        if directory:
            shutil.rmtree(entry)
        else:
            entry.unlink(missing_ok=True)
    return count


def _uuid_folders(root: Path) -> list[Path]:
    if not _is_real_directory(root):
        return []
    return [
        path for path in root.iterdir() if _UUID.fullmatch(path.name) and _is_real_directory(path)
    ]


def _is_real_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _is_reparse_point(info)


def _is_reparse_point(info: stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
