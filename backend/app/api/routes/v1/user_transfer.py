from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, status
from fastapi.responses import StreamingResponse

from app.database import StreamingDbSession
from app.integrations.celery.tasks.user_transfer_task import transfer_user
from app.schemas.user_transfer import UserTransferJob, UserTransferJobs, UserTransferRequest
from app.services import ApiKeyDep
from app.services.user_transfer_service import iter_export_body, load_job, save_job
from app.utils.exceptions import ResourceNotFoundError

router = APIRouter()


@router.get(
    "/users/{user_id}/transfer-export",
    response_class=StreamingResponse,
    responses={200: {"description": "gzip-compressed NDJSON; see the guide.", "content": {"application/gzip": {}}}},
)
def export_user_for_transfer(user_id: UUID, db: StreamingDbSession, _api_key: ApiKeyDep) -> StreamingResponse:
    """Every row recorded for one user, for importing into another OW instance.

    gzip-compressed NDJSON: a header (format, the series types by code, which connections
    held a vendor token), then per table its columns, its rows in batches and its row
    count, then a footer with every count. Read from one snapshot, so the tables agree
    while the source keeps syncing.

    Vendor OAuth tokens, OW's own SDK refresh tokens and invitation codes, and the ids of
    the developer and key that created the user are not included. Everything else is,
    with its own ids. Usually read by `POST /users/transfers` on the target instance
    rather than by hand.
    """
    body = iter_export_body(db, user_id)
    return StreamingResponse(
        body,
        media_type="application/gzip",
        headers={"Content-Disposition": f'attachment; filename="ow-user-{user_id}.ndjson.gz"'},
    )


@router.post("/users/transfers", status_code=status.HTTP_202_ACCEPTED)
def start_user_transfers(payload: UserTransferRequest, _api_key: ApiKeyDep) -> UserTransferJobs:
    """Copy users from another OW instance into this one, under the same ids.

    One background job per user: it streams the source's
    `GET /users/{user_id}/transfer-export` and writes the rows here, table by table.
    Rows already here are skipped, never overwritten, so a job can be re-run to pick up
    what the source wrote since, or to finish one that was cut off.

    A connection that held a vendor token on the source arrives `expired`, with no
    token: the participant signs in to that vendor again here, and the sign-in updates
    the same connection. Phone (SDK) and manual connections keep their status.

    The job refuses, before writing, when the two instances' tables differ (run the same
    OW version on both), when this instance lacks a series type the source used, or when
    a different user here already holds the user's `external_user_id`.

    `source_api_key` is passed to the job and not stored. Poll
    `GET /users/transfers/{job_id}` for progress.
    """
    jobs = []
    for user_id in payload.user_ids:
        job: dict[str, Any] = {
            "job_id": str(uuid4()),
            "user_id": str(user_id),
            "source_url": str(payload.source_url).rstrip("/"),
            "status": "queued",
            "queued_at": datetime.now(timezone.utc).isoformat(),
        }
        save_job(job)
        transfer_user.delay(job["job_id"], job["source_url"], payload.source_api_key, job["user_id"])
        jobs.append(UserTransferJob.model_validate(job))
    return UserTransferJobs(jobs=jobs)


@router.get("/users/transfers/{job_id}")
def get_user_transfer(job_id: UUID, _api_key: ApiKeyDep) -> UserTransferJob:
    """A transfer job's state and, per table, how many rows arrived, were written, or were already here.

    Kept for 30 days. `displaced` rows were refused because a different row here holds
    one of their unique values; `orphaned` rows hung off one of those and were dropped.
    """
    job = load_job(job_id)
    if job is None:
        raise ResourceNotFoundError("transfer job", job_id)
    return UserTransferJob.model_validate(job)
