"""The transfer routes: the source's export over HTTP, and the target's job that pulls it."""

from typing import Any
from uuid import uuid4

import pytest
import respx
from fastapi.testclient import TestClient
from pytest_mock import MockerFixture
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from app.integrations.celery.tasks.user_transfer_task import transfer_user
from app.models import DataSource, SeriesSample, User
from app.services.user_transfer_service import (
    export_url,
    iter_export_gzip,
    iter_export_lines,
    iter_gunzip_lines,
    load_job,
    pull_user,
    snapshot_session,
)
from app.utils.exceptions import UpstreamError
from tests.services.test_user_transfer_service import _participant

SOURCE = "https://source.example.org"


class TestExportRoute:
    def test_streams_the_users_rows_as_gzip(
        self, client: TestClient, db: Session, api_key_header: dict[str, str], api_v1_prefix: str
    ) -> None:
        user = _participant(db)

        response = client.get(f"{api_v1_prefix}/users/{user.id}/transfer-export", headers=api_key_header)

        assert response.status_code == 200
        assert response.headers["content-type"] == "application/gzip"
        lines = list(iter_gunzip_lines([response.content]))
        assert lines[0]["kind"] == "header"
        assert lines[-1]["kind"] == "footer"
        assert lines[-1]["counts"]["series_sample"] == 5

    def test_unknown_user_is_404(self, client: TestClient, api_key_header: dict[str, str], api_v1_prefix: str) -> None:
        response = client.get(f"{api_v1_prefix}/users/{uuid4()}/transfer-export", headers=api_key_header)
        assert response.status_code == 404

    def test_needs_an_api_key(self, client: TestClient, db: Session, api_v1_prefix: str) -> None:
        user = _participant(db)
        response = client.get(f"{api_v1_prefix}/users/{user.id}/transfer-export")
        assert response.status_code == 401


class TestStartAndPoll:
    def test_one_job_per_user_and_the_key_is_not_kept(
        self,
        client: TestClient,
        api_key_header: dict[str, str],
        api_v1_prefix: str,
        mocker: MockerFixture,
    ) -> None:
        delay = mocker.patch("app.api.routes.v1.user_transfer.transfer_user.delay")
        users = [uuid4(), uuid4()]

        response = client.post(
            f"{api_v1_prefix}/users/transfers",
            headers=api_key_header,
            json={"source_url": f"{SOURCE}/", "source_api_key": "sk-source", "user_ids": [str(u) for u in users]},
        )

        assert response.status_code == 202
        jobs = response.json()["jobs"]
        assert [j["user_id"] for j in jobs] == [str(u) for u in users]
        assert all(j["status"] == "queued" and j["source_url"] == SOURCE for j in jobs)
        assert delay.call_count == 2
        assert delay.call_args_list[0].args == (jobs[0]["job_id"], SOURCE, "sk-source", str(users[0]))
        polled = client.get(f"{api_v1_prefix}/users/transfers/{jobs[0]['job_id']}", headers=api_key_header)
        assert polled.status_code == 200
        assert "sk-source" not in polled.text

    def test_unknown_job_is_404(self, client: TestClient, api_key_header: dict[str, str], api_v1_prefix: str) -> None:
        response = client.get(f"{api_v1_prefix}/users/transfers/{uuid4()}", headers=api_key_header)
        assert response.status_code == 404


class TestPull:
    def test_pulls_a_user_from_the_source_into_this_instance(self, db: Session, respx_mock: respx.MockRouter) -> None:
        user = _participant(db)
        body = b"".join(iter_export_gzip(iter_export_lines(db, user.id)))
        db.execute(delete(User).where(User.id == user.id))
        db.flush()
        route = respx_mock.get(export_url(SOURCE, user.id)).respond(200, content=body)

        result = pull_user(db, SOURCE, "sk-source", user.id)

        assert route.calls.last.request.headers["X-Open-Wearables-API-Key"] == "sk-source"
        assert result.complete
        samples = db.execute(select(SeriesSample.value).join(DataSource).where(DataSource.user_id == user.id)).all()
        assert len(samples) == 5

    def test_a_refusal_from_the_source_is_reported(self, db: Session, respx_mock: respx.MockRouter) -> None:
        user_id = uuid4()
        respx_mock.get(export_url(SOURCE, user_id)).respond(401, json={"detail": "bad key"})

        with pytest.raises(UpstreamError, match="401"):
            pull_user(db, SOURCE, "wrong", user_id)

    def test_the_task_records_done_with_the_counts(
        self, db: Session, respx_mock: respx.MockRouter, mocker: MockerFixture
    ) -> None:
        user = _participant(db)
        body = b"".join(iter_export_gzip(iter_export_lines(db, user.id)))
        db.execute(delete(User).where(User.id == user.id))
        db.flush()
        respx_mock.get(export_url(SOURCE, user.id)).respond(200, content=body)
        session = mocker.patch("app.integrations.celery.tasks.user_transfer_task.SessionLocal")
        session.return_value.__enter__.return_value = db
        job_id = str(uuid4())

        transfer_user.run(job_id, SOURCE, "sk-source", str(user.id))

        job = load_job(job_id)
        assert job is not None
        assert job["status"] == "done"
        assert job["result"]["tables"]["series_sample"]["inserted"] == 5
        assert "sk-source" not in str(job)


def test_an_export_on_an_engine_reads_one_snapshot(engine: Any) -> None:
    """Off the test's transaction, the export opens a REPEATABLE READ transaction of its own."""
    with Session(bind=engine) as outer, snapshot_session(outer) as snapshot:
        assert snapshot is not outer
        assert snapshot.execute(text("show transaction_isolation")).scalar() == "repeatable read"
