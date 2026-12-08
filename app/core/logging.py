"""Structured, bounded operational logging without request or provider contents."""

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from traceback import extract_tb

_FIELDS = (
    "request_id",
    "meeting_id",
    "job_id",
    "attempt",
    "stage",
    "duration_seconds",
    "error_code",
    "method",
    "route",
    "status_code",
    "provider",
    "operation",
    "count",
    "backlog",
)


class EventFormatter(logging.Formatter):
    """Emit a single JSON record with explicitly admitted contextual fields."""

    def __init__(self, service: str):
        """Bind the component name for each log line."""
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        """Log event metadata and safe traceback locations, excluding exception values."""
        output: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service,
            "logger": record.name,
            "event": record.getMessage() if record.name.startswith("app.") else "Runtime event",
        }
        output.update({name: getattr(record, name) for name in _FIELDS if hasattr(record, name)})
        if record.exc_info and record.exc_info[2]:
            output["exception_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            output["stack"] = [
                f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                for frame in extract_tb(record.exc_info[2])[-10:]
            ]
        return json.dumps(output, ensure_ascii=False, default=str)


def setup_logging(service: str, level: str) -> None:
    """Configure application loggers without enabling third-party HTTP debugging."""
    handler = logging.StreamHandler()
    handler.setFormatter(EventFormatter(service))
    logger = logging.getLogger("app")
    logger.handlers[:] = [handler]
    logger.propagate = False
    logger.setLevel(level)
    for name in ("openai", "httpx", "httpcore", "huggingface_hub"):
        external = logging.getLogger(name)
        external.handlers[:] = [handler]
        external.propagate = False
        external.setLevel(logging.WARNING)
