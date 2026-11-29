import logging

from sentence_transformers import SentenceTransformer

from .document_chunking import DocumentChunk

logger = logging.getLogger(__name__)

MODEL_NAME = 'BAAI/bge-base-en-v1.5'
EMBEDDING_DIMENSION = 768 
QUERY_PREFIX = 'Represent this sentence for searching relevant document segments'

model = SentenceTransformer(MODEL_NAME)

def embed_chunks(chunks: list[DocumentChunk]) -> list[DocumentChunk]:
    try:
        vectors =  model.encode(
            [chunk.text for chunk in chunks],
            batch_size=32,
            normalize_embeddings=True
        )

        for chunk, vector in zip(chunks, vectors):
            assert vector.shape[0] == EMBEDDING_DIMENSION
            chunk.embedding = vector.tolist()
        return chunks 
    except Exception as e:
        logger.error(e)

def embed_query(query: str) -> list[float]:
    return model.encode(QUERY_PREFIX + query, normalize_embeddings=True).tolist()

