"""Verify Alembic and the SQLite constraints used by API and worker processes."""

from datetime import date, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from alembic import command
from app.core.config import PROJECT_ROOT, Settings
from app.db.models import Job, JobStatus, JobType, Meeting, MeetingRevision
from app.db.session import sessions, sqlite_engine, upgrade_database


def test_migration_persists_active_revisions_and_rejects_foreign_owner(tmp_path: Path) -> None:
    """Restart from disk and reject dangling or cross-meeting snapshot pointers."""
    settings = Settings(_env_file=None, data_dir=tmp_path)
    engine = sqlite_engine(settings)
    upgrade_database(engine)
    upgrade_database(engine)
    factory = sessions(engine)

    def meeting() -> Meeting:
        return Meeting(original_filename="test.wav", audio_path="test.wav", audio_sha256="0" * 64)

    with factory.begin() as session:
        first, second = meeting(), meeting()
        session.add_all([first, second])
        session.flush()
        revision = MeetingRevision(
            meeting_id=first.id,
            revision=1,
            title="Проверка",
            title_normalized="проверка",
            recorded_at=date(2026, 12, 8),
        )
        session.add(revision)
        session.flush()
        first.draft_revision_id = revision.id
        job = Job(
            meeting_id=first.id,
            target_revision_id=revision.id,
            type=JobType.PROCESS_MEETING,
            max_attempts=3,
            dedup_key="test-key",
        )
        session.add(job)
    engine.dispose()

    engine = sqlite_engine(settings)
    factory = sessions(engine)
    with factory() as session:
        assert session.scalar(text("PRAGMA journal_mode")) == "wal"
        assert session.scalar(text("PRAGMA foreign_keys")) == 1
        assert session.scalar(text("PRAGMA busy_timeout")) == 5000
        persisted = session.get(Meeting, first.id)
        assert persisted and persisted.draft_revision_id == revision.id
        assert persisted.created_at.tzinfo == timezone.utc
        persisted_job = session.get(Job, job.id)
        assert persisted_job and persisted_job.status == JobStatus.QUEUED

    with pytest.raises(IntegrityError), factory.begin() as session:
        other = session.get(Meeting, second.id)
        assert other
        other.published_revision_id = revision.id

    with pytest.raises(IntegrityError), factory.begin() as session:
        session.add(
            Job(
                meeting_id=first.id,
                target_revision_id=revision.id,
                type=JobType.PROCESS_MEETING,
                max_attempts=3,
                dedup_key="test-key",
            )
        )

    with pytest.raises(IntegrityError), factory.begin() as session:
        session.add(
            MeetingRevision(
                meeting_id=uuid4(),
                revision=1,
                title="Missing owner",
                title_normalized="missing owner",
                recorded_at=date(2026, 12, 8),
            )
        )
    engine.dispose()


def test_empty_migration_round_trip(tmp_path: Path) -> None:
    """Check that the empty initial schema upgrades, downgrades, and upgrades again."""
    engine = sqlite_engine(Settings(_env_file=None, data_dir=tmp_path))
    upgrade_database(engine)
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.check(config)
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "base")
    upgrade_database(engine)
    engine.dispose()
