"""Operator commands for recovery, explicit rebuilds and local data maintenance."""

from argparse import ArgumentParser
from datetime import date
from pathlib import Path

import httpx
from sqlalchemy import func, select

from app.application.jobs import JobQueue, writer_transaction
from app.application.legacy_import import import_legacy
from app.application.retention import prune_derived
from app.core.config import Settings
from app.db.models import Job, JobStatus, JobType, Meeting, MeetingRevision
from app.db.session import sessions, sqlite_engine
from app.rag.qdrant import QdrantIndex
from app.storage.backup import create_backup, restore_backup
from app.storage.files import FileStorage


def main() -> None:
    """Run a local operation without exposing maintenance actions through HTTP."""
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    backup = commands.add_parser("backup", help="Back up a stopped service into a fresh directory")
    backup.add_argument("destination", type=Path)
    restore = commands.add_parser("restore", help="Restore into a new, empty data root")
    restore.add_argument("source", type=Path)
    restore.add_argument("destination", type=Path)
    rebuild = commands.add_parser("rebuild-index", help="Queue a complete index and link rebuild")
    rebuild.add_argument("--confirm", action="store_true", required=True)
    legacy = commands.add_parser(
        "import-legacy", help="Import a complete historical meeting as a draft"
    )
    legacy.add_argument("source", type=Path)
    legacy.add_argument("--title", required=True)
    legacy.add_argument("--recorded-at", type=date.fromisoformat, required=True)
    legacy.add_argument("--confirm", action="store_true", help="Persist after a default dry run")
    prune = commands.add_parser(
        "prune", help="Check or remove old derived state with both writers stopped"
    )
    prune.add_argument(
        "--apply", action="store_true", help="Remove inactive derived state after a dry run"
    )
    commands.add_parser("status", help="Print queue counters and database readiness")
    args = parser.parse_args()
    if args.command == "restore":
        restore_backup(args.source, args.destination)
        return
    settings = Settings()
    engine = sqlite_engine(settings)
    try:
        if args.command == "backup":
            create_backup(engine, settings.data_dir, args.destination)
        elif args.command == "rebuild-index":
            factory = sessions(engine)
            with writer_transaction(factory) as session:
                job = JobQueue(factory, settings).enqueue(
                    session,
                    JobType.REBUILD_INDEX,
                    None,
                    None,
                    respect_limit=False,
                )
                print(job.id)
        elif args.command == "import-legacy":
            storage = FileStorage(settings)
            identifier = import_legacy(
                args.source,
                args.title,
                args.recorded_at,
                storage,
                JobQueue(sessions(engine), settings),
                dry_run=not args.confirm,
            )
            print(f"{'Imported draft' if args.confirm else 'Dry run passed'}: {identifier}")
        elif args.command == "prune":
            with httpx.Client(base_url=settings.qdrant_url, timeout=30, trust_env=False) as http:
                count = prune_derived(
                    JobQueue(sessions(engine), settings),
                    FileStorage(settings),
                    QdrantIndex(settings, http),
                    apply=args.apply,
                )
                print(f"Derived entries {'processed' if args.apply else 'eligible'}: {count}")
        else:
            with sessions(engine)() as session:
                rows = session.execute(select(Job.status, func.count()).group_by(Job.status))
                counts = {status: count for status, count in rows}
                for status in JobStatus:
                    print(f"{status}: {counts.get(status, 0)}")
                meetings = session.scalar(
                    select(func.count()).select_from(Meeting).where(Meeting.deleted_at.is_(None))
                )
                revisions = session.scalar(select(func.count()).select_from(MeetingRevision))
                print(f"meetings: {meetings}\nrevisions: {revisions}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
