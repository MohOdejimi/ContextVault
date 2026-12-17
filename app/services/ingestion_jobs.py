import uuid 
import logging

from sqlalchemy import case, cast, literal, select, text, func, update
from sqlalchemy.orm import Session

from app.models.ingestion import IngestionJob, IngestionJobStatus 


logger = logging.getLogger(__name__)

def claim_pending_job(db: Session):
    try:
        stmt = select(IngestionJob).where(IngestionJob.status == 'pending',IngestionJob.attempt_count < IngestionJob.max_attempts).order_by(IngestionJob.created_at, IngestionJob.id).limit(1).with_for_update(skip_locked=True)
        

        job = db.execute(stmt).scalars().first()

        if job is not None:
            job.attempt_count += 1
            job.status = 'processing'
            job.claim_token = uuid.uuid4()
            job.created_at = func.now()
            job.lease_expires_at = func.now() + text("Interval '7 minutes'")

            db.commit()
        return job
    except Exception as e:
        db.rollback()
        raise

def mark_job_completed(db, job_id, claim_token) -> bool:
    result = db.execute(
        update(IngestionJob)
        .where(
            IngestionJob.id == job_id,
            IngestionJob.claim_token == claim_token,
            IngestionJob.status == IngestionJobStatus.PROCESSING
        
        )
        .values(status=IngestionJobStatus.COMPLETED, completed_at=func.now())
    )

    return result.rowcount == 1

def mark_job_failed(db, job_id: int, claim_token, error: str) -> bool:
    result = db.execute(
        update(IngestionJob)
        .where(
            IngestionJob.id == job_id,
            IngestionJob.claim_token == claim_token,
            IngestionJob.status == IngestionJobStatus.PROCESSING,
        )
        .values(
            status=cast(
                case(
                    (
                        IngestionJob.attempt_count < IngestionJob.max_attempts,
                        literal(IngestionJobStatus.PENDING.value),
                    ),
                    else_=literal(IngestionJobStatus.FAILED.value),
                ),
                IngestionJob.status.type,
            ),
            last_error=error,
            claim_token=None,
            lease_expires_at=None,
        )
    )
    return result.rowcount == 1