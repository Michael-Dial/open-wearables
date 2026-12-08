"""Copying one user between instances: what arrives, what is left behind, and what refuses.

One test database plays both instances: a user is exported, deleted (every row of
theirs goes with them, by cascade), and the export is imported back. The rows that
come back must be the rows that left, under the same ids, minus exactly what the
export does not carry.
"""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from app.models import DataSource, PersonalRecord, SeriesSample, User, UserConnection
from app.schemas.auth.connection_status import ConnectionStatus
from app.services.user_transfer_service import (
    EXCLUDED_TABLES,
    TransferIncompleteError,
    TransferRefusedError,
    _user_scoped_tables,
    carried_tables,
    import_lines,
    iter_export_gzip,
    iter_export_lines,
    iter_gunzip_lines,
)
from app.utils.exceptions import ResourceNotFoundError
from tests.factories import (
    DataPointSeriesFactory,
    DataSourceFactory,
    EventRecordFactory,
    PersonalRecordFactory,
    SleepDetailsFactory,
    UserConnectionFactory,
    UserFactory,
)

T0 = datetime(2026, 11, 20, 3, 0, tzinfo=timezone.utc)


def _participant(db: Session) -> User:
    """A user with an OAuth connection, a phone connection, a night and a few samples."""
    user = UserFactory(external_user_id=f"p-{uuid4().hex[:6]}")
    PersonalRecordFactory(user=user)
    polar = UserConnectionFactory(user=user, provider="polar", account_type="reference")
    UserConnectionFactory(user=user, provider="apple", access_token=None, refresh_token=None, token_expires_at=None)
    strap = DataSourceFactory(user=user, provider="polar", user_connection_id=polar.id, device_model="H10")
    night = EventRecordFactory(data_source=strap, category="sleep", type="sleep", start_datetime=T0)
    SleepDetailsFactory(event_record=night)
    for second in range(5):
        DataPointSeriesFactory(
            data_source=strap,
            recorded_at=T0 + timedelta(seconds=second),
            value=Decimal("60.5") + second,
            provider_metadata={"provenance": "test"},
        )
    db.flush()
    return user


def _export(db: Session, user_id: UUID) -> list[dict[str, Any]]:
    return list(iter_export_lines(db, user_id))


def _rows(lines: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Table name -> rows as dicts, from an export."""
    columns: dict[str, list[str]] = {}
    out: dict[str, list[dict[str, Any]]] = {}
    for line in lines:
        if line["kind"] == "table":
            columns[line["table"]] = line["columns"]
            out[line["table"]] = []
        elif line["kind"] == "rows":
            out[line["table"]].extend(dict(zip(columns[line["table"]], r, strict=True)) for r in line["rows"])
    return out


def _delete_user(db: Session, user_id: UUID) -> None:
    db.execute(delete(User).where(User.id == user_id))
    db.flush()
    db.expire_all()


def _without(rows: dict[str, list[dict[str, Any]]], table: str, *columns: str) -> dict[str, list[str]]:
    """Each table's rows minus some columns, as a sorted list: an export states no row order."""
    return {
        name: sorted(
            json.dumps({k: v for k, v in r.items() if name != table or k not in columns}, sort_keys=True)
            for r in table_rows
        )
        for name, table_rows in rows.items()
    }


class TestRoundTrip:
    def test_every_row_comes_back_under_its_own_id(self, db: Session) -> None:
        user = _participant(db)
        before = _export(db, user.id)
        _delete_user(db, user.id)

        result = import_lines(db, before)

        after = _export(db, user.id)
        # The connection that held a vendor token comes back expired; nothing else differs.
        assert _without(_rows(after), "user_connection", "status") == _without(
            _rows(before), "user_connection", "status"
        )
        assert result.complete
        for name, stats in result.tables.items():
            assert stats.inserted == stats.sent, name
        assert result.tables["series_sample"].inserted == 5
        assert result.tables["sleep_details"].inserted == 1

    def test_a_rerun_writes_nothing_and_says_so(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        _delete_user(db, user.id)
        import_lines(db, lines)

        again = import_lines(db, lines)

        assert all(s.inserted == 0 for s in again.tables.values())
        assert again.tables["series_sample"].already_present == 5
        assert again.tables["user"].already_present == 1

    def test_only_this_users_rows_are_exported(self, db: Session) -> None:
        user = _participant(db)
        other = _participant(db)

        rows = _rows(_export(db, user.id))

        assert [r["id"] for r in rows["user"]] == [str(user.id)]
        other_sources = {
            str(i) for i in db.execute(select(DataSource.id).where(DataSource.user_id == other.id)).scalars()
        }
        assert not {r["data_source_id"] for r in rows["series_sample"]} & other_sources
        assert len(rows["series_sample"]) == 5

    def test_gzip_stream_round_trips(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)

        chunks = list(iter_export_gzip(lines))
        # Fed back in awkward pieces, as a network read would deliver them.
        blob = b"".join(chunks)
        pieces = [blob[i : i + 7] for i in range(0, len(blob), 7)]

        assert list(iter_gunzip_lines(pieces)) == lines

    def test_a_missing_user_is_not_found_before_anything_streams(self, db: Session) -> None:
        with pytest.raises(ResourceNotFoundError):
            iter_export_lines(db, uuid4())


class TestWhatIsNotCarried:
    def test_vendor_tokens_stay_behind_and_the_connection_waits_for_a_sign_in(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        exported = _rows(lines)["user_connection"]
        assert all("access_token" not in r and "refresh_token" not in r for r in exported)
        _delete_user(db, user.id)

        result = import_lines(db, lines)

        connections = {
            c.provider: c for c in db.execute(select(UserConnection).where(UserConnection.user_id == user.id)).scalars()
        }
        assert connections["polar"].access_token is None
        assert connections["polar"].refresh_token is None
        assert connections["polar"].status == ConnectionStatus.EXPIRED
        # The phone connection held no token; its first upload is what reactivates it anyway.
        assert connections["apple"].status == ConnectionStatus.ACTIVE
        assert result.connections_expired == 1

    def test_a_rerun_leaves_a_re_enrolled_connection_live(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        _delete_user(db, user.id)
        import_lines(db, lines)
        polar = db.execute(
            select(UserConnection).where(UserConnection.user_id == user.id, UserConnection.provider == "polar")
        ).scalar_one()
        polar.status = ConnectionStatus.ACTIVE
        polar.access_token = "target-token"
        db.flush()

        import_lines(db, lines)

        db.refresh(polar)
        assert polar.status == ConnectionStatus.ACTIVE
        assert polar.access_token == "target-token"

    def test_who_created_the_user_on_the_source_is_not_carried(self, db: Session) -> None:
        user = _participant(db)
        rows = _rows(_export(db, user.id))
        assert "created_by_api_key_id" not in rows["user"][0]
        assert "created_by_developer_id" not in rows["user"][0]

    def test_every_table_tied_to_a_user_is_carried_or_named_as_left_out(self) -> None:
        scoped = {t.name for t in _user_scoped_tables()}
        carried = {t.name for t in carried_tables()}
        assert scoped == carried | set(EXCLUDED_TABLES)
        assert not carried & set(EXCLUDED_TABLES)


class TestSeriesTypes:
    def test_ids_are_translated_by_code(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        heart_rate_id = next(int(i) for i, code in lines[0]["series_types"].items() if code == "heart_rate")
        _delete_user(db, user.id)
        # The source numbered heart rate 999.
        lines[0]["series_types"] = {"999": "heart_rate"}
        for line in lines:
            if line["kind"] == "table" and line["table"] == "series_sample":
                index = line["columns"].index("series_type_definition_id")
            if line["kind"] == "rows" and line["table"] == "series_sample":
                for row in line["rows"]:
                    row[index] = 999

        import_lines(db, lines)

        ids = set(
            db.execute(
                select(SeriesSample.series_type_definition_id).join(DataSource).where(DataSource.user_id == user.id)
            ).scalars()
        )
        assert ids == {heart_rate_id}

    def test_a_type_the_target_lacks_refuses_before_writing(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        _delete_user(db, user.id)
        lines[0]["series_types"]["12345"] = "not_a_type_here"

        with pytest.raises(TransferRefusedError, match="not_a_type_here"):
            import_lines(db, lines)

        assert db.get(User, user.id) is None


class TestRefusals:
    def test_differing_columns_are_named(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        _delete_user(db, user.id)
        for line in lines:
            if line["kind"] == "table" and line["table"] == "user":
                line["columns"] = [*line["columns"], "shoe_size"]

        with pytest.raises(TransferRefusedError, match="shoe_size"):
            import_lines(db, lines)
        assert db.get(User, user.id) is None

    def test_another_user_with_the_same_external_id_stops_the_import(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        external = user.external_user_id
        _delete_user(db, user.id)
        UserFactory(external_user_id=external)
        db.flush()

        with pytest.raises(TransferRefusedError, match="different user"):
            import_lines(db, lines)
        assert db.get(User, user.id) is None

    def test_not_an_export(self, db: Session) -> None:
        with pytest.raises(TransferRefusedError):
            import_lines(db, [{"kind": "header", "format": "something-else", "version": 1}])


class TestPartialStreams:
    def test_a_cut_stream_keeps_whole_tables_and_a_rerun_completes_it(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        _delete_user(db, user.id)
        cut = next(i for i, line in enumerate(lines) if line["kind"] == "table" and line["table"] == "event_record")

        with pytest.raises(TransferIncompleteError):
            import_lines(db, lines[:cut])
        assert db.get(User, user.id) is not None
        assert (
            db.execute(select(SeriesSample.value).join(DataSource).where(DataSource.user_id == user.id)).first() is None
        )

        result = import_lines(db, lines)

        assert result.complete
        assert result.tables["series_sample"].inserted == 5
        assert result.tables["user"].already_present == 1

    def test_a_count_that_does_not_match_is_incomplete(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        _delete_user(db, user.id)
        for line in lines:
            if line["kind"] == "end" and line["table"] == "series_sample":
                line["count"] += 1

        with pytest.raises(TransferIncompleteError, match="series_sample"):
            import_lines(db, lines)
        assert (
            db.execute(select(SeriesSample.value).join(DataSource).where(DataSource.user_id == user.id)).first() is None
        )


class TestDisplacedRows:
    def test_a_row_the_target_holds_under_another_id_is_counted_not_duplicated(self, db: Session) -> None:
        user = _participant(db)
        lines = _export(db, user.id)
        _delete_user(db, user.id)
        import_lines(db, lines)
        record = db.execute(select(PersonalRecord).where(PersonalRecord.user_id == user.id)).scalar_one()
        # The target's own personal record for this user, under an id of its own.
        db.delete(record)
        db.flush()
        db.add(PersonalRecord(id=uuid4(), user_id=user.id))
        db.flush()

        result = import_lines(db, lines)

        assert result.tables["personal_record"].displaced == 1
        assert result.tables["personal_record"].inserted == 0

    def test_a_sample_already_on_the_target_is_present_not_displaced(self, db: Session) -> None:
        """A sample has no id: its source, type and second are what it is."""
        user = _participant(db)
        lines = _export(db, user.id)
        _delete_user(db, user.id)
        import_lines(db, lines)

        result = import_lines(db, lines)

        assert result.tables["series_sample"].already_present == 5
        assert result.tables["series_sample"].displaced == 0


def test_more_rows_than_one_statement_can_bind(db: Session) -> None:
    """6,000 samples x 12 columns is more parameters than one INSERT may carry."""
    user = _participant(db)
    source = db.execute(select(DataSource).where(DataSource.user_id == user.id)).scalar_one()
    heart_rate = db.execute(select(SeriesSample.series_type_definition_id).limit(1)).scalar_one()
    db.execute(
        insert(SeriesSample),
        [
            {
                "data_source_id": source.id,
                "series_type_definition_id": heart_rate,
                "recorded_at": T0 + timedelta(minutes=1, seconds=i),
                "value": Decimal(60),
            }
            for i in range(6000)
        ],
    )
    db.flush()
    lines = _export(db, user.id)
    _delete_user(db, user.id)

    result = import_lines(db, lines)

    assert result.tables["series_sample"].inserted == 6005
