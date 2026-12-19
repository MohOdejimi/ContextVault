import logging
import re
import unicodedata
import html

from fastapi import APIRouter, Depends, HTTPException, status 
from pydantic import BaseModel
from typing import Annotated
from sqlalchemy.orm import Session
from sqlalchemy import select

from app.routes.schema import QueryResponse
from app.auth.models import User 
from app.models import DocumentChunks
from app.auth.routes import get_current_user
from app.services.document_embedding import embed_query
from app.core.database import get_db

router = APIRouter(tags=["Query"])
logger = logging.getLogger(__name__)

MIN_DISTANCE_SCORE = 0.4

def clean_query(query: str) -> str:
    if not isinstance(query, str):
        raise TypeError("Query must be a string")

    # 1. Decode HTML entities
    query = html.unescape(query)

    # 2. Normalize Unicode characters
    query = unicodedata.normalize("NFKC", query)

    # 3. Remove invisible/control characters
    query = "".join(
        char for char in query
        if unicodedata.category(char)[0] != "C"
        or char in "\n\t"
    )

    # 4. Normalize whitespace
    query = re.sub(r"\s+", " ", query)

    # 5. Remove excessive repeated punctuation
    query = re.sub(r"([!?.,])\1{2,}", r"\1", query)

    # 6. Remove leading/trailing whitespace
    query = query.strip()

    # 7. Validate query
    if not query:
        raise ValueError("Query cannot be empty")

    return query

class QueryRequest(BaseModel):
    query: str
    document_id: int

@router.post("/query", response_model=QueryResponse, status_code=status.HTTP_200_OK)
def query(
        req: QueryRequest,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[Session, Depends(get_db)]
    ):
    question =  clean_query(req.query) 
    query_embedding = embed_query(question)
    cosine_distance = DocumentChunks.embedding.cosine_distance(query_embedding)
    stmt = (
        select(
            DocumentChunks.id,
            DocumentChunks.document_id,
            DocumentChunks.chunk_index,
            DocumentChunks.chunk_text,
            DocumentChunks.document_name,
            DocumentChunks.sources,
            cosine_distance.label("distance")
        )
        .where(
            DocumentChunks.user_id == current_user.id,
            DocumentChunks.document_id == req.document_id
        )
        .order_by(cosine_distance.asc())
        .limit(5)
    )

    results = db.execute(stmt).mappings().all()

    if not results:
        return {
            "answer": "I couldn't find relevant information.", 
            "sources": []
    }

    results = [dict(row) for row in results]

    hits = []

    for result in results:
        if result["distance"] <= MIN_DISTANCE_SCORE:
            hits.append(result)

    context =  []

    for hit in hits:
        ctx = {}
        pass

    return {
        "answer": question,
        "sources": hits
    }
