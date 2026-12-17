import uuid
import boto3
import pytest

from pathlib import Path

from sqlalchemy.orm import Session
from sqlalchemy import select, update
from fastapi.testclient import TestClient
from fastapi import status


from tests.test_database import TestSessionLocal
from app.auth.models import User 
from app.models import IngestionJob, Document, IngestionJobStatus, DocumentChunks
from app.services.document_chunking import ChunkSource
from app.services.document_extraction import CorruptFileError, EmptyDocumentError
from app.workers.ingestion_worker import (
    ClaimLostError,
    claim_one_job, 
    load_document_metadata, 
    obtain_file_bytes, 
    extract_segments_from_document_by_worker, 
    normalize_segments_by_worker,
    prepare_content_units_by_worker,
    token_assembler_by_worker,
    embed_chunks_by_worker,
    process_document,
    save_chunks_and_complete,
    run_one_job,
)


uploads_dir = Path(__file__).resolve().parents[1] / "upload"

test_pdf_file = Path(uploads_dir) / "test.pdf"
test_one_page_pdf_file = Path(uploads_dir) / "test1.pdf"
test_malformed_pdf = Path(uploads_dir) / "malformed.pdf"
scanned_pdf = Path(uploads_dir) / "scanned_sample.pdf"
native_test_pdf_file = Path(uploads_dir) / "native_test_and_image.pdf"
test_txt_file = Path(uploads_dir) / "test.txt"
test_empty_txt_file = Path(uploads_dir) / "empty.txt"
test_md_file = Path(uploads_dir) / "test.md"
test_docx_file = Path(uploads_dir) / "test.docx"

def user_registration_helper(client: TestClient, email: str = "TEST@SAMPLE.COM"):
    password = "Securepass2"

    response = client.post(
        "/auth/register",
        json={"email": email, "password": password},
    )
    assert response.status_code == status.HTTP_201_CREATED
    return email, password

def user_login_helper(client: TestClient, email: str, password: str) -> str:
    response = client.post(
        "/auth/login",
        data={"username": email, "password": password},
    )
    assert response.status_code == status.HTTP_200_OK
    return response.json()["access_token"]


def test_empty_queue():
    job = claim_one_job(session_factory = TestSessionLocal)

    assert job is None

def test_successful_claim(client: TestClient, db_session: Session):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_pdf_file, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    ) 

    assert user is not None 

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )

    assert document is not None 

    job = claim_one_job(TestSessionLocal)

    assert job is not None

    claimed_job = db_session.scalar(
        select(IngestionJob)
        .where(job.job_id == IngestionJob.id)
    )

    assert claimed_job is not None

    assert claimed_job.status == IngestionJobStatus.PROCESSING
    assert claimed_job.attempt_count == 1
    assert claimed_job.claim_token != None
    assert claimed_job.claim_token == job.claim_token
    assert job.doc_id == document.id 


def test_job_at_max_attempts_are_not_claimable(client: TestClient, db_session: Session):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_pdf_file, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    ) 

    assert user is not None 

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )

    assert document is not None 

    stmt = (
        update(IngestionJob)
        .where(IngestionJob.document_id == document.id)
        .values(attempt_count = 3)
    )

    db_session.execute(stmt)
    db_session.commit()

    job = claim_one_job(TestSessionLocal)

    assert job is None

def test_document_metadata_service(client: TestClient, db_session: Session):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_pdf_file, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    ) 

    assert user is not None 

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )

    assert document is not None 

    job = claim_one_job(TestSessionLocal)

    document_metadata = load_document_metadata(job.doc_id, TestSessionLocal)

    assert document is not None
    assert document_metadata.original_filename == document.original_filename
    assert document_metadata.s3_key == document.stored_filename
    assert document_metadata.id == document.id
    assert document_metadata.document_size == document.size_in_bytes
    assert document_metadata.content_type == document.content_type

def test_document_storage_service(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_pdf_file, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    ) 

    assert user is not None 

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )

    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None

    document_metadata = load_document_metadata(job.doc_id, TestSessionLocal)
    assert document_metadata is not None

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)

    assert file_bytes is not None 
    assert isinstance(file_bytes, bytes)

def test_one_page_pdf_extraction(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_one_page_pdf_file, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_one_page_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED 

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )

    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )

    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(job.doc_id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None
    assert extracted_results[0].diagnostic is not None

def test_multi_page_pdf_extraction(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_pdf_file, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED 

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )

    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )

    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(job.doc_id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extraction_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extraction_results is not None

def test_malformed_pdf_extraction(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_malformed_pdf, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_malformed_pdf.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED 

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )

    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )

    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(job.doc_id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    with pytest.raises(CorruptFileError):
        extract_segments_from_document_by_worker(file_bytes, document_metadata) 

def test_scanned_pdf_extraction_without_tesseract(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(scanned_pdf, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (scanned_pdf.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED 

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )

    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )

    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(job.doc_id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    assert extract_segments_from_document_by_worker(file_bytes, document_metadata) is not None

def test_pdf_with_text_and_image_extraction(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(native_test_pdf_file, 'rb') as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (native_test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED 

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(job.doc_id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None

def test_txt_file_extraction(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_txt_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_txt_file.name, f, "text/plain")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None
    assert extracted_results[-1].diagnostic == None

def test_empty_txt_file_extraction(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_empty_txt_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_empty_txt_file.name, f, "text/plain")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    with pytest.raises(EmptyDocumentError):
        extract_segments_from_document_by_worker(b"", document_metadata)

def test_md_file_extraction(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_md_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_md_file.name, f, "text/markdown")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None
    assert extracted_results[-1].diagnostic == None

def test_docx_file_extraction(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_docx_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_docx_file.name, f, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None
    assert extracted_results[-1].diagnostic == None

def test_docx_file_normalization(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_docx_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_docx_file.name, f, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None 

    normalized_segments = normalize_segments_by_worker(extracted_results)
    assert normalized_segments is not None

def test_pdf_file_normalization(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_pdf_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None 

    normalized_segments = normalize_segments_by_worker(extracted_results)
    assert normalized_segments is not None

def test_pdf_file_prepared_units(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_pdf_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None 

    normalized_segments = normalize_segments_by_worker(extracted_results)
    assert normalized_segments is not None

    prepared_units = prepare_content_units_by_worker(normalized_segments)
    assert prepared_units is not None


def test_md_file_prepared_units(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_md_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_md_file.name, f, "text/markdown")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None 

    normalized_segments = normalize_segments_by_worker(extracted_results)
    assert normalized_segments is not None

    prepared_units = prepare_content_units_by_worker(normalized_segments)
    assert prepared_units is not None

def test_md_file_chunk_units(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_md_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_md_file.name, f, "text/markdown")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None 

    normalized_segments = normalize_segments_by_worker(extracted_results)
    assert normalized_segments is not None

    prepared_units = prepare_content_units_by_worker(normalized_segments)
    assert prepared_units is not None
    assembled_tokens = token_assembler_by_worker(prepared_units, document.id)
    assert assembled_tokens is not None

def test_md_file_embeddings(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_md_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_md_file.name, f, "text/markdown")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None 

    normalized_segments = normalize_segments_by_worker(extracted_results)
    assert normalized_segments is not None

    prepared_units = prepare_content_units_by_worker(normalized_segments)
    assert prepared_units is not None
    assembled_tokens = token_assembler_by_worker(prepared_units, document.id)
    assert assembled_tokens is not None

    embeddings = embed_chunks_by_worker(assembled_tokens)
    assert embeddings is not None


def test_pdf_file_embeddings(client: TestClient, db_session: Session, mock_s3_client: boto3.client):
    email, password = user_registration_helper(client)
    token = user_login_helper(client,  email, password)

    with open(test_pdf_file, "rb") as f:
        response = client.post('/document',
            headers={"Authorization": f"Bearer {token}"},
            files = {
                "file": (test_pdf_file.name, f, "application/pdf")
            }
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(
        select(User)
        .where(User.email == email.lower())
    )
    assert user is not None

    document = db_session.scalar(
        select(Document)
        .where(Document.user_id == user.id)
    )
    assert document is not None 

    job = claim_one_job(TestSessionLocal)
    assert job is not None 

    document_metadata = load_document_metadata(document.id, TestSessionLocal)
    assert document_metadata is not None 

    file_bytes = obtain_file_bytes(document_metadata.s3_key, mock_s3_client)
    assert file_bytes is not None 

    extracted_results = extract_segments_from_document_by_worker(file_bytes, document_metadata)
    assert extracted_results is not None 

    normalized_segments = normalize_segments_by_worker(extracted_results)
    assert normalized_segments is not None

    prepared_units = prepare_content_units_by_worker(normalized_segments)
    assert prepared_units is not None
    assembled_tokens = token_assembler_by_worker(prepared_units, document.id)
    assert assembled_tokens is not None

    embeddings = embed_chunks_by_worker(assembled_tokens)
    assert embeddings is not None


def test_run_one_job_empty_queue(mock_s3_client: boto3.client):
    worked = run_one_job(session_factory=TestSessionLocal, s3_client=mock_s3_client)
    assert worked is False


def test_run_one_job_completes_and_persists_chunks(
    client: TestClient, db_session: Session, mock_s3_client: boto3.client
):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_md_file, "rb") as f:
        response = client.post(
            "/document",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": (test_md_file.name, f, "text/markdown")},
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(select(User).where(User.email == email.lower()))
    assert user is not None

    document = db_session.scalar(select(Document).where(Document.user_id == user.id))
    assert document is not None

    worked = run_one_job(session_factory=TestSessionLocal, s3_client=mock_s3_client)
    assert worked is True

    db_session.expire_all()
    job = db_session.scalar(
        select(IngestionJob).where(IngestionJob.document_id == document.id)
    )
    assert job is not None
    assert job.status == IngestionJobStatus.COMPLETED
    assert job.completed_at is not None

    stored_chunks = db_session.scalars(
        select(DocumentChunks)
        .where(DocumentChunks.document_id == document.id)
        .order_by(DocumentChunks.chunk_index)
    ).all()
    assert len(stored_chunks) > 0
    assert [c.chunk_index for c in stored_chunks] == list(range(len(stored_chunks)))
    for chunk in stored_chunks:
        assert chunk.chunk_text
        assert chunk.token_count > 0
        assert len(chunk.embedding) == 768
        assert len(chunk.sources) > 0
        assert all(isinstance(src, ChunkSource) for src in chunk.sources)


def test_run_one_job_retries_then_fails_on_malformed_document(
    client: TestClient, db_session: Session, mock_s3_client: boto3.client
):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_malformed_pdf, "rb") as f:
        response = client.post(
            "/document",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": (test_malformed_pdf.name, f, "application/pdf")},
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(select(User).where(User.email == email.lower()))
    assert user is not None

    document = db_session.scalar(select(Document).where(Document.user_id == user.id))
    assert document is not None

    for attempt in range(1, 3):
        worked = run_one_job(session_factory=TestSessionLocal, s3_client=mock_s3_client)
        assert worked is True

        db_session.expire_all()
        job = db_session.scalar(
            select(IngestionJob).where(IngestionJob.document_id == document.id)
        )
        assert job is not None
        assert job.status == IngestionJobStatus.PENDING
        assert job.attempt_count == attempt
        assert job.last_error is not None
        assert job.claim_token is None
        assert job.lease_expires_at is None

    worked = run_one_job(session_factory=TestSessionLocal, s3_client=mock_s3_client)
    assert worked is True

    db_session.expire_all()
    job = db_session.scalar(
        select(IngestionJob).where(IngestionJob.document_id == document.id)
    )
    assert job is not None
    assert job.status == IngestionJobStatus.FAILED
    assert job.attempt_count == 3
    assert job.last_error is not None
    assert job.claim_token is None
    assert job.lease_expires_at is None

    stored_chunks = db_session.scalars(
        select(DocumentChunks).where(DocumentChunks.document_id == document.id)
    ).all()
    assert stored_chunks == []


def test_save_chunks_and_complete_raises_claim_lost_and_rolls_back(
    client: TestClient, db_session: Session, mock_s3_client: boto3.client
):
    email, password = user_registration_helper(client)
    token = user_login_helper(client, email, password)

    with open(test_md_file, "rb") as f:
        response = client.post(
            "/document",
            headers={"Authorization": f"Bearer {token}"},
            files={"file": (test_md_file.name, f, "text/markdown")},
        )

    assert response.status_code == status.HTTP_201_CREATED

    user = db_session.scalar(select(User).where(User.email == email.lower()))
    assert user is not None

    document = db_session.scalar(select(Document).where(Document.user_id == user.id))
    assert document is not None

    job = claim_one_job(TestSessionLocal)
    assert job is not None

    chunks, embeddings = process_document(
        job,
        session_factory=TestSessionLocal,
        s3_client=mock_s3_client,
    )

    db_session.execute(
        update(IngestionJob)
        .where(IngestionJob.id == job.job_id)
        .values(claim_token=uuid.uuid4())
    )
    db_session.commit()

    with pytest.raises(ClaimLostError):
        save_chunks_and_complete(
            job,
            chunks,
            embeddings,
            session_factory=TestSessionLocal,
        )

    db_session.expire_all()
    stored_chunks = db_session.scalars(
        select(DocumentChunks).where(DocumentChunks.document_id == document.id)
    ).all()
    assert stored_chunks == []
