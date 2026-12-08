"""Handle Polza chat JSON and allow one bounded schema repair."""

from __future__ import annotations

import logging
from typing import Any, TypeVar

from openai import APIError, OpenAI
from pydantic import BaseModel, ValidationError

from app.core.config import Settings
from app.core.exceptions import PipelineError
from app.core.polza import provider_error
from app.core.text import extract_json_object

logger = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)


class PolzaLLM:
    """Request structured model output without leaking raw provider messages."""

    def __init__(self, settings: Settings, client: OpenAI):
        """Bind the chat adapter to the worker's shared Polza client."""
        self.settings = settings
        self.client = client

    def json_call(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.1,
    ) -> dict[str, Any]:
        """Return a JSON object or a safe error for the owning job."""
        try:
            logger.info(
                "Provider call", extra={"provider": "polza", "operation": "chat", "count": 1}
            )
            response = self.client.chat.completions.create(
                model=self.settings.llm_model,
                temperature=temperature,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            )
        except APIError as exc:
            raise provider_error(exc) from exc
        if not response.choices or response.choices[0].finish_reason in {
            "length",
            "content_filter",
        }:
            raise InvalidModelOutput("Polza returned no complete JSON response")
        content = response.choices[0].message.content or ""
        try:
            return extract_json_object(content)
        except ValueError as exc:
            raise InvalidModelOutput("Polza response did not contain valid JSON") from exc


class InvalidModelOutput(PipelineError):
    """The provider response failed structured document validation."""


def validated_json(llm: PolzaLLM, model: type[T], system: str, prompt: str, *, error: str) -> T:
    """Validate model output, making one repair request if the schema fails.

    Network, authorization, and rate-limit errors are handled by the job queue.
    Never include the rejected response or untrusted validation details in the repair.
    """
    for attempt in range(2):
        instruction = (
            "\nВерни JSON строго по указанной схеме, без дополнительных ключей." if attempt else ""
        )
        try:
            return model.model_validate(llm.json_call(system, prompt + instruction, temperature=0))
        except (InvalidModelOutput, ValidationError) as exc:
            if attempt:
                raise InvalidModelOutput(error) from exc
            logger.warning("Retrying invalid structured model output")
    raise AssertionError("Unreachable structured output retry state")
