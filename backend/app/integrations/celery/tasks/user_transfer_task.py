"""Pull one user from another OW instance into this one (`POST /users/transfers`)."""

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from celery import shared_task

from app.constants.celery_tasks import CeleryTask
from app.database import SessionLocal
from app.services.user_transfer_service import ImportResult, load_job, pull_user, save_job
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)


@shared_task(
    name=CeleryTask.TRANSFER_USER,
    # A participant with years of 1 Hz data is millions of rows; a cut transfer is
    # re-run, not retried, since a re-run skips what already landed.
    soft_time_limit=6 * 3600,
    time_limit=6 * 3600 + 300,
    acks_late=False,
)
def transfer_user(job_id: str, source_url: str, source_api_key: str, user_id: str) -> dict[str, Any]:
    job = load_job(UUID(job_id)) or {"job_id": job_id, "user_id": user_id, "source_url": source_url}
    job.update(status="running", started_at=datetime.now(timezone.utc).isoformat())
    save_job(job)

    def progress(result: ImportResult) -> None:
        job["result"] = result.as_dict()
        save_job(job)

    with SessionLocal() as db:
        try:
            result = pull_user(db, source_url, source_api_key, UUID(user_id), progress)
        except Exception as exc:
            job.update(status="failed", error=str(exc), finished_at=datetime.now(timezone.utc).isoformat())
            save_job(job)
            logger.error("User transfer failed", exc_info=exc, job_id=job_id, user_id=user_id)
            return job
    job.update(status="done", result=result.as_dict(), finished_at=datetime.now(timezone.utc).isoformat())
    save_job(job)
    logger.info("User transfer finished", job_id=job_id, user_id=user_id)
    return job
