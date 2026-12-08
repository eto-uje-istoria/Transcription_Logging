"""Shared configuration for Polza's OpenAI-compatible SDK."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx
from openai import APIConnectionError, APIError, APIStatusError, OpenAI

from app.core.config import Settings
from app.core.exceptions import PipelineError, RetryableError


def create_polza_client(settings: Settings) -> OpenAI:
    """Create a worker-owned HTTP client with bounded timeouts.

    The worker owns retry decisions so SDK and persistent retries do not multiply.
    Callers close this client when the pipeline or worker terminates.
    """
    return OpenAI(
        api_key=settings.polza_api_key.get_secret_value(),
        base_url=settings.polza_base_url,
        timeout=httpx.Timeout(
            settings.polza_timeout_seconds, connect=settings.polza_connect_timeout_seconds
        ),
        max_retries=0,
    )


def provider_error(exc: APIError) -> PipelineError:
    """Map SDK failures to safe permanent or retryable worker errors."""
    if isinstance(exc, APIConnectionError):
        return RetryableError("Polza connection or request timed out")
    if isinstance(exc, APIStatusError) and exc.status_code in {408, 429, 500, 502, 503, 504}:
        retry_after = exc.response.headers.get("Retry-After")
        delay = 0.0
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    date = parsedate_to_datetime(retry_after)
                    if date.tzinfo:
                        delay = (date - datetime.now(timezone.utc)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    delay = 0.0
        return RetryableError("Polza temporarily rejected the request", retry_after=delay)
    if isinstance(exc, APIStatusError) and exc.status_code in {401, 403}:
        return PipelineError("Polza credentials or model permissions were rejected")
    return PipelineError("Polza rejected the configured operation")
