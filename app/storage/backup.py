"""Back up SQLite and immutable meeting files and restore into a fresh root."""

import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from sqlalchemy import Engine


def create_backup(engine: Engine, data_dir: Path, destination: Path) -> None:
    """Create a new backup with the API and worker stopped by the operator."""
    data_dir, destination = data_dir.resolve(), destination.resolve()
    if destination.exists() or destination.is_relative_to(data_dir):
        raise ValueError("Backup destination must be a new directory outside the data root")
    pending = _staging(destination)
    try:
        db_target = pending / "database" / "app.db"
        db_target.parent.mkdir()
        pooled = engine.raw_connection()
        try:
            source_db = pooled.driver_connection
            if not isinstance(source_db, sqlite3.Connection):
                raise ValueError("Backup requires a native SQLite connection")
            with closing(sqlite3.connect(db_target)) as target:
                source_db.backup(target)
        finally:
            pooled.close()
        if (data_dir / "meetings").is_dir():
            _copy_meetings(data_dir / "meetings", pending / "meetings")
        _verify_database(db_target)
        (pending / "backup-version").write_text("1\n", encoding="ascii")
        pending.rename(destination)
    finally:
        if pending.exists():
            shutil.rmtree(pending)


def restore_backup(source: Path, destination: Path) -> None:
    """Restore a verified backup into a new directory, without modifying an existing volume."""
    source, destination = source.resolve(), destination.resolve()
    if destination.exists() or destination.is_relative_to(source):
        raise ValueError("Restore destination must be a new directory outside the backup")
    if (source / "backup-version").read_text(encoding="ascii").strip() != "1":
        raise ValueError("Unsupported backup version")
    original = source / "database" / "app.db"
    _require_node(source / "database", directory=True)
    _verify_database(original)
    pending = _staging(destination)
    try:
        database = pending / "database"
        database.mkdir()
        shutil.copy2(original, database / "app.db")
        if (source / "meetings").is_dir():
            _copy_meetings(source / "meetings", pending / "meetings")
        _verify_database(database / "app.db")
        pending.rename(destination)
    finally:
        if pending.exists():
            shutil.rmtree(pending)


def _staging(destination: Path) -> Path:
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    pending = parent / f".{destination.name}.{uuid4().hex}.staging"
    pending.mkdir()
    return pending


def _verify_database(path: Path) -> None:
    _require_node(path, directory=False)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
        if database.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("SQLite backup integrity check failed")
        if database.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("SQLite backup contains invalid foreign keys")
        if database.execute("SELECT version_num FROM alembic_version").fetchone() is None:
            raise ValueError("SQLite backup is missing its migration version")


def _copy_meetings(source: Path, destination: Path) -> None:
    _require_node(source, directory=True)
    destination.mkdir()
    for meeting in source.iterdir():
        _require_node(meeting, directory=True)
        target = destination / meeting.name
        target.mkdir()
        for folder in ("audio", "revisions"):
            candidate = meeting / folder
            if candidate.exists() or candidate.is_symlink():
                _copy_tree(candidate, target / folder)


def _copy_tree(source: Path, destination: Path) -> None:
    _require_node(source, directory=True)
    destination.mkdir()
    for item in source.iterdir():
        if item.name.startswith(".") or item.name == "exports":
            continue
        target = destination / item.name
        if item.is_dir():
            _copy_tree(item, target)
        else:
            _require_node(item, directory=False)
            shutil.copy2(item, target)


def _require_node(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    predicate = stat.S_ISDIR if directory else stat.S_ISREG
    if not predicate(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("Backup paths must contain only regular files and directories")
