"""SQLite connection lifecycle and migrations shared by the API and worker."""

from pathlib import Path

from alembic.config import Config
from sqlalchemy import URL, Engine, create_engine, event, make_url
from sqlalchemy.orm import Session, sessionmaker

from alembic import command
from app.core.config import PROJECT_ROOT, Settings


def sqlite_engine(settings: Settings) -> Engine:
    """Open the configured local database with foreign keys, WAL and lock timeout."""
    url = (
        make_url(settings.database_url)
        if settings.database_url
        else URL.create("sqlite", database=str(settings.data_dir / "database" / "app.db"))
    )
    if url.drivername != "sqlite" or not url.database or url.database == ":memory:" or url.query:
        raise ValueError("DATABASE_URL must point to a local SQLite file")
    Path(url.database).parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(url)

    @event.listens_for(engine, "connect")
    def configure_sqlite(connection, _record) -> None:
        cursor = connection.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout={settings.sqlite_busy_timeout_ms:d}")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.fetchone()
        finally:
            cursor.close()

    return engine


def sessions(engine: Engine) -> sessionmaker[Session]:
    """Return a factory for short, caller-owned transactions."""
    return sessionmaker(engine, expire_on_commit=False)


def upgrade_database(engine: Engine) -> None:
    """Upgrade schema once from the init command before the service starts."""
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    with engine.connect() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
