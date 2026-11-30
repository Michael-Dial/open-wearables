"""Tests for scripts/data_migrations/dedupe_connectionless_twins.py (fork)."""

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType

from sqlalchemy.orm import Session

from app.models import DataSource, EventRecord, HealthScore, User, WorkoutDetails
from app.schemas.enums import ProviderName
from tests.factories import (
    DataSourceFactory,
    EventRecordFactory,
    HealthScoreFactory,
    UserConnectionFactory,
    UserFactory,
    WorkoutDetailsFactory,
)

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "data_migrations" / "dedupe_connectionless_twins.py"
START = datetime(2026, 5, 12, 3, 32, tzinfo=timezone.utc)


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("dedupe_connectionless_twins", _SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


dedupe_twins = _load_module().dedupe_twins


def _sources(user: User, provider: ProviderName = ProviderName.OURA) -> tuple[DataSource, DataSource]:
    """The source stored before accounts, and the account's own source."""
    account = UserConnectionFactory(user=user, provider=provider.value)
    legacy = DataSourceFactory(user=user, provider=provider, source=provider.value, device_model="Oura Ring Gen4")
    linked = DataSourceFactory(
        user=user,
        provider=provider,
        source=provider.value,
        device_model="Oura Ring Gen 5",
        user_connection_id=account.id,
    )
    return legacy, linked


def _event(ds: DataSource, external_id: str | None, category: str = "sleep", hours: int = 0) -> EventRecord:
    start = START + timedelta(hours=hours)
    return EventRecordFactory(
        data_source=ds,
        category=category,
        type_="sleep_session" if category == "sleep" else "running",
        external_id=external_id,
        start_datetime=start,
        end_datetime=start + timedelta(hours=8),
    )


class TestDedupeConnectionlessTwins:
    def test_dry_run_changes_nothing(self, db: Session) -> None:
        legacy, linked = _sources(UserFactory())
        copy = _event(legacy, "night-1")
        _event(linked, "night-1")

        assert dedupe_twins(db, apply=False) == 1
        db.expire_all()

        assert db.get(EventRecord, copy.id) is not None

    def test_deletes_the_copy_without_an_account_and_keeps_the_accounts(self, db: Session) -> None:
        legacy, linked = _sources(UserFactory())
        copy = _event(legacy, "night-1")
        twin = _event(linked, "night-1")
        copy_id = copy.id

        assert dedupe_twins(db, apply=True) == 1
        db.expire_all()

        assert db.get(EventRecord, copy_id) is None
        assert db.get(EventRecord, twin.id) is not None

    def test_details_and_score_the_keeper_lacks_move_onto_it(self, db: Session) -> None:
        user = UserFactory()
        legacy, linked = _sources(user)
        copy = _event(legacy, "w-1", category="workout")
        twin = _event(linked, "w-1", category="workout")
        WorkoutDetailsFactory(event_record=copy, steps_count=4200)
        score = HealthScoreFactory(data_source=legacy, provider=ProviderName.OURA, event_record_id=copy.id)

        assert dedupe_twins(db, apply=True) == 1
        db.expire_all()

        assert db.get(WorkoutDetails, twin.id).steps_count == 4200
        assert db.get(HealthScore, score.id).event_record_id == twin.id

    def test_a_copy_without_a_twin_stays(self, db: Session) -> None:
        legacy, linked = _sources(UserFactory())
        lone = _event(legacy, "night-only-here")
        no_id = _event(legacy, None, hours=30)
        _event(linked, "another-night", hours=60)

        assert dedupe_twins(db, apply=True) == 0
        db.expire_all()

        assert db.get(EventRecord, lone.id) is not None
        assert db.get(EventRecord, no_id.id) is not None

    def test_never_matches_across_users_providers_or_categories(self, db: Session) -> None:
        user, other = UserFactory(), UserFactory()
        legacy, _ = _sources(user)
        _, others_linked = _sources(other)
        _, garmin_linked = _sources(user, ProviderName.GARMIN)
        copy = _event(legacy, "shared-id")
        _event(others_linked, "shared-id")
        _event(garmin_linked, "shared-id")
        workout_twin_source = DataSourceFactory(
            user=user,
            provider=ProviderName.OURA,
            source="oura",
            user_connection_id=UserConnectionFactory(user=user, provider="oura").id,
        )
        _event(workout_twin_source, "shared-id", category="workout")

        assert dedupe_twins(db, apply=True) == 0
        db.expire_all()

        assert db.get(EventRecord, copy.id) is not None
