import uuid
import logging
import signal
import time

from dataclasses import dataclass
from sqlalchemy import delete
from sqlalchemy.orm import Session, sessionmaker
from transformers import AutoTokenizer
from botocore.client import BaseClient

from app.services.ingestion_jobs import claim_pending_job, mark_job_completed, mark_job_failed
from app.services.document_metadata import load_document
from app.services.document_storage import get_raw_file_bytes
from app.services.document_extraction import extract_segments_from_document
from app.services.document_normalization import normalize_extraction_results
from app.services.document_chunking import prepare_content_units, token_assembler
from app.services.document_embedding import embed_chunks
from app.core.database.connection import SessionLocal 
from app.models.document_chunks import DocumentChunks
from app.storage.s3 import create_s3_client


logger = logging.getLogger(__name__)
tokenizer = AutoTokenizer.from_pretrained('BAAI/bge-base-en-v1.5')   

class ClaimLostError(Exception):
    pass

@dataclass
class JobData:
    job_id: int
    doc_id: int 
    user_id: int
    document_name: str
    claim_token: uuid.UUID

def claim_one_job(
        session_factory: sessionmaker[Session] = SessionLocal
):
    data = None

    with session_factory.begin() as db_session:
        job = claim_pending_job(db_session)

        if job is not None:
            data = JobData(
                job_id = job.id,
                doc_id = job.document_id,
                user_id = job.user_id,
                document_name = job.document_name,
                claim_token = job.claim_token 
            )

    return data


@dataclass(frozen=True)
class DocumentMeta:
    id: int
    s3_key: str
    content_type: str
    original_filename: str | None
    document_size: int

def load_document_metadata(doc_id: int, session_factory=SessionLocal) -> DocumentMeta:
    with session_factory.begin() as db:
        document = load_document(db, doc_id)
        if document is None:
            raise LookupError(f"document {doc_id} not found")
        return DocumentMeta(
            id=document.id,
            s3_key=document.stored_filename,
            content_type=document.content_type,
            original_filename=document.original_filename,
            document_size=document.size_in_bytes
        )

        
def obtain_file_bytes(
        s3_key: str,
        s3_client: BaseClient
    ):
    try:
        file_bytes = get_raw_file_bytes(s3_key, s3_client)
        return file_bytes
    except Exception:
        logger.exception("Failed to obtain file bytes for %s", s3_key)
        raise

def extract_segments_from_document_by_worker(
        data: bytes,
        metadata
):
    extracted_segments = extract_segments_from_document(data, metadata)
    return extracted_segments

def normalize_segments_by_worker(
        extracted_results
):
    normalized_segments =  normalize_extraction_results(extracted_results)
    return normalized_segments

def prepare_content_units_by_worker(
    normalized_segments
):
    prepared_units = prepare_content_units(normalized_segments)
    return prepared_units

def token_assembler_by_worker(
    prepared_units,
    document_id
):
    assembled_tokens = token_assembler(prepared_units, document_id, tokenizer=tokenizer)
    return assembled_tokens

def embed_chunks_by_worker(
    document_chunks
):
    embeddings = embed_chunks(document_chunks)
    return embeddings

def process_document(
        job: JobData,
        s3_client: BaseClient,
        session_factory: sessionmaker[Session] = SessionLocal,
    ):
    meta = load_document_metadata(job.doc_id, session_factory=session_factory)
    file_bytes = obtain_file_bytes(meta.s3_key, s3_client)
    segments = extract_segments_from_document_by_worker(file_bytes, meta)
    normalized = normalize_segments_by_worker(segments)
    units = prepare_content_units_by_worker(normalized)
    chunks = token_assembler_by_worker(units, job.doc_id)
    embedded_chunks = embed_chunks_by_worker(chunks)
    embeddings = [chunk.embedding for chunk in embedded_chunks]

    if len(chunks) != len(embeddings):
        raise ValueError(f"chunk/embedding mismatch: Chunks-Length: {len(chunks)}, Embeddings-Length: {len(embeddings)}")
    
    return chunks, embeddings

def save_chunks_and_complete(job: JobData, chunks, embeddings, session_factory=SessionLocal):
    with session_factory.begin() as db:
        if not mark_job_completed(db, job.job_id, job.claim_token):
            raise ClaimLostError(f"job {job.job_id} was reclaimed by another worker")

        db.execute(delete(DocumentChunks).where(DocumentChunks.document_id == job.doc_id))

        db.add_all([
            DocumentChunks(
                document_id = job.doc_id,
                user_id = job.user_id,
                document_name = job.document_name,
                chunk_index = i,
                chunk_text = chunk.text,
                embedding = embd,
                token_count = chunk.token_count,
                sources = chunk.sources,
            )
            for i, (chunk, embd) in enumerate(zip(chunks, embeddings))
        ])

def record_failure(job: JobData, exc: Exception, session_factory=SessionLocal):
    with session_factory.begin() as db:
        mark_job_failed(db, job.job_id, job.claim_token, error=repr(exc)[:2000])

def run_one_job(
    s3_client: BaseClient,
    session_factory: sessionmaker[Session] = SessionLocal,
) -> bool:
    job = claim_one_job(session_factory=session_factory)

    if job is None:
        return False

    try:
        chunks, embeddings = process_document(
            job,
            s3_client=s3_client,
            session_factory=session_factory,
        )
        save_chunks_and_complete(
            job,
            chunks,
            embeddings,
            session_factory=session_factory,
        )
        logger.info("job %s done: doc %s, %d chunks", job.job_id, job.doc_id, len(chunks))
    except ClaimLostError:
        logger.warning("job %s: claim lost, discarding result", job.job_id)
    except Exception as exc:
        logger.exception("job %s failed", job.job_id)
        try:
            record_failure(job, exc, session_factory=session_factory)
        except Exception:
            logger.exception("job %s: could not record failure", job.job_id)

    return True

_shutdown = False

def _handle_signal(signum, frame):
    global _shutdown
    _shutdown = True

def run_worker(poll_interval: float = 2.0):
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    logger.info("worker started")
    s3_client = create_s3_client()
    while not _shutdown:
        try:
            worked = run_one_job(s3_client=s3_client)
        except Exception:
            logger.exception("worker loop error")  
            worked = False
        if not worked:
            time.sleep(poll_interval)  
    logger.info("worker stopped")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run_worker()