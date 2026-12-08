"""Verify process boundaries and validation of service settings."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.core.polza import create_polza_client


def test_process_secrets_are_independent() -> None:
    """API credentials do not require ML tokens, and vice versa."""
    settings = Settings(
        _env_file=None, jwt_secret="test-ABC345-sensitive-891-secret-zzzz", polza_api_key="test-key"
    )
    settings.validate_api_secrets()
    with pytest.raises(RuntimeError, match="HF_TOKEN"):
        settings.validate_worker_secrets()
    assert "test-key" not in repr(settings)
    with create_polza_client(settings) as client:
        assert client.max_retries == 0
        assert client.timeout.connect == 10


@pytest.mark.parametrize(
    "values",
    [
        {"diarization_device": "cuda"},
        {"cors_allowed_origins": ["*"]},
        {"cors_allowed_origins": ["https://service.test/path"]},
        {"worker_lease_seconds": 30},
        {"polza_timeout_seconds": 1},
    ],
)
def test_unsafe_defaults_and_limits_are_rejected(values: dict) -> None:
    """Detect invalid deployment settings at process startup."""
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)
