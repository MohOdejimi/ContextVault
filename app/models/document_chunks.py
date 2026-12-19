from dataclasses import asdict
from typing import List
from sqlalchemy import ForeignKey, TypeDecorator, Index
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, relationship, mapped_column 
from pgvector.sqlalchemy import Vector


from app.models.documents import Document
from app.core.database.base import Base
from app.services.document_chunking import ChunkSource
from app.services.document_extraction import PDFBlockMetaData, PDFLineMetadata, SourceLocation


def _deserialize_chunk_source(data: dict) -> ChunkSource:
    pdf_meta_data = data.get("pdf_metadata")
    pdf_metadata = None
    if pdf_meta_data is not None:
        pdf_metadata = PDFBlockMetaData(
            block_index=pdf_meta_data["block_index"],
            bbox=tuple(pdf_meta_data["bbox"]),
            lines=[
                PDFLineMetadata(
                    line_index=line["line_index"],
                    text=line["text"],
                    bbox=tuple(line["bbox"]),
                    font_size=line["font_size"],
                    bold_ratio=line["bold_ratio"],
                )
                for line in pdf_meta_data["lines"]
            ],
        )

    return ChunkSource(
        source_location=SourceLocation(**data["source_location"]),
        origin_field=data["origin_field"],
        start_char=data["start_char"],
        end_char=data["end_char"],
        page_number=data.get("page_number"),
        pdf_metadata=pdf_metadata,
    )


class ChunkSourceListType(TypeDecorator):
    impl = JSONB
    cache_ok = True

    def process_bind_param(self, value: list[ChunkSource] | None, dialect):
        if value is None:
            return None
        return [
            asdict(source) if isinstance(source, ChunkSource) else source
            for source in value
        ]

    def process_result_value(self, value: list[dict] | None, dialect):
        if value is None:
            return None
        return [_deserialize_chunk_source(item) for item in value]


class DocumentChunks(Base):
    __tablename__ = 'document_chunks'

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete='CASCADE'), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete='CASCADE'), nullable=False)
    document_name: Mapped[str] = mapped_column(nullable=False)
    chunk_index: Mapped[int] = mapped_column(nullable=False)
    chunk_text: Mapped[str] = mapped_column(nullable=False)
    embedding: Mapped[List[float]] = mapped_column(Vector(768), nullable=False)
    token_count: Mapped[int] = mapped_column(nullable=False)
    sources: Mapped[list[ChunkSource]] = mapped_column(ChunkSourceListType(), nullable=False)

    __table_args__ = (
        Index(
            "documents_embedding_hnsw_index",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={
                "embedding": "vector_cosine_ops"
            },
            postgresql_with={
                "m": 16,
                "ef_construction": 64
            },
        ),
    )
