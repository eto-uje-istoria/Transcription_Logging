"""Provide a deployment-readable worker heartbeat after optional model prefetch."""

from pathlib import Path
from threading import Event
from time import time

from app.core.config import Settings


def heartbeat_path(settings: Settings) -> Path:
    """Return the private worker readiness marker path."""
    return settings.data_dir / "worker.ready"


def pulse(settings: Settings, stopping: Event) -> None:
    """Touch the heartbeat while the worker is up, including during model calls."""
    path = heartbeat_path(settings)
    while not stopping.is_set():
        path.touch()
        stopping.wait(5)


def main() -> None:
    """Exit successfully only if a recently ready worker is still alive."""
    try:
        recent = time() - heartbeat_path(Settings()).stat().st_mtime < 30
    except OSError:
        recent = False
    raise SystemExit(0 if recent else 1)


if __name__ == "__main__":
    main()
