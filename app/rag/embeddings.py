"""Batch and validate vector responses from the configured Polza embedding model."""

import logging
import math
from collections.abc import Iterable, Iterator
from itertools import islice
from typing import TypeVar

from openai import APIError, OpenAI

from app.core.config import Settings
from app.core.exceptions import PipelineError
from app.core.polza import provider_error

T = TypeVar("T")
logger = logging.getLogger(__name__)


def batches(values: Iterable[T], size: int) -> Iterator[list[T]]:
    """Partition an iterable into positive, bounded batches."""
    iterator = iter(values)
    while batch := list(islice(iterator, size)):
        yield batch


class EmbeddingClient:
    """Embed exact inputs, preserving their order and one vector dimension."""

    def __init__(self, settings: Settings, client: OpenAI):
        """Bind the worker's shared Polza client and configured model budgets."""
        self.settings = settings
        self.client = client

    def encode(self, texts: list[str], dimension: int | None = None) -> list[list[float]]:
        """Validate shape, model, indexes and numerical values for every response."""
        result: list[list[float]] = []
        model = self.settings.embedding_model
        for batch in batches(texts, self.settings.embedding_batch_size):
            # UTF-8 bytes conservatively bound token count for the configured OpenAI model.
            if any(
                not item.strip() or len(item.encode()) > self.settings.embedding_max_input_tokens
                for item in batch
            ):
                raise PipelineError("Invalid input size for the configured embedding model")
            try:
                logger.info(
                    "Provider batch",
                    extra={"provider": "polza", "operation": "embeddings", "count": len(batch)},
                )
                response = self.client.embeddings.create(
                    model=model, input=batch, encoding_format="float"
                )
            except APIError as exc:
                raise provider_error(exc) from exc
            reported_model = response.model
            if reported_model not in {model, model.rsplit("/", 1)[-1]} or len(response.data) != len(
                batch
            ):
                raise PipelineError("Polza returned inconsistent embedding metadata")
            by_index = {}
            for item in response.data:
                if (
                    type(item.index) is not int
                    or item.index in by_index
                    or not 0 <= item.index < len(batch)
                ):
                    raise PipelineError("Polza returned invalid embedding indexes")
                vector = item.embedding
                if not valid_vector(vector, dimension):
                    raise PipelineError(
                        "Polza returned an invalid embedding or incompatible dimension"
                    )
                dimension = len(vector)
                by_index[item.index] = vector
            result.extend(by_index[index] for index in range(len(batch)))
        return result


def valid_vector(value: object, dimension: int | None) -> bool:
    """Accept only usable finite vectors in the configured embedding space."""
    return (
        isinstance(value, list)
        and bool(value)
        and (dimension is None or dimension == len(value))
        and all(type(item) in (float, int) and math.isfinite(item) for item in value)
        and any(value)
    )
