"""Fork: a backfill waiting on the manual data source merge says so, instead of skipping quietly."""

from pytest_mock import MockerFixture
from sqlalchemy.orm import Session

from app.integrations.celery.tasks import aggregate_backfill_task
from app.integrations.celery.tasks.aggregate_backfill_task import run_aggregate_backfill


def test_waiting_for_the_merge_logs_an_alert_naming_the_script(db: Session, mocker: MockerFixture) -> None:
    mocker.patch.object(aggregate_backfill_task, "SessionLocal", return_value=mocker.MagicMock(__enter__=lambda _: db))
    mocker.patch.object(aggregate_backfill_task.aggregate_backfill_service, "is_done", return_value=False)
    run = mocker.patch.object(aggregate_backfill_task.aggregate_backfill_service, "run")
    warning = mocker.patch.object(aggregate_backfill_task.logger, "warning")

    assert run_aggregate_backfill() == {"skipped": "waiting_for_data_source_merge"}

    run.assert_not_called()
    [call] = warning.call_args_list
    assert call.kwargs["alert"] is True
    assert "merge_duplicate_data_sources" in call.kwargs["command"]
