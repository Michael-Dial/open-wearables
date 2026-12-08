from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl


class UserTransferRequest(BaseModel):
    """Pull users, with everything recorded for them, from another OW instance into this one."""

    source_url: HttpUrl = Field(
        description="The source instance's API base URL, without `/api/v1` (e.g. `https://ow.example.org`)."
    )
    source_api_key: str = Field(
        min_length=1,
        description="An API key of the source instance. Used for this transfer only; never stored or returned.",
    )
    user_ids: list[UUID] = Field(min_length=1, max_length=100, description="Users on the source, by id.")


class UserTransferTableResult(BaseModel):
    sent: int
    inserted: int
    already_present: int
    displaced: int
    orphaned: int
    reference_cleared: int


class UserTransferResult(BaseModel):
    user_id: str
    source_exported_at: str | None
    source_alembic_revision: str | None
    complete: bool
    connections_expired: int
    tables: dict[str, UserTransferTableResult]


class UserTransferJob(BaseModel):
    job_id: UUID
    user_id: UUID
    source_url: str
    status: Literal["queued", "running", "done", "failed"]
    error: str | None = None
    queued_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    result: UserTransferResult | None = Field(
        default=None, description="Per table, what arrived and what was written; updated as each table lands."
    )


class UserTransferJobs(BaseModel):
    jobs: list[UserTransferJob]
