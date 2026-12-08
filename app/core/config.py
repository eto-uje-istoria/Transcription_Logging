"""Validated environment configuration shared by the API and worker."""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    """Static service configuration loaded from environment variables/.env."""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        hide_input_in_errors=True,
    )

    service_name: str = "meeting-transcription-service"
    service_version: str = "1.0.0"

    hf_token: SecretStr = SecretStr("")
    polza_api_key: SecretStr = SecretStr("")
    polza_base_url: str = "https://polza.ai/api/v1"
    polza_timeout_seconds: float = Field(300, gt=0, le=600)
    polza_connect_timeout_seconds: float = Field(10, gt=0, le=60)

    stt_model: str = "openai/whisper-1"
    llm_model: str = "qwen/qwen3.8-27b"
    diarization_model: str = "pyannote/speaker-diarization-community-1"
    diarization_device: Literal["cpu"] = "cpu"

    embedding_model: str = "openai/text-embedding-3-large"
    embedding_batch_size: int = Field(32, ge=1, le=256)
    embedding_max_input_tokens: int = Field(4096, ge=128, le=8191)
    qdrant_url: str = "http://qdrant:6333"
    qdrant_collection: str = Field("meeting_chunks", pattern=r"^[a-zA-Z0-9_-]+$")
    rag_top_k: int = Field(12, ge=1, le=100)
    rag_score_threshold: float = Field(0.65, ge=-1, le=1)
    rag_max_references_per_mention: int = Field(3, ge=1, le=20)

    stt_chunk_seconds: float = Field(default=170.0, ge=30.0, lt=180.0)
    chunk_boundary_search_seconds: float = Field(default=10.0, ge=0.5, le=30.0)
    chunk_energy_frame_seconds: float = Field(default=0.25, ge=0.05, le=2.0)

    max_same_speaker_gap: float = Field(default=1.0, ge=0.0, le=5.0)
    micro_turn_max_seconds: float = Field(default=0.65, ge=0.0, le=3.0)
    llm_context_chars: int = Field(default=45_000, ge=5_000, le=200_000)

    data_dir: Path = PROJECT_ROOT / "data"
    database_url: str | None = None
    sqlite_busy_timeout_ms: int = Field(5000, ge=100, le=60_000)
    ffmpeg_path: str = ""
    ffprobe_path: str = "ffprobe"
    media_timeout_seconds: int = Field(1200, ge=1, le=7200)
    max_audio_duration_seconds: int = Field(14_400, ge=1, le=86_400)
    max_upload_size_mb: int = Field(default=1024, ge=1, le=20_000)

    admin_username: str = Field("admin", pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    admin_password: SecretStr = SecretStr("")
    jwt_secret: SecretStr = SecretStr("")
    jwt_ttl_minutes: int = Field(60, ge=1, le=1440)
    cors_allowed_origins: list[str] = Field(default_factory=list)
    public_base_url: str = ""
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    pdf_font_regular: Path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    pdf_font_bold: Path = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")

    worker_poll_seconds: float = Field(2, gt=0, le=60)
    worker_prefetch_model: bool = False
    worker_lease_seconds: int = Field(120, ge=5, le=3600)
    worker_heartbeat_seconds: float = Field(15, gt=0, le=300)
    job_max_attempts: int = Field(3, ge=1, le=10)
    max_pending_jobs: int = Field(100, ge=1, le=10_000)

    @field_validator("stt_model", "llm_model", "embedding_model", "diarization_model")
    @classmethod
    def validate_model_id(cls, value: str) -> str:
        """Require a nonempty provider model identifier."""
        if not value.strip() or any(char.isspace() for char in value):
            raise ValueError("model identifiers must be nonempty and contain no spaces")
        return value

    @field_validator("polza_base_url", "qdrant_url", "public_base_url")
    @classmethod
    def validate_http_url(cls, value: str) -> str:
        """Allow HTTP service URLs without embedded credentials or query parameters."""
        return _http_url(value.rstrip("/")) if value else value

    @field_validator("cors_allowed_origins")
    @classmethod
    def validate_origins(cls, origins: list[str]) -> list[str]:
        """Require explicit HTTP origins that browsers can send."""
        result = []
        for origin in origins:
            cleaned = _http_url(origin.rstrip("/"))
            if urlsplit(cleaned).path:
                raise ValueError("CORS origins cannot contain paths")
            result.append(cleaned)
        return list(dict.fromkeys(result))

    @model_validator(mode="after")
    def validate_intervals(self) -> Settings:
        """Keep heartbeat and provider connect budgets below their deadlines."""
        if self.worker_heartbeat_seconds * 2 >= self.worker_lease_seconds:
            raise ValueError("WORKER_LEASE_SECONDS must exceed twice WORKER_HEARTBEAT_SECONDS")
        if self.polza_connect_timeout_seconds > self.polza_timeout_seconds:
            raise ValueError("POLZA_CONNECT_TIMEOUT_SECONDS exceeds POLZA_TIMEOUT_SECONDS")
        if not self.polza_base_url or not self.qdrant_url:
            raise ValueError("provider and Qdrant URLs are required")
        return self

    def validate_worker_secrets(self) -> None:
        """Fail before worker startup or legacy processing when keys are missing."""
        missing: list[str] = []
        if not self.hf_token.get_secret_value().strip():
            missing.append("HF_TOKEN")
        if not self.polza_api_key.get_secret_value().strip():
            missing.append("POLZA_API_KEY")
        if missing:
            joined = ", ".join(missing)
            raise RuntimeError(f"Missing required environment variables: {joined}")

    def validate_api_secrets(self) -> None:
        """Require a non-placeholder signing key independently of ML credentials."""
        secret = self.jwt_secret.get_secret_value()
        if len(secret.encode()) < 32 or len(set(secret)) < 12:
            raise RuntimeError("JWT_SECRET must be a high-entropy secret of at least 32 bytes")


def _http_url(value: str) -> str:
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.query
        or parts.fragment
        or any(char.isspace() for char in value)
    ):
        raise ValueError("expected an HTTP(S) URL without credentials, query, or fragment")
    # Accessing port also rejects malformed authorities.
    _ = parts.port
    return value
