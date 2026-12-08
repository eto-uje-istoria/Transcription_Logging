"""Run the single SQLite worker with graceful process signals."""

import logging
import signal
from threading import Event, Thread
from time import perf_counter

import httpx

from app.core.config import Settings
from app.core.logging import setup_logging
from app.core.polza import create_polza_client
from app.db.session import sessions, sqlite_engine
from app.worker.health import heartbeat_path, pulse

logger = logging.getLogger("app.worker")


def main() -> None:
    """Validate worker settings, then poll SQLite until SIGINT or SIGTERM."""
    settings = Settings()
    settings.validate_worker_secrets()
    setup_logging("worker", settings.log_level)
    from app.application.jobs import JobQueue
    from app.application.pipeline import MeetingTranscriptionPipeline
    from app.llm.client import PolzaLLM
    from app.rag.embeddings import EmbeddingClient
    from app.rag.index import RevisionIndex
    from app.rag.linker import ReferenceLinker
    from app.rag.qdrant import QdrantIndex
    from app.storage.files import FileStorage
    from app.worker.runner import Worker

    stopping = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda _signum, _frame: stopping.set())
    engine = sqlite_engine(settings)
    marker = heartbeat_path(settings)
    marker.unlink(missing_ok=True)
    heartbeat = None
    try:
        with (
            create_polza_client(settings) as client,
            httpx.Client(base_url=settings.qdrant_url, timeout=30, trust_env=False) as qdrant,
        ):
            factory = sessions(engine)
            index = RevisionIndex(
                settings, factory, EmbeddingClient(settings, client), QdrantIndex(settings, qdrant)
            )
            linker = ReferenceLinker(settings, index, PolzaLLM(settings, client))
            pipeline = MeetingTranscriptionPipeline(settings, client)
            if settings.worker_prefetch_model:
                started = perf_counter()
                try:
                    pipeline.diarizer.prefetch()
                except Exception:
                    logger.exception(
                        "Could not load Community-1. Verify model access and local dependencies"
                    )
                    raise SystemExit(1) from None
                logger.info(
                    "Diarization model loaded", extra={"duration_seconds": perf_counter() - started}
                )
            heartbeat = Thread(
                target=pulse, args=(settings, stopping), daemon=True, name="worker-readiness"
            )
            heartbeat.start()
            Worker(JobQueue(factory, settings), FileStorage(settings), pipeline, index, linker).run(
                stopping
            )
    finally:
        stopping.set()
        if heartbeat:
            heartbeat.join()
        marker.unlink(missing_ok=True)
        engine.dispose()


if __name__ == "__main__":
    main()
