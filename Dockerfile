# syntax=docker/dockerfile:1
FROM python:3.11-slim-bookworm AS runtime

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HF_HOME=/model-cache HF_HUB_DISABLE_TELEMETRY=1 PYANNOTE_METRICS_ENABLED=0 \
    DATA_DIR=/data TMPDIR=/data/tmp
WORKDIR /srv/meetings

# System FFmpeg also supplies the shared audio libraries needed by TorchCodec.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg libsndfile1 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --user-group --home-dir /data --shell /usr/sbin/nologin meetings \
    && install -d -o meetings -g meetings /data /data/database /data/tmp /model-cache

# Install CPU wheels from the dedicated index first; the remaining dependencies use PyPI.
COPY requirements.txt requirements-worker.txt requirements-worker-cpu.txt ./
RUN python -m pip install --no-cache-dir -r requirements-worker-cpu.txt \
    && python -m pip install --no-cache-dir -r requirements.txt -r requirements-worker.txt \
    && python -m pip check

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
USER meetings
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM runtime AS test
USER root
COPY requirements-dev.txt pytest.ini pyproject.toml ./
RUN python -m pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
USER meetings
CMD ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]

FROM runtime AS local
