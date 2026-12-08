"""Orchestrate one vector space and reuse exact embeddings across revisions."""

from uuid import UUID

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.core.exceptions import PipelineError
from app.db.models import IndexMetadata, IndexStatus
from app.domain.documents import SummaryDocument, TranscriptDocument
from app.rag.chunking import CHUNK_SCHEMA_VERSION, Chunk, make_chunks
from app.rag.embeddings import EmbeddingClient, batches, valid_vector
from app.rag.qdrant import QdrantIndex


class RevisionIndex:
    """Store exact visible fragments in the one configured Qdrant collection."""

    def __init__(
        self,
        settings: Settings,
        factory: sessionmaker[Session],
        embedding: EmbeddingClient,
        qdrant: QdrantIndex,
    ):
        """Bind one collection to the configured embedder and metadata store."""
        self.settings = settings
        self.factory = factory
        self.embedding = embedding
        self.qdrant = qdrant

    def metadata(self) -> IndexMetadata | None:
        """Read and validate the existing model contract before reuse or search."""
        with self.factory() as session:
            row = session.get(IndexMetadata, self.settings.qdrant_collection)
            if row is not None and (
                row.provider != "polza"
                or row.model != self.settings.embedding_model
                or row.chunk_schema_version != CHUNK_SCHEMA_VERSION
                or row.chunk_max_bytes != self.settings.embedding_max_input_tokens
                or row.distance != "Cosine"
            ):
                raise PipelineError(
                    "Embedding model or chunk schema changed; a full index rebuild is required"
                )
            return row

    def build(
        self,
        revision_id: UUID,
        transcript: TranscriptDocument,
        summary: SummaryDocument,
        *,
        reuse_revision_id: UUID | None = None,
        rebuilding: bool = False,
    ) -> None:
        """Write and verify all current points, learning dimension from validated vectors."""
        row = self.metadata()
        if row is not None and row.rebuild_status != IndexStatus.READY and not rebuilding:
            raise PipelineError(
                "Complete the full index rebuild before indexing an individual revision"
            )
        dimension = row.dimension if row else None
        chunks = make_chunks(
            revision_id, transcript, summary, self.settings.embedding_max_input_tokens
        )
        first = True
        for batch in batches(chunks, 64):
            ids = [chunk.chunk_id for chunk in batch]
            if reuse_revision_id and reuse_revision_id != revision_id:
                ids.extend(chunk.id_for_revision(reuse_revision_id) for chunk in batch)
            existing = self.qdrant.retrieve(ids, vectors=True) if row is not None else {}
            reusable = {
                chunk.embedding_hash: vector
                for chunk, vector in existing.values()
                if vector is not None and valid_vector(vector, dimension)
            }
            missing = {
                chunk.embedding_hash: chunk.text
                for chunk in batch
                if chunk.embedding_hash not in reusable
            }
            new = self.embedding.encode(list(missing.values()), dimension=dimension)
            reusable.update(zip(missing, new, strict=True))
            pairs: list[tuple[Chunk, list[float]]] = [
                (chunk, reusable[chunk.embedding_hash]) for chunk in batch
            ]
            if first:
                dimension = len(pairs[0][1])
                self.qdrant.ensure(dimension)
                self._save_metadata(dimension, rebuilding=rebuilding)
                first = False
            self.qdrant.upsert(pairs)
        if first:
            raise PipelineError("The revision contains no text chunks to index")

    def _save_metadata(self, dimension: int, *, rebuilding: bool) -> None:
        with self.factory.begin() as session:
            row = session.get(IndexMetadata, self.settings.qdrant_collection)
            if row is None:
                session.add(
                    IndexMetadata(
                        collection=self.settings.qdrant_collection,
                        provider="polza",
                        model=self.settings.embedding_model,
                        dimension=dimension,
                        distance="Cosine",
                        chunk_schema_version=CHUNK_SCHEMA_VERSION,
                        chunk_max_bytes=self.settings.embedding_max_input_tokens,
                        rebuild_status=IndexStatus.PENDING if rebuilding else IndexStatus.READY,
                    )
                )
            elif row.dimension != dimension:
                raise PipelineError("Embedding dimension changed; a full index rebuild is required")
