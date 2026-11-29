

from typing import List
from sqlalchemy import ForeignKey 
from sqlalchemy.orm import Mapped, relationship, mapped_column 
from pgvector.sqlalchemy import Vector


from app.models.documents import Document
from app.core.database.base import Base

class Document_Chunks(Base):
    __tablename__ = 'document_chunks',

    id: Mapped[int] = mapped_column(primary_key=True)
    document_id: Mapped[int] = mapped_column(ForeignKey("documents.id", ondelete='CASCADE'), nullable=False)
    chunk_index: Mapped[int] = mapped_column(nullable=False)
    chunk_text: Mapped[str] = mapped_column(nullable=False)
    embedding: Mapped[List[float]] = mapped_column(Vector(768), nullable=False)
    token_count: Mapped[int] = mapped_column(nullable=False)
        
