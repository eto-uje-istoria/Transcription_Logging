"""Bound context while preserving every source character and verified anchors."""

import json
import re
from collections.abc import Iterator, Sequence

from app.domain.documents import Turn


def text_spans(text: str, limit: int) -> Iterator[tuple[int, int]]:
    """Split text by nearby sentence, word, or hard boundaries without dropping text."""
    if limit < 1:
        raise ValueError("Text limit must be positive")
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text):
            window_start = start + (end - start) // 2
            candidates = list(re.finditer(r"[.!?…]\s|\n\s*\n", text[window_start:end]))
            if not candidates:
                candidates = list(re.finditer(r"\s", text[window_start:end]))
            if candidates:
                end = window_start + candidates[-1].end()
        yield start, end
        start = end


def transcript_blocks(turns: Sequence[Turn], budget: int) -> list[str]:
    """Encode chronological turn fragments with one overlapping item when it fits."""
    blocks: list[str] = []
    current: list[str] = []
    used = 2
    for turn in turns:
        # A JSON escape can use six characters. Reserve space for anchors and field names.
        max_characters = max(1, (budget - 1024) // 6)
        for start, end in text_spans(turn.text, max_characters):
            item = json.dumps(
                {
                    "turn_id": str(turn.id),
                    "speaker_id": turn.speaker_id,
                    "speaker_name": turn.speaker_name,
                    "start": turn.start,
                    "end": turn.end,
                    "overlap": turn.overlap,
                    "text": turn.text[start:end],
                },
                ensure_ascii=False,
            )
            needed = len(item) + 1
            if used + needed > budget and current:
                blocks.append("[" + ",".join(current) + "]")
                previous = current[-1]
                current = [previous] if len(previous) + needed + 3 <= budget else []
                used = 2 + sum(len(value) + 1 for value in current)
            if used + needed > budget:
                raise ValueError("A transcript context item exceeds the configured budget")
            current.append(item)
            used += needed
    if current:
        blocks.append("[" + ",".join(current) + "]")
    return blocks
