"""Minimal typed-enough REST operations for the private Qdrant collection."""

from uuid import UUID

import httpx
from pydantic import ValidationError

from app.core.config import Settings
from app.core.exceptions import PipelineError, RetryableError
from app.rag.chunking import Chunk
from app.rag.embeddings import batches

_POINT_BATCH = 64


def match(key: str, value: str) -> dict:
    """Build an exact payload matcher for Qdrant."""
    return {"key": key, "match": {"value": value}}


class QdrantIndex:
    """Write and read chunks with bounded REST requests."""

    def __init__(self, settings: Settings, client: httpx.Client):
        """Bind the only collection in the service to its private HTTP client."""
        self.client = client
        self.collection = f"/collections/{settings.qdrant_collection}"

    def ready(self) -> bool:
        """Probe Qdrant readiness without inspecting collections or credentials."""
        try:
            return self.client.get("/readyz").status_code == 200
        except httpx.RequestError:
            return False

    def ensure(self, dimension: int) -> None:
        """Create the collection and verify dimension, distance and payload indexes."""
        info = self._request("GET", self.collection, missing_ok=True)
        if info is None:
            self._request(
                "PUT", self.collection, {"vectors": {"size": dimension, "distance": "Cosine"}}
            )
            info = self._request("GET", self.collection)
        try:
            vectors = info["config"]["params"]["vectors"]
            if vectors["size"] != dimension or vectors["distance"].casefold() != "cosine":
                raise PipelineError(
                    "Qdrant collection is incompatible with the configured embedding space"
                )
            fields = info["payload_schema"]
        except (KeyError, TypeError, AttributeError) as exc:
            raise PipelineError("Qdrant returned invalid collection metadata") from exc
        for name, kind in (
            ("meeting_id", "keyword"),
            ("revision_id", "keyword"),
            ("source_type", "keyword"),
            ("recorded_date_key", "integer"),
        ):
            if name not in fields:
                self._request(
                    "PUT",
                    f"{self.collection}/index?wait=true",
                    {
                        "field_name": name,
                        "field_schema": kind,
                    },
                )
            elif fields[name].get("data_type") != kind:
                raise PipelineError("Qdrant payload index has an incompatible type")

    def upsert(self, pairs: list[tuple[Chunk, list[float]]]) -> None:
        """Idempotently upsert and verify a bounded set of expected point IDs."""
        for batch in batches(pairs, _POINT_BATCH):
            self._request(
                "PUT",
                f"{self.collection}/points?wait=true",
                {
                    "points": [
                        {
                            "id": str(chunk.chunk_id),
                            "payload": chunk.model_dump(mode="json"),
                            "vector": vector,
                        }
                        for chunk, vector in batch
                    ]
                },
            )
            expected = {chunk.chunk_id for chunk, _ in batch}
            found = self.retrieve(list(expected))
            if set(found) != expected:
                raise RetryableError("Qdrant did not confirm all indexed chunks")

    def retrieve(
        self,
        ids: list[UUID],
        *,
        vectors: bool = False,
    ) -> dict[UUID, tuple[Chunk, list[float] | None]]:
        """Retrieve exact payloads and optionally reusable vectors by stable point IDs."""
        found = {}
        for batch in batches(ids, _POINT_BATCH):
            response = self._request(
                "POST",
                f"{self.collection}/points",
                {
                    "ids": [str(identifier) for identifier in batch],
                    "with_payload": True,
                    "with_vector": vectors,
                },
                missing_ok=True,
            )
            for point in response or []:
                chunk = self._chunk(point)
                found[chunk.chunk_id] = (chunk, point.get("vector"))
        return found

    def query(
        self,
        vector: list[float],
        revision_ids: list[UUID],
        source_meeting_id: UUID,
        before: int,
        limit: int,
        threshold: float,
    ) -> list[tuple[Chunk, float]]:
        """Search only candidates from explicitly allowed earlier revision IDs."""
        results: list[tuple[Chunk, float]] = []
        for batch in batches(revision_ids, 128):
            response = self._request(
                "POST",
                f"{self.collection}/points/query",
                {
                    "query": vector,
                    "limit": limit,
                    "with_payload": True,
                    "score_threshold": threshold,
                    "filter": {
                        "must": [
                            {"key": "revision_id", "match": {"any": [str(item) for item in batch]}},
                            {"key": "recorded_date_key", "range": {"lt": before}},
                        ],
                        "must_not": [match("meeting_id", str(source_meeting_id))],
                    },
                },
            )
            results.extend((self._chunk(item), float(item["score"])) for item in response["points"])
        return sorted(results, key=lambda item: (-item[1], str(item[0].chunk_id)))[:limit]

    def delete(self, key: str, value: UUID) -> None:
        """Idempotently remove points for a tombstoned meeting or inactive revision."""
        self._request(
            "POST",
            f"{self.collection}/points/delete?wait=true",
            {
                "filter": {"must": [match(key, str(value))]},
            },
            missing_ok=True,
        )

    def drop_collection(self) -> None:
        """Remove the derived collection for a confirmed full rebuild."""
        self._request("DELETE", self.collection, missing_ok=True)

    @staticmethod
    def _chunk(point: dict) -> Chunk:
        try:
            chunk = Chunk.model_validate(point["payload"])
            if str(chunk.chunk_id) != str(point["id"]):
                raise ValueError("point ID mismatch")
            return chunk
        except (KeyError, ValidationError, ValueError, TypeError) as exc:
            raise PipelineError("Qdrant returned an invalid chunk") from exc

    def _request(
        self, method: str, path: str, payload: dict | None = None, *, missing_ok: bool = False
    ):
        try:
            reply = self.client.request(method, path, json=payload)
        except httpx.RequestError as exc:
            raise RetryableError("Qdrant is unavailable") from exc
        if reply.status_code == 404 and missing_ok:
            return None
        if reply.status_code in {408, 429, 500, 502, 503, 504}:
            raise RetryableError("Qdrant is temporarily unavailable")
        if reply.is_error:
            raise PipelineError("Qdrant rejected the index operation")
        try:
            return reply.json()["result"]
        except (KeyError, ValueError, TypeError) as exc:
            raise PipelineError("Qdrant returned an invalid response") from exc
