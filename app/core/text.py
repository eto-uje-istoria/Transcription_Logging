"""Text normalization and external SDK conversion used by the ML adapters."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import Any

PUNCTUATION = {".", ",", "!", "?", ":", ";", "%", ")", "]", "}", "…"}
OPENING_PUNCTUATION = {"(", "[", "{", "«", '"'}


def normalize_for_search(text: str) -> str:
    """Normalize Unicode for search and deduplication while retaining display text separately."""
    return unicodedata.normalize("NFKC", text).casefold().strip()


def append_token(current: str, token: str) -> str:
    """Append a word or punctuation without introducing spurious spaces."""
    token = token.strip()
    if not token:
        return current
    if not current:
        return token
    if token in PUNCTUATION:
        return current + token
    if current[-1] in OPENING_PUNCTUATION:
        return current + token
    return f"{current} {token}"


def cleanup_text(text: str) -> str:
    """Normalize spaces in a concatenated transcript turn."""
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([,.!?;:%)])", r"\1", text)
    text = re.sub(r"([\[(«])\s+", r"\1", text)
    return text.strip()


def overlap_duration(
    start_a: float,
    end_a: float,
    start_b: float,
    end_b: float,
) -> float:
    """Return the common time in seconds between two intervals."""
    return max(0.0, min(end_a, end_b) - max(start_a, start_b))


def response_to_dict(response: Any) -> dict[str, Any]:
    """Accept an SDK model or decoded object at the provider boundary."""
    if hasattr(response, "model_dump"):
        return response.model_dump(exclude_none=False)
    if isinstance(response, dict):
        return response
    raise TypeError(f"Unsupported response type: {type(response)}")


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract an object even if the provider added one Markdown fence."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, flags=re.I)
        stripped = re.sub(r"\s*```$", "", stripped)

    try:
        data = json.loads(stripped)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start >= 0 and end > start:
        data = json.loads(stripped[start : end + 1])
        if isinstance(data, dict):
            return data

    raise ValueError("LLM response does not contain a valid JSON object")
