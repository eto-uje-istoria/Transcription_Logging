"""Use the application's SQLite configuration for online schema migrations."""

from alembic import context
from app.core.config import Settings
from app.db.models import Base
from app.db.session import sqlite_engine


def migrate(connection) -> None:
    """Run migrations on the one init connection with SQLite batch rendering."""
    context.configure(connection=connection, target_metadata=Base.metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    raise RuntimeError("SQLite migrations require an online connection")

connection = context.config.attributes.get("connection")
if connection is not None:
    migrate(connection)
else:
    engine = sqlite_engine(Settings())
    try:
        with engine.connect() as connection:
            migrate(connection)
    finally:
        engine.dispose()
