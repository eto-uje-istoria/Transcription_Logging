"""Initialize the SQLite schema and manage the single administrator."""

from argparse import ArgumentParser

from app.core.config import Settings
from app.core.security import AdminAuth
from app.db.session import sessions, sqlite_engine, upgrade_database


def main() -> None:
    """Run the one-time schema/admin init or rotate ADMIN_PASSWORD."""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "rotate-password"])
    args = parser.parse_args()
    settings = Settings()
    settings.validate_api_secrets()
    engine = sqlite_engine(settings)
    try:
        if args.command == "init":
            upgrade_database(engine)
            AdminAuth(settings, sessions(engine)).bootstrap()
        else:
            AdminAuth(settings, sessions(engine)).rotate_password()
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
