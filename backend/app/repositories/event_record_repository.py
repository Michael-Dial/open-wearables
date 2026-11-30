import contextlib
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import UUID as SQL_UUID
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Date,
    Integer,
    Interval,
    String,
    and_,
    asc,
    case,
    cast,
    delete,
    desc,
    func,
    literal_column,
    select,
    text,
    tuple_,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, aliased, defer, selectinload

from app.config import settings
from app.constants.devices_map.device_types import APPLE_SOURCE_APP_PREFIX, is_apple_own_source
from app.constants.series_types.workout_detail_stats import WORKOUT_DETAIL_STATS, WORKOUT_PROVIDER_METRICS
from app.database import DbSession
from app.integrations.rollup_queue import mark_dirty_days
from app.models import (
    DataSource,
    EventRecord,
    EventRecordAggregate,
    HealthScore,
    SeriesSample,
    SleepDetails,
    WorkoutDetails,
)
from app.repositories.data_source_repository import SOURCE_ID_FIELDS, DataSourceRepository
from app.repositories.data_type_coverage_repository import data_type_coverage_repository
from app.repositories.health_score_repository import HealthScoreRepository
from app.repositories.local_day import utc_midnight
from app.repositories.repositories import (
    CrudRepository,
    SourceRanking,
    platform_conditions,
    source_filter_conditions,
    utc_bucket_start,
)
from app.schemas.data_type_coverage import CoverageSpan
from app.schemas.enums import (
    ComputedBy,
    EventCategory,
    ProviderName,
    SeriesType,
    TimelineBucket,
    get_series_type_id,
)
from app.schemas.enums.aggregation_method import get_aggregation_method
from app.schemas.model_crud.activities import (
    EventRecordCreate,
    EventRecordQueryParams,
    EventRecordUpdate,
    StatColumn,
)
from app.schemas.sync_status import DataTypeKind
from app.utils.connection_context import get_active_connection_id
from app.utils.dates import local_date
from app.utils.pagination import decode_cursor

if TYPE_CHECKING:
    # Annotation only: the rule lives in the service layer and hands the plan down, so
    # this layer stays a query builder.
    from app.services.sources.relay_dedup import RelayDedupPlan

# Identity tuple: (user_id, device_model, source)


def _relay_conditions(relay_plan: "RelayDedupPlan | None") -> list[ColumnElement[bool]]:
    """Records a daily aggregate must not count, or nothing when the rule is off.

    Keyed by category and bounded by the span the direct route covers, exactly as the
    record listings apply it, so a summary and the sessions behind it agree.
    """
    if relay_plan is None:
        return []
    return relay_plan.conditions(
        EventRecord.data_source_id,
        key_column=EventRecord.category,
        timestamp_column=EventRecord.start_datetime,
    )


def _nap_condition(is_nap: bool) -> ColumnElement[bool]:
    """Match sleep records by nap flag; a missing detail row or NULL flag counts as main sleep."""
    flagged_nap = EventRecord.sleep_detail.has(SleepDetails.is_nap.is_(True))
    return flagged_nap if is_nap else ~flagged_nap


# Categories a bulk insert matches on external_id before the time window
_EXTERNAL_ID_CATEGORIES = frozenset({EventCategory.WORKOUT, EventCategory.SLEEP})


# What the user's other devices recorded inside a sleep, for the series the sleep's own device has no value of:
# a sleep logged by an app while a watch measured the night.
# Only the (sleep, series) pairs the sleep lacks: the sleep's own device's readings inside it (rolled up within
# 15 minutes, until then only samples), else the user's other devices'. Scalar subqueries, so the second is read
# only where the first is empty, each one index range: joined plainly, the planner hashes the whole sample table.
#
# Fork: the two kinds of answer are read apart, not coalesced into one, so a summary can say which it reports and
# show the other beside it: OW's mean of the device's samples with how many there were (`need_samples`, for the
# sleeps no rollup has reached yet), and the provider's day value (`need_day`, for the sleeps the provider sent no
# value of its own). A mean over the last fifty minutes of a night and the provider's whole-night figure are
# different numbers, and once coalesced nothing showed which one a night carried.
_NIGHT_FROM_SAMPLES = text("""
    SELECT m.record_id, m.type_id, own.avg AS sample_avg, own.n AS sample_count,
        CASE WHEN m.need_day THEN coalesce(
            -- A day value the provider sent at an instant inside the sleep (Oura's SpO2 at 00:00 UTC).
            (SELECT avg(coalesce(a.avg, a.last)) FROM series_aggregate a
             WHERE a.data_source_id = er.data_source_id AND a.series_type_definition_id = m.type_id
                AND a.period_kind = 'day' AND a.computed_by = 'provider'
                AND a.period_start >= er.start_datetime AND a.period_start <= er.end_datetime),
            -- Fork: else the provider's day value for the day the sleep ended in (its wake-up day). Oura files its
            -- daily SpO2, Google its nightly HRV and providers their resting HR under that day, stamped at a day
            -- boundary that for anyone west of UTC falls before the sleep starts, so the clause above never sees it.
            (SELECT avg(coalesce(a.avg, a.last)) FROM series_aggregate a
             WHERE a.data_source_id = er.data_source_id AND a.series_type_definition_id = m.type_id
                AND a.period_kind = 'day' AND a.computed_by = 'provider'
                AND a.period_start <= er.end_datetime AND a.period_end > er.end_datetime)
        ) END AS day_avg,
        -- Fork: a day value the provider writes as a SAMPLE, for the local day the sleep ended in. Apple writes one
        -- RestingHeartRate sample a day, stamped minutes after local midnight, so it lands inside the sleep only
        -- when the person fell asleep before midnight; read for the series in _DAY_VALUE_SAMPLES only.
        CASE WHEN m.need_day_sample THEN (
            SELECT avg(s.value) FROM series_sample s
            WHERE s.data_source_id = er.data_source_id AND s.series_type_definition_id = m.type_id
                AND s.is_daily_total IS NOT TRUE
                AND s.recorded_at >= wake.midnight AND s.recorded_at < wake.midnight + interval '1 day'
        ) END AS day_sample_avg
        -- Fork: no fallback to the user's other data sources. Averaging another device's samples into this night
        -- made an Oura night report a Whoop HRV, and with two accounts on one provider another person's device;
        -- a night whose own source recorded nothing reports nothing.
    FROM unnest(
        CAST(:record_ids AS uuid[]), CAST(:type_ids AS integer[]),
        CAST(:need_samples AS boolean[]), CAST(:need_day AS boolean[]), CAST(:need_day_sample AS boolean[])
    ) AS m(record_id, type_id, need_samples, need_day, need_day_sample)
    JOIN event_record er ON er.id = m.record_id
    -- The UTC instant of local midnight on the day the sleep ended, by the sleep's own offset (UTC without one).
    CROSS JOIN LATERAL (
        SELECT (
            date_trunc('day', (er.end_datetime AT TIME ZONE 'UTC')
                + CAST(coalesce(er.zone_offset, '+00:00') AS interval))
            - CAST(coalesce(er.zone_offset, '+00:00') AS interval)
        ) AT TIME ZONE 'UTC' AS midnight
    ) wake
    -- Lateral, so it stays one index range per row: joined plainly, the planner hashes the whole sample table.
    LEFT JOIN LATERAL (
        SELECT avg(s.value) AS avg, count(*) AS n FROM series_sample s
        WHERE m.need_samples AND s.data_source_id = er.data_source_id AND s.series_type_definition_id = m.type_id
            AND s.recorded_at >= er.start_datetime AND s.recorded_at <= er.end_datetime
            AND s.is_daily_total IS NOT TRUE
    ) own ON true
""")

# A night's physiology in a sleep summary, by the key its row carries.
_SLEEP_PHYSIOLOGY = {
    "avg_hr": SeriesType.heart_rate,
    # Fork: providers that report a resting HR file it as its own series (Oura reports a READINESS
    # score, Garmin no recovery score), so read it here for every provider that records one.
    "avg_resting_hr": SeriesType.resting_heart_rate,
    "avg_hrv_sdnn": SeriesType.heart_rate_variability_sdnn,
    "avg_hrv_rmssd": SeriesType.heart_rate_variability_rmssd,
    "avg_resp": SeriesType.respiratory_rate,
    "avg_spo2": SeriesType.oxygen_saturation,
}

# Fork: the series whose provider day value is a figure for the night, so it outranks OW's mean of the night's
# samples: Google's daily HRV, respiratory rate and SpO2 are computed over the main sleep, Garmin's HRV day value
# is lastNightAvg, Oura's daily SpO2 is the night's average, a resting HR is a day concept the provider owns.
# Heart rate is not among them: a provider's heart_rate day value (Google's daily rollUp) is a 24-hour mean, so
# for it OW's mean of the sleep's samples stays first and the day value is only the last resort, as before.
_NIGHTLY_DAY_VALUE = frozenset(
    {
        SeriesType.resting_heart_rate,
        SeriesType.heart_rate_variability_sdnn,
        SeriesType.heart_rate_variability_rmssd,
        SeriesType.respiratory_rate,
        SeriesType.oxygen_saturation,
    }
)


# Fork: series a provider writes as one sample per day rather than as a day aggregate, read for the sleep's wake-up
# day when the sleep holds no sample of its own. Apple's RestingHeartRate is stamped minutes after local midnight
# (an Ultra 4, 2026-10-20 to 10-26: 00:00:42 to 00:05:16), so a night that began after it had no resting HR at all
# and one that began before it had one - the same watch, "sometimes". It is Apple's daily figure, not a mean of the
# night, so it is reported as the provider's day value; a sample inside the sleep still comes first, as before.
_DAY_VALUE_SAMPLES = frozenset({SeriesType.resting_heart_rate})


def _weighted(values: list[tuple[float, int]]) -> float | None:
    """A night's value from its main sleeps' values, weighted by sleep length."""
    total = sum(weight for _, weight in values)
    return sum(value * weight for value, weight in values) / total if values else None


def _session_stat(series_type: SeriesType, stat: StatColumn, computed_by: ComputedBy) -> ColumnElement:
    """One statistic of the outer query's event record, from event_record_aggregate."""
    return (
        select(getattr(EventRecordAggregate, stat))
        .where(
            EventRecordAggregate.record_id == EventRecord.id,
            EventRecordAggregate.series_type_definition_id == get_series_type_id(series_type),
            EventRecordAggregate.computed_by == computed_by,
        )
        .scalar_subquery()
    )


def _session_sum(series_type: SeriesType) -> ColumnElement:
    """A workout's total of a series: the provider's, else ours from the workout's samples."""
    return func.coalesce(
        _session_stat(series_type, "sum", ComputedBy.PROVIDER),
        _session_stat(series_type, "sum", ComputedBy.OPEN_WEARABLES),
    )


def _first(*values: Decimal | None) -> Decimal | None:
    return next((value for value in values if value is not None), None)


def workout_energy() -> ColumnElement:
    """A workout's calories: the provider's in its declared series, else the provider's figure whose series is
    not established yet (workout_details.energy_burned), else ours from the workout's own energy samples."""
    return func.coalesce(
        _session_stat(SeriesType.total_energy, "sum", ComputedBy.PROVIDER),
        _session_stat(SeriesType.active_energy, "sum", ComputedBy.PROVIDER),
        WorkoutDetails.energy_burned,
        _session_stat(SeriesType.active_energy, "sum", ComputedBy.OPEN_WEARABLES),
    )


class EventRecordRepository(
    CrudRepository[EventRecord, EventRecordCreate, EventRecordUpdate],
):
    def __init__(self, model: type[EventRecord]):
        super().__init__(model)
        self.data_source_repo = DataSourceRepository()

    def _build_creation(self, db_session: DbSession, creator: EventRecordCreate) -> tuple[UUID, EventRecord]:
        """Resolve the data source and build the ORM object without touching the session."""
        if creator.data_source_id:
            data_source_id = creator.data_source_id
        else:
            provider = self.data_source_repo.infer_provider_from_source(creator.source)
            if creator.provider:
                with contextlib.suppress(ValueError):
                    provider = ProviderName(creator.provider)
            data_source = self.data_source_repo.ensure_data_source(
                db_session,
                user_id=creator.user_id,
                provider=provider,
                user_connection_id=creator.user_connection_id,
                device_model=creator.device_model,
                source=creator.source,
                software_version=creator.software_version,
                original_source_name=creator.source,
                identity_claims=creator.identity_claims,
                recorded_at=creator.start_datetime,
                reported_type=creator.device_type,
                provider_device_id=creator.provider_device_id,
                source_app_id=creator.source_app_id,
                device_manufacturer=creator.device_manufacturer,
            )
            data_source_id = data_source.id

        creation_data = creator.model_dump()
        creation_data["data_source_id"] = data_source_id
        for redundant_key in (
            "user_id",
            "source",
            "device_model",
            "provider",
            "user_connection_id",
            "software_version",
            # Consumed by ensure_data_source above; never a column on event_record.
            "identity_claims",
            # Consumed by ensure_data_source above (the platform's reported type).
            "device_type",
        ):
            creation_data.pop(redundant_key, None)
        for redundant_key in SOURCE_ID_FIELDS:
            creation_data.pop(redundant_key, None)
        return data_source_id, self.model(**creation_data)

    def overlapping_workout_on_same_source(self, db_session: DbSession, creator: EventRecordCreate) -> bool:
        """Whether another workout already sits on the data source *creator* would land on,
        overlapping it in time.

        Two activities that overlap on one data source share its time series, and a
        sample from one overwrites the other's at every second they both have. A device
        records one activity at a time, so an overlap on one source means two recorders
        the source cannot tell apart (two device-less uploads, two units of one model).
        Resolves the source the way create does, which creates it if it is new.
        """
        data_source_id, _ = self._build_creation(db_session, creator)
        query = db_session.query(self.model.id).filter(
            self.model.data_source_id == data_source_id,
            self.model.category == creator.category,
            self.model.start_datetime < creator.end_datetime,
            self.model.end_datetime > creator.start_datetime,
        )
        if creator.external_id is not None:
            query = query.filter(self.model.external_id.is_distinct_from(creator.external_id))
        return db_session.query(query.exists()).scalar() or False

    def overlapping_provider_workout_ids(
        self,
        db_session: DbSession,
        user_id: UUID,
        provider: str,
        start: datetime,
        end: datetime,
    ) -> list[str | None]:
        """External ids of the user's *provider* workouts overlapping [start, end).

        Across every source of the provider, unlike ``overlapping_workout_on_same_source``:
        two feeds of one provider can name the same watch differently and so land one
        session on two sources.
        """
        rows = (
            db_session.query(self.model.external_id)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(
                DataSource.user_id == user_id,
                DataSource.provider == provider,
                self.model.category == EventCategory.WORKOUT,
                self.model.start_datetime < end,
                self.model.end_datetime > start,
            )
            .all()
        )
        return [row.external_id for row in rows]

    def account_for(self, db_session: DbSession, creator: EventRecordCreate) -> UUID | None:
        """The account ``_build_creation`` will file *creator* under, without creating anything.

        A record naming its data source belongs to that source's account; otherwise it
        takes the one it carries, else the one the unit of work bound, which is where
        ``ensure_data_source`` looks too. None is a one-time import.
        """
        if creator.data_source_id:
            data_source = db_session.get(DataSource, creator.data_source_id)
            return data_source.user_connection_id if data_source is not None else None
        return creator.user_connection_id or get_active_connection_id()

    def _fetch_existing(
        self, db_session: DbSession, data_source_id: UUID, start: datetime, end: datetime
    ) -> EventRecord | None:
        return (
            db_session.query(self.model)
            .filter(
                self.model.data_source_id == data_source_id,
                self.model.category != EventCategory.MEAL,
                self.model.start_datetime == start,
                self.model.end_datetime == end,
            )
            .one_or_none()
        )

    def _external_key(self, creator: EventRecordCreate) -> tuple[UUID, str, str, UUID | None, str] | None:
        """The user, provider, category, account and external_id that identify a workout or sleep across deliveries.

        Fork: the account is part of the key. Two accounts of one provider are two recorders, and an
        id one of them shares with the other (Polar files a night under its bare date) must never
        retime or replace the other's record.
        """
        if creator.category not in _EXTERNAL_ID_CATEGORIES or not creator.external_id or not creator.user_id:
            return None
        provider = self.data_source_repo.provider_of(creator).value
        account = creator.user_connection_id or get_active_connection_id()
        return creator.user_id, provider, creator.category, account, creator.external_id

    def _fetch_by_external_id(
        self, db_session: DbSession, creators: list[EventRecordCreate]
    ) -> dict[UUID, EventRecord]:
        """Creator id -> newest stored record of its user, provider, category and account with its external_id."""
        keys = {key: creator.id for creator in creators if (key := self._external_key(creator))}
        if not keys:
            return {}
        source_ids = select(DataSource.id).where(
            DataSource.user_id.in_({user_id for user_id, _, _, _, _ in keys}),
            DataSource.provider.in_({provider for _, provider, _, _, _ in keys}),
        )
        rows = (
            db_session.query(self.model, DataSource.user_id, DataSource.provider, DataSource.user_connection_id)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(
                self.model.data_source_id.in_(source_ids.scalar_subquery()),
                self.model.category.in_({category for _, _, category, _, _ in keys}),
                self.model.external_id.in_({external_id for _, _, _, _, external_id in keys}),
            )
            .order_by(self.model.created_at.desc())
        )
        found: dict[UUID, EventRecord] = {}
        for record, user_id, provider, account in rows:
            provider_value = str(getattr(provider, "value", provider))
            if creator_id := keys.get((user_id, provider_value, record.category, account, record.external_id)):
                found.setdefault(creator_id, record)
        return found

    def _refresh_from(
        self, db_session: DbSession, record: EventRecord, creator: EventRecordCreate
    ) -> EventRecord | None:
        """Update a stored workout or sleep to the newest delivery's times and type.

        If another copy already holds those times, that copy is returned instead. If a record under another
        external_id holds them, the delivery is not stored, like an insert that conflicts: None.
        """
        fields = ("type", "duration_seconds", "start_datetime", "end_datetime", "zone_offset")
        updates = {field: value for field in fields if (value := getattr(creator, field)) is not None}
        if all(getattr(record, field) == value for field, value in updates.items()):
            return record
        old_end = record.end_datetime
        old_days = local_days(record.data_source_id, record.start_datetime, record.end_datetime, record.zone_offset)
        nested = db_session.begin_nested()
        try:
            for field, value in updates.items():
                setattr(record, field, value)
            db_session.flush()
            nested.commit()
        except IntegrityError:
            nested.rollback()
            db_session.refresh(record)
            holder = self._fetch_existing(
                db_session, record.data_source_id, creator.start_datetime, creator.end_datetime
            )
            return holder if holder is not None and holder.external_id == record.external_id else None
        if record.category == EventCategory.SLEEP and record.end_datetime != old_end:
            # The provider's sleep score sits at the night's end, so the one at the old end would stay as a second
            HealthScoreRepository(HealthScore).drop_provider_sleep_score(db_session, record.data_source_id, old_end)
        self._record_coverage(db_session, [(record.data_source_id, creator)])
        mark_dirty_days(
            db_session,
            [
                *old_days,
                *local_days(record.data_source_id, record.start_datetime, record.end_datetime, record.zone_offset),
            ],
        )
        return record

    def get_by_external_ids(
        self, db_session: DbSession, user_id: UUID, external_ids: Iterable[str], provider: str | None = None
    ) -> dict[str, EventRecord]:
        """The user's records carrying these provider ids, in one query, by external id."""
        ids = list({external_id for external_id in external_ids if external_id})
        if not ids:
            return {}
        query = (
            db_session.query(self.model)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user_id, self.model.external_id.in_(ids))
        )
        if provider is not None:
            query = query.filter(DataSource.provider == provider)
        return {record.external_id: record for record in query if record.external_id}

    def sleep_windows(
        self,
        db_session: DbSession,
        user_id: UUID,
        start: datetime,
        end: datetime,
        provider: str,
        user_connection_id: UUID | None = None,
    ) -> list[tuple[datetime, datetime]]:
        """Start and end of the user's sleep sessions from this provider that overlap [start, end].

        Fork: with ``user_connection_id``, only that account's sessions: a second account's night at
        the same time is another device's, and must not stand in for this one's.
        """
        rows = (
            db_session.query(self.model.start_datetime, self.model.end_datetime)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(
                DataSource.user_id == user_id,
                DataSource.provider == provider,
                *([DataSource.user_connection_id == user_connection_id] if user_connection_id else []),
                self.model.category == EventCategory.SLEEP,
                self.model.start_datetime < end,
                self.model.end_datetime > start,
            )
            .all()
        )
        return [(row.start_datetime, row.end_datetime) for row in rows]

    def main_sleep_ended_before(
        self, db_session: DbSession, user_id: UUID, at: datetime, within: timedelta, provider: str
    ) -> EventRecord | None:
        """The user's latest main sleep from this provider that ended at most ``within`` before ``at``."""
        return (
            db_session.query(self.model)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(
                DataSource.user_id == user_id,
                DataSource.provider == provider,
                self.model.category == EventCategory.SLEEP,
                _nap_condition(False),
                self.model.end_datetime <= at,
                self.model.end_datetime > at - within,
            )
            .order_by(self.model.end_datetime.desc())
            .first()
        )

    def get_by_external_id(
        self,
        db_session: DbSession,
        user_id: UUID,
        external_id: str,
        source: str | None = None,
        provider: str | None = None,
    ) -> EventRecord | None:
        """Find a single EventRecord by its provider-assigned external_id."""
        query = (
            db_session.query(self.model)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user_id, self.model.external_id == external_id)
        )
        if source is not None:
            query = query.filter(DataSource.source == source)
        if provider is not None:
            query = query.filter(DataSource.provider == provider)
        return query.one_or_none()

    def delete_by_external_id(
        self,
        db_session: DbSession,
        user_id: UUID,
        external_id: str,
        source: str | None = None,
        provider: str | None = None,
    ) -> int:
        """Delete EventRecord(s) matching external_id for a user in a single query.

        Returns the number of rows deleted.
        """
        source_ids_query = db_session.query(DataSource.id).filter(DataSource.user_id == user_id)
        if source is not None:
            source_ids_query = source_ids_query.filter(DataSource.source == source)
        if provider is not None:
            source_ids_query = source_ids_query.filter(DataSource.provider == provider)

        deleted = db_session.execute(
            delete(self.model)
            .where(
                self.model.external_id == external_id,
                self.model.data_source_id.in_(source_ids_query.scalar_subquery()),
            )
            .returning(self.model.data_source_id, self.model.category)
        ).all()
        if deleted:
            # Coverage (upstream #1597) can only narrow from what is still held.
            providers = {
                source_id: str(getattr(source_provider, "value", source_provider))
                for source_id, source_provider in db_session.execute(
                    select(DataSource.id, DataSource.provider).where(
                        DataSource.id.in_({row.data_source_id for row in deleted})
                    )
                )
            }
            data_type_coverage_repository.refresh_events(
                db_session, [(user_id, providers[row.data_source_id], row.category) for row in deleted]
            )
        db_session.commit()
        return len(deleted)

    def create(self, db_session: DbSession, creator: EventRecordCreate) -> EventRecord:
        if existing := self._fetch_by_external_id(db_session, [creator]).get(creator.id):
            record = self._refresh_from(db_session, existing, creator)
            db_session.commit()
            if record is None:
                # Like an insert that conflicts, the record holding those times stands for the delivery
                record = self._fetch_existing(
                    db_session, existing.data_source_id, creator.start_datetime, creator.end_datetime
                )
            return record or existing
        data_source_id, creation = self._build_creation(db_session, creator)
        try:
            db_session.add(creation)
            self._record_coverage(db_session, [(data_source_id, creator)])
            mark_dirty_days(
                db_session,
                local_days(data_source_id, creator.start_datetime, creator.end_datetime, creator.zone_offset),
            )
            db_session.commit()
            db_session.refresh(creation)
            return creation
        except IntegrityError:
            db_session.rollback()
            if existing := self._fetch_by_external_id(db_session, [creator]).get(creator.id) or self._fetch_existing(
                db_session, data_source_id, creation.start_datetime, creation.end_datetime
            ):
                return existing
            raise

    def create_and_flush(self, db_session: DbSession, creator: EventRecordCreate) -> EventRecord:
        """Like create() but flushes instead of committing; caller is responsible for the commit.

        Uses a savepoint for IntegrityError handling so a conflict rolls back only
        the INSERT and leaves the outer transaction intact.
        """
        data_source_id, creation = self._build_creation(db_session, creator)
        nested = db_session.begin_nested()
        try:
            db_session.add(creation)
            db_session.flush()
            nested.commit()
        except IntegrityError:
            nested.rollback()
            if existing := self._fetch_existing(
                db_session, data_source_id, creation.start_datetime, creation.end_datetime
            ):
                return existing
            raise
        self._record_coverage(db_session, [(data_source_id, creator)])
        mark_dirty_days(
            db_session, local_days(data_source_id, creator.start_datetime, creator.end_datetime, creator.zone_offset)
        )
        return creation

    def _resolve_values(self, db_session: DbSession, creators: list[EventRecordCreate]) -> list[dict]:
        """Resolve data sources in batch and build event_record row values.

        Fork: through ``resolve_bulk_data_sources``, per record rather than per identity, so
        two accounts with one provider never share a source and a record with no device
        takes the account's dated device history at its own start. Meals (upstream) go
        through the same resolver.
        """
        source_ids = self.data_source_repo.resolve_bulk_data_sources(db_session, creators, lambda c: c.start_datetime)

        values_list = []
        for creator, source_id in zip(creators, source_ids, strict=True):
            if not source_id:
                continue

            values_list.append(
                {
                    "id": creator.id,
                    "external_id": creator.external_id,
                    "data_source_id": source_id,
                    "category": creator.category,
                    "type": creator.type,
                    "source_name": creator.source_name,
                    "duration_seconds": creator.duration_seconds,
                    "start_datetime": creator.start_datetime,
                    "end_datetime": creator.end_datetime,
                    "zone_offset": creator.zone_offset,
                }
            )
        return values_list

    def bulk_create(
        self,
        db_session: DbSession,
        creators: list[EventRecordCreate],
    ) -> dict[UUID, UUID]:
        """Insert non-meal records, skipping existing ones. Meals go through bulk_upsert_meals.

        Returns creator id -> stored record id, for the records inserted and the ones matched on external_id.
        """
        if not creators:
            return {}

        # Several deliveries of one workout or sleep in a batch: the last stands for all, the earlier ones map to it
        latest = {key: creator.id for creator in creators if (key := self._external_key(creator))}
        copies = {
            creator.id: latest[key]
            for creator in creators
            if (key := self._external_key(creator)) and latest[key] != creator.id
        }
        creators = [creator for creator in creators if creator.id not in copies]

        # Records already stored under their external_id take the newest delivery instead of inserting
        creators_by_id = {creator.id: creator for creator in creators}
        refreshed = {
            creator_id: self._refresh_from(db_session, record, creators_by_id[creator_id])
            for creator_id, record in self._fetch_by_external_id(db_session, creators).items()
        }
        stored = {creator_id: record.id for creator_id, record in refreshed.items() if record is not None}
        values_list = self._resolve_values(db_session, [c for c in creators if c.id not in refreshed])

        # Batch insert with ON CONFLICT DO NOTHING
        # Chunk to stay under PostgreSQL's 65535 parameter limit (10 params/row → max ~6553 rows)
        chunk_size = 6_500
        inserted_ids: set[UUID] = set()
        for i in range(0, len(values_list), chunk_size):
            chunk = values_list[i : i + chunk_size]
            stmt = (
                insert(self.model)
                .values(chunk)
                .on_conflict_do_nothing(
                    index_elements=["data_source_id", "start_datetime", "end_datetime"],
                    index_where=text(f"category <> '{EventCategory.MEAL}'"),
                )
            )
            result = db_session.execute(stmt.returning(self.model.id))
            inserted_ids.update(row[0] for row in result.fetchall())

        creators_by_id = {c.id: c for c in creators}
        self._record_coverage(
            db_session,
            [
                (values["data_source_id"], creators_by_id[values["id"]])
                for values in values_list
                if values["id"] in inserted_ids and values["id"] in creators_by_id
            ],
        )
        mark_dirty_days(
            db_session,
            (
                day
                for values in values_list
                if values["id"] in inserted_ids
                for day in local_days(
                    values["data_source_id"], values["start_datetime"], values["end_datetime"], values["zone_offset"]
                )
            ),
        )
        # NOTE: Caller should commit - allows batching multiple operations

        stored |= {record_id: record_id for record_id in inserted_ids}
        return stored | {copy: stored[last] for copy, last in copies.items() if last in stored}

    @staticmethod
    def _record_coverage(db_session: DbSession, records: list[tuple[UUID, EventRecordCreate]]) -> None:
        """Widen what we hold per event category (upstream #1597), in the caller's transaction.

        Keyed by the provider each record's data source resolved to, read from the
        source itself. Coverage is per (user, provider), not per account.
        """
        records = [(source_id, creator) for source_id, creator in records if creator.category]
        if not records:
            return
        owners = {
            row.id: (row.user_id, str(getattr(row.provider, "value", row.provider)))
            for row in db_session.query(DataSource.id, DataSource.user_id, DataSource.provider)
            .filter(DataSource.id.in_({source_id for source_id, _ in records}))
            .all()
        }
        data_type_coverage_repository.record(
            db_session,
            (
                CoverageSpan(
                    user_id=owners[source_id][0],
                    provider=owners[source_id][1],
                    data_type=creator.category,
                    kind=DataTypeKind.EVENT,
                    start=creator.start_datetime,
                    end=creator.end_datetime,
                )
                for source_id, creator in records
                if source_id in owners
            ),
        )

    def bulk_upsert_meals(
        self,
        db_session: DbSession,
        creators: list[EventRecordCreate],
    ) -> dict[UUID, tuple[UUID, bool]]:
        """Insert or update meals by (data source, external_id). Returns {creator id: (record id, is_inserted)}."""
        values_by_key: dict[tuple[UUID, str], tuple[EventRecordCreate, dict]] = {}
        resolved = self._resolve_values(db_session, [c for c in creators if c.external_id])
        creators_by_id = {c.id: c for c in creators}
        for values in resolved:
            values_by_key[(values["data_source_id"], values["external_id"])] = (creators_by_id[values["id"]], values)
        if not values_by_key:
            return {}

        result: dict[UUID, tuple[UUID, bool]] = {}
        entries = list(values_by_key.values())
        chunk_size = 6_500
        for i in range(0, len(entries), chunk_size):
            chunk = entries[i : i + chunk_size]
            stmt = insert(self.model).values([values for _, values in chunk])
            stmt = stmt.on_conflict_do_update(
                index_elements=["data_source_id", "external_id"],
                index_where=text(f"category = '{EventCategory.MEAL}'"),
                set_={
                    column: stmt.excluded[column]
                    for column in (
                        "type",
                        "source_name",
                        "duration_seconds",
                        "start_datetime",
                        "end_datetime",
                        "zone_offset",
                    )
                },
            ).returning(
                self.model.id,
                self.model.data_source_id,
                self.model.external_id,
                literal_column("xmax = 0").label("is_inserted"),
            )
            stored = {
                (row.data_source_id, row.external_id): (row.id, row.is_inserted)
                for row in db_session.execute(stmt).fetchall()
            }
            for creator, values in chunk:
                result[creator.id] = stored[(values["data_source_id"], values["external_id"])]
        db_session.flush()
        self._record_coverage(db_session, [(values["data_source_id"], creator) for creator, values in entries])
        return result

    def get_record_with_details(
        self,
        db_session: DbSession,
        record_id: UUID,
        category: EventCategory,
    ) -> EventRecord | None:
        return (
            db_session.query(EventRecord)
            .options(*[selectinload(r) for r in EventRecord.detail_relationship(category)])
            .filter(EventRecord.id == record_id, EventRecord.category == category)
            .first()
        )

    @staticmethod
    def _record_filters(
        query_params: EventRecordQueryParams,
        user_id: str,
        restrict_to_record_ids: Query | None = None,
        relay_plan: "RelayDedupPlan | None" = None,
    ) -> list[ColumnElement[bool]]:
        """The WHERE clause a record listing applies, shared so a total counts the same records."""
        filters: list[ColumnElement[bool]] = [DataSource.user_id == UUID(user_id)]

        # Optional allow-list of record ids as a subquery (e.g. priority-deduplicated
        # sleep sessions). Inlined as `id IN (<subquery>)` before count/cursor/limit so
        # pagination operates on the restricted set in a single statement.
        if restrict_to_record_ids is not None:
            filters.append(EventRecord.id.in_(restrict_to_record_ids))

        if query_params.category:
            filters.append(EventRecord.category == query_params.category)

        if query_params.record_type:
            filters.append(EventRecord.type.ilike(f"%{query_params.record_type}%"))

        if query_params.workout_type:
            filters.append(EventRecord.type == query_params.workout_type)

        if query_params.source_name:
            filters.append(EventRecord.source_name.ilike(f"%{query_params.source_name}%"))

        if query_params.is_nap is not None:
            filters.append(_nap_condition(query_params.is_nap))

        filters.extend(source_filter_conditions(query_params, EventRecord.data_source_id))
        filters.extend(platform_conditions(query_params.platform, EventRecord.provider_metadata))

        if relay_plan is not None:
            # The aggregator's copy of a maker that is also connected directly, for the
            # span the direct route covers. Applied before the count so the page size and
            # the rows agree.
            filters.extend(
                relay_plan.conditions(
                    EventRecord.data_source_id,
                    key_column=EventRecord.category,
                    timestamp_column=EventRecord.start_datetime,
                )
            )

        if query_params.start_datetime:
            filters.append(EventRecord.start_datetime >= query_params.start_datetime)

        if query_params.end_datetime:
            filters.append(EventRecord.end_datetime < query_params.end_datetime)

        if query_params.min_duration is not None:
            filters.append(EventRecord.duration_seconds >= query_params.min_duration)

        if query_params.max_duration is not None:
            filters.append(EventRecord.duration_seconds <= query_params.max_duration)
        return filters

    def get_records_with_filters(
        self,
        db_session: DbSession,
        query_params: EventRecordQueryParams,
        user_id: str,
        restrict_to_record_ids: Query | None = None,
        relay_plan: "RelayDedupPlan | None" = None,
    ) -> tuple[list[tuple[EventRecord, DataSource]], int]:
        query: Query = (
            db_session.query(EventRecord, DataSource)
            .join(
                DataSource,
                EventRecord.data_source_id == DataSource.id,
            )
            .options(
                *[selectinload(r) for r in EventRecord.detail_relationship(query_params.category)],
                # The attributed device, so each record's SourceMetadata can name it.
                # Without this SourceMetadata sees the relationship unloaded and sends
                # the id with no name, and a source someone has just linked by hand
                # still reads "Device info not available". One IN query per page of
                # records, over a user's handful of devices.
                selectinload(DataSource.device),
            )
        )

        filters = self._record_filters(query_params, user_id, restrict_to_record_ids, relay_plan)

        if filters:
            query = query.filter(and_(*filters))

        # Determine sort column and direction
        sort_by = query_params.sort_by or "start_datetime"
        sort_column = getattr(EventRecord, sort_by)
        is_asc = query_params.sort_order == "asc"

        # Calculate total count BEFORE applying cursor filters
        # This gives us the total matching records (after all other filters)
        total_count = query.count()

        # Cursor pagination (keyset)
        if query_params.cursor:
            cursor_ts, cursor_id, direction = decode_cursor(query_params.cursor)

            if direction == "prev":
                # Backward pagination: get items BEFORE cursor
                if sort_by == "start_datetime":
                    comparison = (
                        tuple_(EventRecord.start_datetime, EventRecord.id) < (cursor_ts, cursor_id)
                        if is_asc
                        else tuple_(EventRecord.start_datetime, EventRecord.id) > (cursor_ts, cursor_id)
                    )
                    query = query.filter(comparison)
                else:
                    query = query.filter(EventRecord.id < cursor_id if is_asc else EventRecord.id > cursor_id)

                # Reverse sort order for backward pagination
                if is_asc:
                    query = query.order_by(sort_column.desc(), EventRecord.id.desc())
                else:
                    query = query.order_by(sort_column.asc(), EventRecord.id.asc())

                # Limit + 1 to check for previous page
                limit = query_params.limit or 20
                results = query.limit(limit + 1).all()
                # Reverse to get correct order
                return list(reversed(results)), total_count

            # Forward pagination: get items AFTER cursor
            if sort_by == "start_datetime":
                comparison = (
                    tuple_(EventRecord.start_datetime, EventRecord.id) > (cursor_ts, cursor_id)
                    if is_asc
                    else tuple_(EventRecord.start_datetime, EventRecord.id) < (cursor_ts, cursor_id)
                )
                query = query.filter(comparison)
            else:
                query = query.filter(EventRecord.id > cursor_id if is_asc else EventRecord.id < cursor_id)

        # Apply ordering (ID as secondary sort for deterministic pagination)
        if is_asc:
            query = query.order_by(sort_column.asc(), EventRecord.id.asc())
        else:
            query = query.order_by(sort_column.desc(), EventRecord.id.desc())

        # Limit + 1 to check for next page (cursor pagination)
        limit = query_params.limit or 20

        # When using cursor, we don't use offset (keyset pagination)
        if not query_params.cursor and query_params.offset:
            query = query.offset(query_params.offset)

        return query.limit(limit + 1).all(), total_count  # ty:ignore[invalid-explicit-return]

    def get_workout_totals(
        self,
        db_session: DbSession,
        query_params: EventRecordQueryParams,
        user_id: str,
        restrict_to_record_ids: Query | None = None,
        relay_plan: "RelayDedupPlan | None" = None,
    ) -> tuple[int, int, Decimal | None, Decimal | None]:
        """Count, duration, energy and distance of the matching workouts, in one aggregate.

        ``relay_plan`` is the same one the listing applies, so a total never counts an
        aggregator's copy the list beside it leaves out.
        """
        filters = self._record_filters(
            query_params.model_copy(update={"category": EventCategory.WORKOUT}),
            user_id,
            restrict_to_record_ids,
            relay_plan=relay_plan,
        )
        row = (
            db_session.query(
                func.count(EventRecord.id),
                func.coalesce(func.sum(EventRecord.duration_seconds), 0),
                func.sum(workout_energy()),
                func.sum(_session_sum(SeriesType.distance)),
            )
            .select_from(EventRecord)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .outerjoin(WorkoutDetails, WorkoutDetails.record_id == EventRecord.id)
            .filter(and_(*filters))
            .one()
        )
        return int(row[0]), int(row[1] or 0), row[2], row[3]

    def get_workout_provider_metrics(
        self, db_session: DbSession, record_ids: list[UUID]
    ) -> dict[UUID, dict[SeriesType, Decimal]]:
        """Per workout, the provider's own figure for each WORKOUT_PROVIDER_METRICS series it reported.

        Only ``computed_by = provider``: these are the provider's numbers or nothing, never ours.
        A series the provider left out is absent, not zero.
        """
        if not record_ids:
            return {}
        by_id = {get_series_type_id(series_type): series_type for series_type in WORKOUT_PROVIDER_METRICS}
        rows = db_session.query(EventRecordAggregate).filter(
            EventRecordAggregate.record_id.in_(record_ids),
            EventRecordAggregate.series_type_definition_id.in_(by_id),
            EventRecordAggregate.computed_by == ComputedBy.PROVIDER,
        )
        metrics: dict[UUID, dict[SeriesType, Decimal]] = {}
        for row in rows:
            series_type = by_id[row.series_type_definition_id]
            value = getattr(row, get_aggregation_method(series_type).value)
            if value is not None:
                metrics.setdefault(row.record_id, {})[series_type] = value
        return metrics

    def get_workout_statistics(
        self, db_session: DbSession, record_ids: list[UUID]
    ) -> dict[UUID, dict[str, Decimal | None]]:
        """Per workout, every workout_details statistic from event_record_aggregate (the provider's, else ours),
        plus ``provider_energy`` in the provider's declared series, ``own_energy`` from the workout's samples and
        ``average_met``, the workout's physical_effort average."""
        if not record_ids:
            return {}
        # Only the series a statistic is read from: a workout's speed, power or elevation stream is not.
        needed = {get_series_type_id(series_type) for series_type, _ in WORKOUT_DETAIL_STATS.values()} | {
            get_series_type_id(SeriesType.total_energy),
            get_series_type_id(SeriesType.active_energy),
            get_series_type_id(SeriesType.physical_effort),
        }
        rows = db_session.query(EventRecordAggregate).filter(
            EventRecordAggregate.record_id.in_(record_ids), EventRecordAggregate.series_type_definition_id.in_(needed)
        )
        values: dict[ComputedBy, dict[tuple[UUID, int, str], Decimal]] = {origin: {} for origin in ComputedBy}
        for row in rows:
            for stat in ("sum", "avg", "min", "max", "last"):
                if (value := getattr(row, stat)) is not None:
                    values[row.computed_by][(row.record_id, row.series_type_definition_id, stat)] = value
        provider, own = values[ComputedBy.PROVIDER], values[ComputedBy.OPEN_WEARABLES]

        def pick(source: dict, record_id: UUID, series_type: SeriesType, stat: str) -> Decimal | None:
            return source.get((record_id, get_series_type_id(series_type), stat))

        statistics: dict[UUID, dict[str, Decimal | None]] = {}
        for record_id in record_ids:
            workout = {
                column: _first(pick(provider, record_id, series_type, stat), pick(own, record_id, series_type, stat))
                for column, (series_type, stat) in WORKOUT_DETAIL_STATS.items()
            }
            workout["provider_energy"] = _first(
                pick(provider, record_id, SeriesType.total_energy, "sum"),
                pick(provider, record_id, SeriesType.active_energy, "sum"),
            )
            workout["own_energy"] = pick(own, record_id, SeriesType.active_energy, "sum")
            workout["average_met"] = _first(
                pick(provider, record_id, SeriesType.physical_effort, "avg"),
                pick(own, record_id, SeriesType.physical_effort, "avg"),
            )
            statistics[record_id] = workout
        return statistics

    def get_sleep_totals(
        self,
        db_session: DbSession,
        query_params: EventRecordQueryParams,
        user_id: str,
        restrict_to_record_ids: Query | None = None,
        relay_plan: "RelayDedupPlan | None" = None,
    ) -> tuple[int, int, int, int, Decimal | None]:
        """Sessions, naps, asleep and in-bed seconds, and mean efficiency, in one aggregate."""
        filters = self._record_filters(
            query_params.model_copy(update={"category": EventCategory.SLEEP}),
            user_id,
            restrict_to_record_ids,
            relay_plan,
        )
        row = (
            db_session.query(
                func.count(EventRecord.id),
                func.count(EventRecord.id).filter(SleepDetails.is_nap.is_(True)),
                func.coalesce(func.sum(SleepDetails.sleep_total_duration_minutes), 0) * 60,
                # The list falls back the same way: a span stands in for time in bed.
                func.coalesce(
                    func.sum(
                        func.coalesce(SleepDetails.sleep_time_in_bed_minutes * 60, EventRecord.duration_seconds, 0)
                    ),
                    0,
                ),
                func.avg(SleepDetails.sleep_efficiency_score),
            )
            .select_from(EventRecord)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .outerjoin(SleepDetails, SleepDetails.record_id == EventRecord.id)
            .filter(and_(*filters))
            .one()
        )
        return int(row[0]), int(row[1]), int(row[2]), int(row[3]), row[4]

    def winning_sleep_record_ids(
        self,
        db_session: DbSession,
        user_id: str,
        query_params: EventRecordQueryParams,
        ranking: SourceRanking,
        relay_plan: "RelayDedupPlan | None" = None,
    ) -> Query:
        """Subquery of sleep record ids belonging to the top-priority source per night.

        For each local sleep date, sources are ranked by provider priority, then
        device-type priority, then device_model (lower value = higher priority;
        anything absent from the order dicts falls through to 99 — matching the
        priority service). The winning source's sessions (dense_rank == 1, so all of
        its rows for that night, naps included) are returned.

        Returned as an unexecuted Query so callers can inline it as `id IN (...)`
        and keep dedup + pagination in a single SQL statement.
        """
        local_sleep_date = cast(
            EventRecord.end_datetime + cast(func.coalesce(EventRecord.zone_offset, "+00:00"), Interval),
            Date,
        )
        provider_rank, device_rank, _ = ranking.order_terms()

        filters = [
            DataSource.user_id == UUID(user_id),
            EventRecord.category == EventCategory.SLEEP,
        ]
        if relay_plan is not None:
            # Rank on the rows the caller will actually receive. Without this a redundant
            # relay can win a night on rows that the same plan then filters out, and the
            # night comes back empty even though the direct source recorded it. Applied as
            # row conditions rather than by dropping the source, so on a night the direct
            # route does not cover, the relay is still ranked and still wins.
            filters.extend(
                relay_plan.conditions(
                    EventRecord.data_source_id,
                    key_column=EventRecord.category,
                    timestamp_column=EventRecord.start_datetime,
                )
            )
        if query_params.start_datetime:
            filters.append(EventRecord.start_datetime >= query_params.start_datetime)
        if query_params.end_datetime:
            filters.append(EventRecord.end_datetime < query_params.end_datetime)
        if query_params.is_nap is not None:
            filters.append(_nap_condition(query_params.is_nap))

        ranked = (
            db_session.query(
                EventRecord.id.label("record_id"),
                func.dense_rank()
                .over(
                    partition_by=local_sleep_date,
                    order_by=(provider_rank, device_rank, func.coalesce(DataSource.device_model, "")),
                )
                .label("source_rank"),
            )
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(and_(*filters))
            .subquery()
        )
        return db_session.query(ranked.c.record_id).filter(ranked.c.source_rank == 1)

    def winning_session_record_ids(
        self,
        db_session: DbSession,
        user_id: str,
        query_params: EventRecordQueryParams,
        ranking: SourceRanking,
        relay_plan: "RelayDedupPlan | None" = None,
    ) -> Query:
        """Unexecuted ids of the sessions no better-ranked source of the requested ones covers by the overlap share."""
        provider_rank, device_rank, _ = ranking.order_terms()
        # Not narrowed by type: a better copy labelled another type still counts.
        filters = [
            DataSource.user_id == UUID(user_id),
            EventRecord.category == query_params.category,
            *source_filter_conditions(query_params, EventRecord.data_source_id),
            *platform_conditions(query_params.platform, EventRecord.provider_metadata),
        ]
        if relay_plan is not None:
            # Rank on the rows the caller will actually receive. Without this a redundant
            # relay can win a night on rows that the same plan then filters out, and the
            # night comes back empty even though the direct source recorded it. Applied as
            # row conditions rather than by dropping the source, so on a night the direct
            # route does not cover, the relay is still ranked and still wins.
            filters.extend(
                relay_plan.conditions(
                    EventRecord.data_source_id,
                    key_column=EventRecord.category,
                    timestamp_column=EventRecord.start_datetime,
                )
            )
        if query_params.start_datetime:
            filters.append(EventRecord.end_datetime > query_params.start_datetime)
        if query_params.end_datetime:
            filters.append(EventRecord.start_datetime < query_params.end_datetime)
        sessions = (
            select(
                EventRecord.id.label("id"),
                EventRecord.data_source_id.label("source_id"),
                EventRecord.start_datetime.label("start"),
                EventRecord.end_datetime.label("end"),
                provider_rank.label("provider_rank"),
                device_rank.label("device_rank"),
            )
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .where(*filters)
            .cte("sessions")
        )
        # Pairs come from a hash join on shared days instead of comparing every two sessions.
        days = select(
            sessions.c.id,
            func.generate_series(
                func.date_trunc("day", sessions.c.start),
                func.date_trunc("day", sessions.c.end),
                literal_column("interval '1 day'"),
            ).label("day"),
        ).cte("session_days")
        this_day, other_day = days.alias("this_day"), days.alias("other_day")
        pairs = (
            select(this_day.c.id.label("this_id"), other_day.c.id.label("other_id"))
            .select_from(
                this_day.join(other_day, and_(other_day.c.day == this_day.c.day, other_day.c.id != this_day.c.id))
            )
            .distinct()
            .cte("session_pairs")
        )

        this, other = sessions.alias("this"), sessions.alias("other")
        overlap = func.least(this.c.end, other.c.end) - func.greatest(this.c.start, other.c.start)
        covered = (
            select(this.c.id)
            .select_from(pairs.join(this, this.c.id == pairs.c.this_id).join(other, other.c.id == pairs.c.other_id))
            .where(
                other.c.source_id != this.c.source_id,
                tuple_(other.c.provider_rank, other.c.device_rank) < tuple_(this.c.provider_rank, this.c.device_rank),
                other.c.start < this.c.end,
                other.c.end > this.c.start,
            )
            .group_by(this.c.id, this.c.start, this.c.end, other.c.source_id)
            .having(
                func.sum(func.extract("epoch", overlap))
                >= func.extract("epoch", this.c.end - this.c.start) * settings.session_duplicate_overlap
            )
        )
        return db_session.query(sessions.c.id).filter(sessions.c.id.notin_(covered))

    def get_user_event_counts_by_provider(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_datetime: datetime | None = None,
        end_datetime: datetime | None = None,
    ) -> list[tuple[str, str, str | None, int]]:
        """Get event record counts for a user grouped by provider, category, and type.

        When ``start_datetime`` and/or ``end_datetime`` are provided, only events whose
        ``start_datetime`` falls in the half-open interval ``[start, end)`` are counted. When both
        are omitted, all-time counts are returned (unchanged behaviour).

        Returns list of (provider, category, type, count) tuples ordered by provider, then count descending.
        """
        query = (
            db_session.query(
                DataSource.provider,
                self.model.category,
                self.model.type,
                func.count(self.model.id).label("count"),
            )
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user_id)
        )
        if start_datetime is not None:
            query = query.filter(self.model.start_datetime >= start_datetime)
        if end_datetime is not None:
            query = query.filter(self.model.start_datetime < end_datetime)

        results = (
            query.group_by(DataSource.provider, self.model.category, self.model.type)
            .order_by(DataSource.provider, func.count(self.model.id).desc())
            .all()
        )
        return [(provider, category, event_type, count) for provider, category, event_type, count in results]

    def get_user_workout_timeline_counts(
        self,
        db_session: DbSession,
        user_id: UUID,
        bucket: TimelineBucket,
        start_datetime: datetime | None = None,
        end_datetime: datetime | None = None,
        provider: ProviderName | None = None,
    ) -> list[tuple[str, date, int]]:
        """Workout counts for a user, bucketed by time and keyed by workout type.

        Windowed on ``start_datetime`` so a workout lands in the bucket it started in, matching
        how the data summary counts them. Returns (key, bucket_start, count) for non-empty
        buckets only.
        """
        bucket_start = utc_bucket_start(bucket, self.model.start_datetime)
        key_column = func.coalesce(self.model.type, "unknown")

        query = (
            db_session.query(key_column, bucket_start, func.count(self.model.id).label("count"))
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user_id, self.model.category == EventCategory.WORKOUT)
        )
        if provider is not None:
            query = query.filter(DataSource.provider == provider)
        if start_datetime is not None:
            query = query.filter(self.model.start_datetime >= start_datetime)
        if end_datetime is not None:
            query = query.filter(self.model.start_datetime < end_datetime)

        rows = query.group_by(key_column, bucket_start).order_by(key_column, bucket_start).all()
        return [(workout_type, bucket_start_value, count) for workout_type, bucket_start_value, count in rows]

    def get_category_counts(self, db_session: DbSession) -> list[tuple[str, int]]:
        """Count event records grouped by category (workout, sleep, menstrual_cycle, ...).

        Cheap: ``event_record`` is a small table, so this is a quick aggregate (no big scan).
        Returns list of (category, count) tuples.
        """
        results = (
            db_session.query(self.model.category, func.count(self.model.id).label("count"))
            .group_by(self.model.category)
            .all()
        )
        return [(category, count) for category, count in results]

    def get_distinct_workout_types(self, db_session: DbSession, user_id: UUID) -> list[str]:
        """Workout types this user actually has, so a client can offer only those.

        Grouped rather than DISTINCT so the planner reuses ``ix_event_record_source_category``;
        rows with no type are skipped instead of surfacing as an empty option.
        """
        results = (
            db_session.query(self.model.type)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .filter(
                DataSource.user_id == user_id,
                self.model.category == EventCategory.WORKOUT,
                self.model.type.isnot(None),
            )
            .group_by(self.model.type)
            .order_by(self.model.type)
            .all()
        )
        return [workout_type for (workout_type,) in results if workout_type is not None]

    def get_sleep_stage_stats_via_json(self, db_session: DbSession, record_id: UUID) -> list[dict]:
        """
        Calculates sleep stage statistics directly from the JSONB column using SQL/JSON standard.
        Demonstrates the power of PostgreSQL 17+ JSON_TABLE for analytic queries without application-side processing.
        """
        # Using JSON_TABLE to expand the array and aggregate in SQL
        # This requires PostgreSQL 17+ (or 16 with extensions, but we target 18 per instructions)
        stmt = text("""
            SELECT
                jt.stage,
                count(*) as segment_count,
                sum(extract(epoch from (jt.end_time - jt.start_time))) as total_seconds
            FROM sleep_details sd,
            JSON_TABLE(
                sd.sleep_stages, '$[*]'
                COLUMNS (
                    stage text PATH '$.stage',
                    start_time timestamp PATH '$.start_time',
                    end_time timestamp PATH '$.end_time'
                )
            ) jt
            WHERE sd.record_id = :record_id
            GROUP BY jt.stage
        """)

        try:
            result = db_session.execute(stmt, {"record_id": record_id}).fetchall()
            return [
                {"stage": row.stage, "segment_count": row.segment_count, "total_seconds": row.total_seconds}
                for row in result
            ]
        except Exception:
            # Fallback for older PG versions or tests running on sqlite/older docker images
            return []

    def get_records_containing_stage(self, db_session: DbSession, user_id: UUID, stage_name: str) -> list[EventRecord]:
        """
        Finds all sleep records that contain at least one occurrence of the specified stage.
        Uses the highly efficient JSONB containment operator (@>).
        """
        # Efficient checking: SleepDetails.sleep_stages @> '[{"stage": "deep"}]'
        # SQLAlchemy expr: SleepDetails.sleep_stages.contains([{'stage': stage_name}])
        return (
            db_session.query(EventRecord)
            .join(EventRecord.sleep_detail)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(
                DataSource.user_id == user_id,
                EventRecord.category == EventCategory.SLEEP,
                SleepDetails.sleep_stages.contains([{"stage": stage_name}]),
            )
            .order_by(EventRecord.start_datetime.desc())
            .limit(10)
            .all()
        )

    @staticmethod
    def _page_nights(
        query: Query, day: ColumnElement, record_id: ColumnElement, cursor: str | None, limit: int
    ) -> list:
        """Every row of the next ``limit + 1`` days after the cursor, in the cursor's direction."""
        days = query.with_entities(day).distinct()
        descending = False
        if cursor:
            cursor_ts, _cursor_id, direction = decode_cursor(cursor)
            descending = direction == "prev"
            days = days.filter(day < cursor_ts.date()) if descending else days.filter(day > cursor_ts.date())
        days = days.order_by(desc(day) if descending else asc(day))
        page = [row[0] for row in days.limit(limit + 1).all()]
        if not page:
            return []
        ordering = (desc(day), desc(record_id)) if descending else (asc(day), asc(record_id))
        return query.filter(day.in_(page)).order_by(*ordering).all()

    def get_sleep_summaries(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_date: datetime,
        end_date: datetime,
        cursor: str | None,
        limit: int,
        relay_plan: "RelayDedupPlan | None" = None,
        page_by_date: bool = False,
    ) -> list[dict]:
        """Get daily sleep summaries, one row per date and data source.

        ``page_by_date`` pages by night rather than by row (upstream #1845's fix, without
        moving the source choice into SQL): every source's row for ``limit + 1`` nights,
        so a caller that keeps one source per night still gets a full page and never
        sees a night split across two pages. The fork's per-night choice stays in
        SummariesService._filter_by_priority, which has tie-breaks a SQL rank lacks.

        Returns list of dicts with keys:
        - sleep_date, min_start_time, max_end_time, total_duration_minutes
        - provider, source, device_model, device_type, device_id, record_id
        - data_source_id, user_connection_id
        - time_in_bed_minutes, efficiency_percent
        - deep_minutes, light_minutes, rem_minutes, awake_minutes
        - nap_count, nap_duration_minutes
        """
        # Helper: condition for "is NOT a nap" (main sleep)
        # is_nap can be True, False, or NULL - we treat NULL as "not a nap"
        is_main_sleep = func.coalesce(SleepDetails.is_nap, False) == False  # noqa: E712

        # Local calendar date the session ended (wake-up date) — mirrors score
        # date logic in fill_missing_sleep_scores_task so chart, score, and
        # session list all key on the same date.
        local_sleep_date = cast(
            EventRecord.end_datetime + cast(func.coalesce(EventRecord.zone_offset, "+00:00"), Interval),
            Date,
        )

        # Build base aggregated query as subquery
        # Join with SleepDetails to get sleep stage data
        # Cast UUID to text for min() since PostgreSQL doesn't support min() on UUID directly
        subquery = (
            db_session.query(
                local_sleep_date.label("sleep_date"),
                # Main sleep times (exclude naps)
                func.min(case((is_main_sleep, EventRecord.start_datetime), else_=None)).label("min_start_time"),
                func.max(case((is_main_sleep, EventRecord.end_datetime), else_=None)).label("max_end_time"),
                # Main sleep duration (exclude naps) — prefer net sleep time over
                # wall-clock duration.  Oura (and some other providers) store
                # time_in_bed in duration_seconds; sleep_total_duration_minutes
                # holds the actual sleep time and should be used when available.
                func.sum(
                    case(
                        (
                            is_main_sleep,
                            func.coalesce(
                                SleepDetails.sleep_total_duration_minutes * 60,
                                EventRecord.duration_seconds,
                                0,
                            ),
                        ),
                        else_=0,
                    )
                ).label("total_duration"),
                DataSource.provider,
                DataSource.source,
                DataSource.device_model,
                # The account is part of the data source's identity (uq_data_source_identity):
                # two accounts with one provider report the same provider, source and model,
                # and without it in the group their nights pooled into one row - durations
                # and stage minutes added across two people's devices. With it, a group is
                # exactly one data source, so the id and everything below are functionally
                # dependent on it and cannot change the number of groups.
                DataSource.user_connection_id,
                DataSource.id.label("data_source_id"),
                DataSource.device_type,
                DataSource.device_id,
                func.min(cast(EventRecord.id, String)).label("record_id_text"),
                # Sleep details aggregations - main sleep only (minutes stored, convert to seconds later)
                func.sum(case((is_main_sleep, SleepDetails.sleep_time_in_bed_minutes), else_=None)).label(
                    "time_in_bed_minutes"
                ),
                func.sum(case((is_main_sleep, SleepDetails.sleep_deep_minutes), else_=None)).label("deep_minutes"),
                func.sum(case((is_main_sleep, SleepDetails.sleep_light_minutes), else_=None)).label("light_minutes"),
                func.sum(case((is_main_sleep, SleepDetails.sleep_rem_minutes), else_=None)).label("rem_minutes"),
                func.sum(case((is_main_sleep, SleepDetails.sleep_awake_minutes), else_=None)).label("awake_minutes"),
                # Weighted average for efficiency - main sleep only (weight by duration)
                func.sum(
                    case(
                        (is_main_sleep, SleepDetails.sleep_efficiency_score * EventRecord.duration_seconds),
                        else_=None,
                    )
                ).label("efficiency_weighted_sum"),
                func.sum(
                    case(
                        (
                            and_(is_main_sleep, SleepDetails.sleep_efficiency_score != None),  # noqa: E711
                            EventRecord.duration_seconds,
                        ),
                        else_=0,
                    )
                ).label("efficiency_duration_sum"),
                # Nap aggregations
                func.sum(
                    cast(SleepDetails.is_nap == True, Integer)  # noqa: E712
                ).label("nap_count"),
                func.sum(
                    case((SleepDetails.is_nap == True, EventRecord.duration_seconds), else_=0)  # noqa: E712
                ).label("nap_duration"),
            )
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .outerjoin(SleepDetails, SleepDetails.record_id == EventRecord.id)
            .filter(
                DataSource.user_id == user_id,
                EventRecord.category == EventCategory.SLEEP,
                # An aggregator's copy of a night the maker's own API already reported
                # must not be aggregated as a second night for the same date.
                *_relay_conditions(relay_plan),
                EventRecord.end_datetime >= start_date - timedelta(days=1),
                local_sleep_date >= cast(start_date, Date),
                local_sleep_date < cast(end_date, Date),
            )
            .group_by(
                local_sleep_date,
                DataSource.provider,
                DataSource.source,
                DataSource.device_model,
                DataSource.user_connection_id,
                DataSource.id,
                DataSource.device_type,
                DataSource.device_id,
            )
        ).subquery()

        # Build main query from subquery, casting record_id back to UUID
        record_id_col = cast(subquery.c.record_id_text, SQL_UUID).label("record_id")
        # The night's vitals are attached below from its own sleeps' aggregates
        # (_sleep_physiology), not averaged here over a window.
        query = db_session.query(
            subquery.c.sleep_date,
            subquery.c.min_start_time,
            subquery.c.max_end_time,
            subquery.c.total_duration,
            subquery.c.provider,
            subquery.c.source,
            subquery.c.device_model,
            subquery.c.user_connection_id,
            subquery.c.data_source_id,
            subquery.c.device_type,
            subquery.c.device_id,
            record_id_col,
            subquery.c.time_in_bed_minutes,
            subquery.c.deep_minutes,
            subquery.c.light_minutes,
            subquery.c.rem_minutes,
            subquery.c.awake_minutes,
            subquery.c.efficiency_weighted_sum,
            subquery.c.efficiency_duration_sum,
            subquery.c.nap_count,
            subquery.c.nap_duration,
        )

        if page_by_date:
            results = self._page_nights(query, subquery.c.sleep_date, record_id_col, cursor, limit)
        else:
            # Handle cursor pagination
            if cursor:
                cursor_ts, cursor_id, direction = decode_cursor(cursor)
                cursor_date = cursor_ts.date()

                if direction == "prev":
                    # Backward pagination: get items BEFORE cursor
                    query = query.filter(tuple_(subquery.c.sleep_date, record_id_col) < (cursor_date, cursor_id))
                    query = query.order_by(desc(subquery.c.sleep_date), desc(record_id_col))
                else:
                    # Forward pagination: get items AFTER cursor
                    query = query.filter(tuple_(subquery.c.sleep_date, record_id_col) > (cursor_date, cursor_id))
                    query = query.order_by(asc(subquery.c.sleep_date), asc(record_id_col))
            else:
                # No cursor: default ordering
                query = query.order_by(asc(subquery.c.sleep_date), asc(record_id_col))

            # Limit + 1 to check for has_more
            results = query.limit(limit + 1).all()

        # Transform results to dict format
        summaries = []
        for row in results:
            # Calculate weighted average efficiency
            efficiency_percent = None
            if row.efficiency_duration_sum and row.efficiency_duration_sum > 0:
                efficiency_percent = float(row.efficiency_weighted_sum) / float(row.efficiency_duration_sum)

            summaries.append(
                {
                    "sleep_date": row.sleep_date,
                    "min_start_time": row.min_start_time,
                    "max_end_time": row.max_end_time,
                    "total_duration_minutes": int(row.total_duration or 0) // 60,
                    "provider": row.provider,
                    "source": row.source,
                    "device_model": row.device_model,
                    "device_type": row.device_type,
                    # The physical unit behind the ingest identity, so a caller can name
                    # the device rather than the phone that relayed it. Functionally
                    # dependent on the grouping identity, hence safe in the group by.
                    "device_id": row.device_id,
                    # One row is one data source, so it can say which - and which
                    # account it came through, which is what separates two units of
                    # one brand on one participant.
                    "data_source_id": row.data_source_id,
                    "user_connection_id": row.user_connection_id,
                    "record_id": row.record_id,
                    "time_in_bed_minutes": int(row.time_in_bed_minutes)
                    if row.time_in_bed_minutes is not None
                    else None,
                    "deep_minutes": int(row.deep_minutes) if row.deep_minutes is not None else None,
                    "light_minutes": int(row.light_minutes) if row.light_minutes is not None else None,
                    "rem_minutes": int(row.rem_minutes) if row.rem_minutes is not None else None,
                    "awake_minutes": int(row.awake_minutes) if row.awake_minutes is not None else None,
                    "efficiency_percent": efficiency_percent,
                    # Nap tracking
                    "nap_count": int(row.nap_count) if row.nap_count is not None else None,
                    "nap_duration_minutes": int(row.nap_duration) // 60 if row.nap_duration is not None else None,
                }
            )

        # Attach per-session breakdown (individual sleep/nap records) for each summary,
        # keyed by the same (date, data source) grouping identity. Only the page's nights,
        # not the one read to tell whether there is more.
        if page_by_date:
            # Rows come in the cursor's direction, so the page is the first `limit` nights met.
            nights = list(dict.fromkeys(row.sleep_date for row in results))[:limit]
        else:
            nights = [row.sleep_date for row in results[:limit]]
        sessions_by_key, main_sleeps_by_key = (
            self._get_sleep_sessions(db_session, user_id, min(nights), max(nights)) if nights else ({}, {})
        )
        # Aggregates and stage timelines only for the returned rows' main sleeps, no naps.
        page_nights = set(nights)
        page_keys = {(s["sleep_date"], s["data_source_id"]) for s in summaries if s["sleep_date"] in page_nights}
        page_sleeps = {key: sleeps for key, sleeps in main_sleeps_by_key.items() if key in page_keys}
        physiology = self._sleep_physiology(db_session, page_sleeps)
        stages = self._sleep_stages(
            db_session, [record_id for sleeps in page_sleeps.values() for record_id, _ in sleeps]
        )
        for summary in summaries:
            key = (summary["sleep_date"], summary["data_source_id"])
            summary["sessions"] = [
                {**session, "sleep_stages": stages.get(session["record_id"])}
                for session in sessions_by_key.get(key, [])
            ]
            summary.update(physiology.get(key, {**dict.fromkeys(_SLEEP_PHYSIOLOGY), "vitals_provenance": {}}))

        return summaries

    def _get_sleep_sessions(
        self,
        db_session: DbSession,
        user_id: UUID,
        first_night: date,
        last_night: date,
    ) -> tuple[dict[tuple, list[dict]], dict[tuple, list[tuple[UUID, int]]]]:
        """Get individual sleep/nap sessions keyed by (sleep_date, data_source_id),
        and per key the main sleeps' record ids with their durations.

        Covers the nights first_night to last_night, inclusive. Mirrors the grouping identity of
        ``get_sleep_summaries`` but returns one entry per underlying EventRecord instead of collapsing
        them. Per-session duration prefers net sleep time (SleepDetails.sleep_total_duration_minutes)
        and falls back to wall-clock duration, matching the aggregate duration logic. Sessions are
        sorted by start time.
        """
        local_sleep_date = cast(
            EventRecord.end_datetime + cast(func.coalesce(EventRecord.zone_offset, "+00:00"), Interval),
            Date,
        )
        is_nap_expr = func.coalesce(SleepDetails.is_nap, False)
        duration_seconds = case(
            (is_nap_expr, EventRecord.duration_seconds),
            else_=func.coalesce(
                SleepDetails.sleep_total_duration_minutes * 60,
                EventRecord.duration_seconds,
                0,
            ),
        )

        rows = (
            db_session.query(
                local_sleep_date.label("sleep_date"),
                EventRecord.id.label("record_id"),
                EventRecord.start_datetime.label("start_time"),
                EventRecord.end_datetime.label("end_time"),
                EventRecord.zone_offset.label("zone_offset"),
                duration_seconds.label("duration_seconds"),
                func.coalesce(SleepDetails.is_nap, False).label("is_nap"),
                DataSource.id.label("data_source_id"),
            )
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .outerjoin(SleepDetails, SleepDetails.record_id == EventRecord.id)
            .filter(
                DataSource.user_id == user_id,
                EventRecord.category == EventCategory.SLEEP,
                EventRecord.end_datetime >= utc_midnight(first_night) - timedelta(days=1),
                local_sleep_date.between(first_night, last_night),
            )
            .order_by(local_sleep_date.asc(), EventRecord.start_datetime.asc())
            .all()
        )

        sessions_by_key: dict[tuple, list[dict]] = {}
        main_sleeps_by_key: dict[tuple, list[tuple[UUID, int]]] = {}
        for row in rows:
            key = (row.sleep_date, row.data_source_id)
            if not row.is_nap:
                main_sleeps_by_key.setdefault(key, []).append((row.record_id, int(row.duration_seconds or 0)))
            sessions_by_key.setdefault(key, []).append(
                {
                    "record_id": row.record_id,
                    "start_time": row.start_time,
                    "end_time": row.end_time,
                    "zone_offset": row.zone_offset,
                    "duration_minutes": int(row.duration_seconds) // 60 if row.duration_seconds is not None else None,
                    "is_nap": bool(row.is_nap),
                }
            )
        return sessions_by_key, main_sleeps_by_key

    @staticmethod
    def _sleep_stages(db_session: DbSession, record_ids: list[UUID]) -> dict[UUID, list[dict] | None]:
        """The stage timelines of these sleep records, by record id."""
        if not record_ids:
            return {}
        rows = db_session.query(SleepDetails.record_id, SleepDetails.sleep_stages).filter(
            SleepDetails.record_id.in_(record_ids)
        )
        return {record_id: stages for record_id, stages in rows}

    @staticmethod
    def sleep_values_by_day(
        db_session: DbSession, user_id: UUID, type_id: int, start_dt: datetime, end_dt: datetime
    ) -> dict[date, float]:
        """A series' value on each of the user's main sleeps that overlap [start_dt, end_dt), by the UTC date
        the sleep ended: the provider's row where it sent one, else ours rolled up from the sleep's samples."""
        rows = (
            db_session.query(EventRecord.end_datetime, EventRecordAggregate.avg)
            .join(EventRecordAggregate, EventRecordAggregate.record_id == EventRecord.id)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(
                DataSource.user_id == user_id,
                EventRecord.category == EventCategory.SLEEP,
                _nap_condition(False),
                EventRecord.end_datetime >= start_dt,
                EventRecord.start_datetime < end_dt,
                EventRecordAggregate.series_type_definition_id == type_id,
                EventRecordAggregate.avg.isnot(None),
            )
            # Ours first, so a provider's row for the same date overwrites it whichever sleep ended later.
            .order_by(EventRecordAggregate.computed_by == ComputedBy.PROVIDER, EventRecord.end_datetime)
        )
        return {end.astimezone(timezone.utc).date(): float(avg) for end, avg in rows if avg is not None}

    @staticmethod
    def night_values(
        db_session: DbSession, user_id: UUID, type_ids: list[int], first_day: date, last_day: date
    ) -> dict[tuple[UUID, int, date], float]:
        """Each main sleep's value of these series, keyed by its source, series and the local day it ended on
        (the morning it scores): the provider's where it sent one, else ours."""
        local_end = cast(
            func.timezone("UTC", EventRecord.end_datetime)
            + cast(func.coalesce(EventRecord.zone_offset, "+00:00"), Interval),
            Date(),
        )
        rows = (
            db_session.query(
                EventRecord.data_source_id,
                EventRecordAggregate.series_type_definition_id,
                local_end,
                EventRecordAggregate.avg,
            )
            .join(EventRecordAggregate, EventRecordAggregate.record_id == EventRecord.id)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(
                DataSource.user_id == user_id,
                EventRecord.category == EventCategory.SLEEP,
                _nap_condition(False),
                # A day either side of the range in UTC, so an offset cannot push a night out; the local day decides.
                EventRecord.end_datetime >= utc_midnight(first_day) - timedelta(days=1),
                EventRecord.end_datetime < utc_midnight(last_day) + timedelta(days=2),
                local_end >= first_day,
                local_end <= last_day,
                EventRecordAggregate.series_type_definition_id.in_(type_ids),
                EventRecordAggregate.avg.isnot(None),
            )
            # Ours first, so the provider's row for the same night overwrites it.
            .order_by(EventRecordAggregate.computed_by == ComputedBy.PROVIDER, EventRecord.end_datetime)
        )
        return {(source_id, type_id, day): float(avg) for source_id, type_id, day, avg in rows if avg is not None}

    @staticmethod
    def daily_sleep_totals(db_session: DbSession, user_id: UUID, first_day: date, last_day: date) -> list[dict]:
        """Main sleep seconds and duration-weighted efficiency per local wake day and device, as the sleep
        summary counts them."""
        local_end = cast(
            func.timezone("UTC", EventRecord.end_datetime)
            + cast(func.coalesce(EventRecord.zone_offset, "+00:00"), Interval),
            Date,
        )
        has_efficiency = SleepDetails.sleep_efficiency_score.isnot(None)
        rows = (
            db_session.query(
                local_end.label("day"),
                DataSource.provider,
                DataSource.source,
                DataSource.device_model,
                DataSource.device_type,
                func.sum(
                    func.coalesce(SleepDetails.sleep_total_duration_minutes * 60, EventRecord.duration_seconds, 0)
                ).label("seconds"),
                func.sum(SleepDetails.sleep_efficiency_score * EventRecord.duration_seconds).label("weighted"),
                func.sum(case((has_efficiency, EventRecord.duration_seconds), else_=0)).label("weight"),
            )
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .outerjoin(SleepDetails, SleepDetails.record_id == EventRecord.id)
            .filter(
                DataSource.user_id == user_id,
                EventRecord.category == EventCategory.SLEEP,
                _nap_condition(False),
                EventRecord.end_datetime >= utc_midnight(first_day) - timedelta(days=1),
                EventRecord.end_datetime < utc_midnight(last_day) + timedelta(days=2),
                local_end >= first_day,
                local_end <= last_day,
            )
            .group_by(
                local_end, DataSource.provider, DataSource.source, DataSource.device_model, DataSource.device_type
            )
        )
        return [
            {
                "recovery_date": row.day,
                "provider": row.provider,
                "source": row.source,
                "device_model": row.device_model,
                "device_type": row.device_type,
                "sleep_duration_seconds": int(row.seconds) if row.seconds else None,
                "sleep_efficiency_percent": round(float(row.weighted) / float(row.weight), 1) if row.weight else None,
            }
            for row in rows
        ]

    @staticmethod
    def _sleep_physiology(
        db_session: DbSession, main_sleeps_by_key: dict[tuple, list[tuple[UUID, int]]]
    ) -> dict[tuple, dict]:
        """Each night's vitals from its own main sleeps, weighted by sleep length, and where each one came from.

        Two answers are read for every series and kept apart (fork):

        - the provider's: its figure for the sleep itself (an event-record aggregate it sent), else its day value
          for the sleep (one stamped inside it, else the wake-up day's);
        - Open Wearables': the mean of the samples the sleep's own data source recorded inside it, from the rollup's
          event-record aggregate, else from the samples themselves, with how many samples it is over.

        The headline is the provider's figure for the sleep, then, for the series in ``_NIGHTLY_DAY_VALUE``, its day
        value, then ours; for heart rate ours outranks the day value, a 24-hour mean. ``vitals_provenance`` names
        which one the headline is and carries both. Never another data source's values (fork).
        """
        record_ids = [record_id for sleeps in main_sleeps_by_key.values() for record_id, _ in sleeps]
        type_ids = {get_series_type_id(series_type): key for key, series_type in _SLEEP_PHYSIOLOGY.items()}
        provider_sleep: dict[tuple[UUID, int], float] = {}
        provider_day: dict[tuple[UUID, int], float] = {}
        day_sample: dict[tuple[UUID, int], float] = {}
        ours: dict[tuple[UUID, int], tuple[float, int]] = {}
        day_sample_types = {get_series_type_id(series_type) for series_type in _DAY_VALUE_SAMPLES}
        if record_ids:
            rows = db_session.query(EventRecordAggregate).filter(
                EventRecordAggregate.record_id.in_(record_ids),
                EventRecordAggregate.series_type_definition_id.in_(type_ids),
            )
            for row in rows:
                if row.avg is None:
                    continue
                pair = (row.record_id, row.series_type_definition_id)
                if row.computed_by == ComputedBy.PROVIDER:
                    provider_sleep[pair] = float(row.avg)
                else:
                    ours[pair] = (float(row.avg), int(row.count))
        pairs = sorted(
            (record_id, type_id)
            for record_id in record_ids
            for type_id in type_ids
            if (record_id, type_id) not in ours or (record_id, type_id) not in provider_sleep
        )
        if pairs:
            params = {
                "record_ids": [r for r, _ in pairs],
                "type_ids": [t for _, t in pairs],
                "need_samples": [pair not in ours for pair in pairs],
                "need_day": [pair not in provider_sleep for pair in pairs],
                "need_day_sample": [
                    pair[1] in day_sample_types and pair not in ours and pair not in provider_sleep for pair in pairs
                ],
            }
            for row in db_session.execute(_NIGHT_FROM_SAMPLES, params):
                pair = (row.record_id, row.type_id)
                if row.sample_avg is not None and row.sample_count:
                    ours[pair] = (float(row.sample_avg), int(row.sample_count))
                if row.day_avg is not None:
                    provider_day[pair] = float(row.day_avg)
                if row.day_sample_avg is not None:
                    day_sample[pair] = float(row.day_sample_avg)

        physiology: dict[tuple, dict] = {}
        for key, sleeps in main_sleeps_by_key.items():
            night: dict = {}
            provenance: dict[str, dict | None] = {}
            for type_id, field in type_ids.items():
                weights = [(record_id, max(duration, 1)) for record_id, duration in sleeps]
                by_sleep = _weighted(
                    [(provider_sleep[(r, type_id)], w) for r, w in weights if (r, type_id) in provider_sleep]
                )
                by_day = _weighted(
                    [(provider_day[(r, type_id)], w) for r, w in weights if (r, type_id) in provider_day]
                )
                own = [(ours[(r, type_id)], w) for r, w in weights if (r, type_id) in ours]
                own_mean = _weighted([(value, w) for (value, _), w in own])
                own_count = sum(count for (_, count), _ in own)
                if by_day is None and own_mean is None:
                    by_day = _weighted(
                        [(day_sample[(r, type_id)], w) for r, w in weights if (r, type_id) in day_sample]
                    )

                provider_value, scope = (by_sleep, "sleep") if by_sleep is not None else (by_day, "day")
                provider = {"value": provider_value, "scope": scope} if provider_value is not None else None
                computed = {"value": own_mean, "sample_count": own_count} if own_mean is not None else None
                if provider_value is not None and (
                    scope == "sleep" or _SLEEP_PHYSIOLOGY[field] in _NIGHTLY_DAY_VALUE or computed is None
                ):
                    night[field], computed_by = provider_value, ComputedBy.PROVIDER
                elif own_mean is not None:
                    night[field], computed_by = own_mean, ComputedBy.OPEN_WEARABLES
                else:
                    night[field], computed_by = None, None
                provenance[field] = (
                    {"computed_by": computed_by, "provider": provider, "open_wearables": computed}
                    if computed_by is not None
                    else None
                )
            night["vitals_provenance"] = provenance
            physiology[key] = night
        return physiology

    def get_daily_workout_aggregates(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_date: datetime,
        end_date: datetime,
        relay_plan: "RelayDedupPlan | None" = None,
    ) -> list[dict]:
        """Get daily workout aggregates including elevation, distance, and energy.

        Aggregates WorkoutDetails data by date for activity summaries.

        Returns list of dicts with keys:
        - workout_date, provider, source, device_model, user_connection_id, device_type
        - elevation_meters, distance_meters, energy_burned_kcal
        """
        local_workout_date = cast(
            self.model.end_datetime + cast(func.coalesce(self.model.zone_offset, "+00:00"), Interval),
            Date,
        )

        results = (
            db_session.query(
                local_workout_date.label("workout_date"),
                DataSource.provider,
                DataSource.source,
                DataSource.device_model,
                DataSource.user_connection_id,
                DataSource.device_type,
                # Sum elevation gain for all workouts on that day
                func.sum(_session_sum(SeriesType.elevation_gain)).label("elevation_sum"),
                # Sum distance for all workouts
                func.sum(_session_sum(SeriesType.distance)).label("distance_sum"),
                # Sum energy burned
                func.sum(workout_energy()).label("energy_sum"),
            )
            .join(DataSource, self.model.data_source_id == DataSource.id)
            # Use outerjoin since WorkoutDetails is optional - some workouts may not have details
            .outerjoin(WorkoutDetails, self.model.id == WorkoutDetails.record_id)
            .filter(
                DataSource.user_id == user_id,
                self.model.category == EventCategory.WORKOUT,
                *_relay_conditions(relay_plan),
                self.model.end_datetime >= start_date - timedelta(days=1),
                local_workout_date >= cast(start_date, Date),
                local_workout_date < cast(end_date, Date),
            )
            .group_by(
                local_workout_date,
                DataSource.provider,
                DataSource.source,
                DataSource.device_model,
                DataSource.user_connection_id,
                DataSource.device_type,
            )
            .order_by(asc(local_workout_date))
            .all()
        )

        aggregates = []
        for row in results:
            aggregates.append(
                {
                    "workout_date": row.workout_date,
                    "provider": row.provider,
                    "source": row.source,
                    "device_model": row.device_model,
                    "user_connection_id": row.user_connection_id,
                    "device_type": row.device_type,
                    "elevation_meters": float(row.elevation_sum) if row.elevation_sum is not None else None,
                    "distance_meters": float(row.distance_sum) if row.distance_sum is not None else None,
                    "energy_burned_kcal": float(row.energy_sum) if row.energy_sum is not None else None,
                }
            )
        return aggregates

    def find_adjacent_sleep_record(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
        threshold_minutes: int,
        source: str | None = None,
        provider: str | None = None,
        source_app_id: str | None = None,
        *,
        user_connection_id: UUID | None,
    ) -> EventRecord | None:
        """Return the most-recent sleep session adjacent to [start_time, end_time].

        A record is adjacent when its window overlaps or is within
        *threshold_minutes* of the candidate window.  The detail relationship
        is eagerly loaded so callers can read ``sleep_stages`` without an extra
        query.

        When *provider* is provided the query is restricted to records whose
        DataSource has the same provider, preventing cross-provider merges
        (e.g. Oura sessions being merged with Garmin sessions).
        When *source* is provided an additional filter on DataSource.source is applied.

        *user_connection_id* is the account the new session arrives through, None for
        a one-time import. Required, because None is a real answer here rather than
        "unknown": see ``_account_scope``.

        When *source_app_id* is provided only the same writer app matches, Apple's own
        sources counting as one, like the open sessions in Redis.
        """
        threshold = timedelta(minutes=threshold_minutes)
        scope = [DataSource.user_id == user_id]
        if provider is not None:
            scope.append(DataSource.provider == provider)
        if source is not None:
            scope.append(DataSource.source == source)
        filters = [
            *scope,
            self.model.category == EventCategory.SLEEP,
            self.model.type == "sleep_session",
            self.model.start_datetime <= end_time + threshold,
            self.model.end_datetime >= start_time - threshold,
        ]
        account_filter = self._account_scope(db_session, scope, user_connection_id)
        if account_filter is not None:
            filters.append(account_filter)
        if source_app_id is not None:
            filters.append(
                DataSource.source_app_id.startswith(APPLE_SOURCE_APP_PREFIX)
                if is_apple_own_source(source_app_id)
                else DataSource.source_app_id == source_app_id
            )
        return (
            db_session.query(self.model)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .options(selectinload(self.model.sleep_detail))
            .filter(*filters)
            .order_by(self.model.start_datetime.desc())
            .with_for_update(of=self.model)
            .first()
        )

    def get_workout_spans_holding_samples_off_grid(
        self,
        db_session: DbSession,
        user_id: UUID,
        provider: ProviderName,
        user_connection_id: UUID | None,
        series_type: SeriesType,
        start: datetime,
        end: datetime,
        grid_seconds: int,
    ) -> list[tuple[datetime, datetime]]:
        """Spans of an account's workouts overlapping start..end that hold a *series_type*
        sample on a second not divisible by *grid_seconds*.

        A provider whose low-resolution feed only ever lands on a fixed UTC grid (Garmin's
        all-day heart rate, every 15 s) can be told apart from a workout's own trace that
        way: a sample off the grid can only be the workout's. With *user_connection_id*
        None every account of the provider is in scope, otherwise only that one, for both
        the workout and its samples.
        """
        sample = aliased(SeriesSample)
        sample_source = aliased(DataSource)
        holds_own = (
            select(sample.id)
            .join(sample_source, sample_source.id == sample.data_source_id)
            .where(
                sample_source.user_id == user_id,
                sample_source.provider == provider,
                sample.series_type_definition_id == get_series_type_id(series_type),
                sample.recorded_at >= self.model.start_datetime,
                sample.recorded_at <= self.model.end_datetime,
                func.mod(cast(func.extract("epoch", sample.recorded_at), BigInteger), grid_seconds) != 0,
            )
        )
        query = (
            select(self.model.start_datetime, self.model.end_datetime)
            .join(DataSource, DataSource.id == self.model.data_source_id)
            .where(
                DataSource.user_id == user_id,
                DataSource.provider == provider,
                self.model.category == "workout",
                self.model.start_datetime <= end,
                self.model.end_datetime >= start,
            )
        )
        if user_connection_id is not None:
            query = query.where(DataSource.user_connection_id == user_connection_id)
            holds_own = holds_own.where(sample_source.user_connection_id == user_connection_id)
        return [(row.start_datetime, row.end_datetime) for row in db_session.execute(query.where(holds_own.exists()))]

    def _account_scope(
        self,
        db_session: DbSession,
        scope: list,
        user_connection_id: UUID | None,
    ) -> ColumnElement[bool] | None:
        """Which accounts' nights a session arriving through *user_connection_id* may join.

        Merging is for fragments of one night from one device. A participant wearing two
        units of one brand, each on its own account, produces two overlapping nights
        with the same provider and source, and before this they were merged into one -
        the original deleted, the stages concatenated, the times in bed added.

        With at most one account in play there is nobody else's night to join, so the
        lookup is left exactly as it was. That keeps the reconciliation the Apple export
        relies on: an imported night carries no account, and it is meant to merge with
        the same night synced by the app. With two or more, a session joins only nights
        from its own account, and an import - which cannot say whose it is - joins only
        other imports. Over-splitting is visible and reversible; a wrong merge is not.

        The accounts are read from the data sources in *scope* rather than from the
        user's connections, because that is where the nights live: Polar's v4 account,
        for one, files its data under the ``polar`` provider.
        """
        accounts = {
            row[0]
            for row in db_session.query(DataSource.user_connection_id)
            .filter(*scope, DataSource.user_connection_id.is_not(None))
            .distinct()
        }
        if user_connection_id is not None:
            accounts.add(user_connection_id)
        if len(accounts) <= 1:
            return None
        return DataSource.user_connection_id.is_not_distinct_from(user_connection_id)

    def claim_sleep_stored_without_id(self, db_session: DbSession, user_id: UUID, record: EventRecordCreate) -> None:
        """Give the record's external_id to the overlapping night of its provider stored without one.

        For a provider keeping one sleep per date (Polar), an overlapping night is this one, moved or not. Nights
        stored before Polar sleep carried an id, by an old pod during a deploy, or without stages by
        dedupe_polar_sleep have none. Flushed, so the external_id lookup of the save that follows finds it
        and replaces that night.
        """
        stored = self.find_adjacent_sleep_record(
            db_session,
            user_id,
            record.start_datetime,
            record.end_datetime,
            0,
            source=record.source,
            provider=record.provider,
            user_connection_id=self.account_for(db_session, record),
        )
        if stored is not None and stored.external_id is None:
            stored.external_id = record.external_id
            db_session.flush()

    def find_sleep_by_external_id(
        self,
        db_session: DbSession,
        user_id: UUID,
        provider: str,
        external_id: str,
        start_time: datetime,
        user_connection_id: UUID | None = None,
    ) -> EventRecord | None:
        """The user's sleep session from this provider stored under external_id, wherever it sits now.

        Of several, the one starting closest to start_time. Locks the id until commit, so a concurrent
        first delivery waits for this one's insert instead of storing a second night.

        Fork: with two or more accounts of the provider, only *user_connection_id*'s nights match
        (``_account_scope``). Polar files a night under its bare date, so two Polar accounts of one
        participant share that id for the same night, and one must never replace the other's.
        """
        db_session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"sleep:{user_id}:{provider}:{user_connection_id}:{external_id}"},
        )
        scope = [DataSource.user_id == user_id, DataSource.provider == provider]
        account_filter = self._account_scope(db_session, scope, user_connection_id)
        return (
            db_session.query(self.model)
            .join(DataSource, self.model.data_source_id == DataSource.id)
            .options(selectinload(self.model.sleep_detail))
            .filter(
                *scope,
                *([account_filter] if account_filter is not None else []),
                self.model.category == EventCategory.SLEEP,
                self.model.type == "sleep_session",
                self.model.external_id == external_id,
            )
            .order_by(func.abs(func.extract("epoch", self.model.start_datetime - start_time)))
            .with_for_update(of=self.model)
            .first()
        )

    def get_sleep_records_with_details(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_dt: datetime,
        end_dt: datetime,
    ) -> list[tuple[EventRecord, SleepDetails | None]]:
        """Return sleep EventRecords with their SleepDetails that overlap [start_dt, end_dt).

        Uses an outerjoin so sessions with no stage data are still included.
        """
        rows = (
            db_session.query(EventRecord, SleepDetails)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .outerjoin(SleepDetails, SleepDetails.record_id == EventRecord.id)
            .filter(
                DataSource.user_id == user_id,
                EventRecord.category == EventCategory.SLEEP,
                EventRecord.end_datetime >= start_dt,
                EventRecord.start_datetime < end_dt,
            )
            .all()
        )
        return [(event_record, sleep_details) for event_record, sleep_details in rows]

    def get_source_sleep_records(
        self,
        db_session: DbSession,
        data_source_id: UUID,
        ends_from: datetime | None = None,
        ends_before: datetime | None = None,
    ) -> list[tuple[EventRecord, SleepDetails | None]]:
        """A data source's sleep records with their details, those ending in [ends_from, ends_before) when given.
        Stage timelines aren't loaded. Flushes first, so the caller's pending sessions count."""
        db_session.flush()
        query = (
            db_session.query(EventRecord, SleepDetails)
            .outerjoin(SleepDetails, SleepDetails.record_id == EventRecord.id)
            .options(defer(SleepDetails.sleep_stages))
            .filter(EventRecord.data_source_id == data_source_id, EventRecord.category == EventCategory.SLEEP)
            .order_by(EventRecord.start_datetime)
        )
        if ends_from is not None:
            query = query.filter(EventRecord.end_datetime >= ends_from)
        if ends_before is not None:
            query = query.filter(EventRecord.end_datetime < ends_before)
        return [(record, details) for record, details in query.all()]

    def set_nap_flags(self, db_session: DbSession, flags: list[tuple[SleepDetails, bool]]) -> None:
        """Set the nap flag of each sleep details row and flush."""
        for details, is_nap in flags:
            details.is_nap = is_nap
        db_session.flush()


def local_days(source_id: UUID, start: datetime, end: datetime, zone_offset: str | None) -> list[tuple[UUID, date]]:
    """The local days an event starts and ends on: rolling either up recomputes the event's own rows (a day's
    rollup reaches every session overlapping it), and no day row depends on an event. Every day in between
    would queue a 28-day cycle, or a span sent by mistake, a day at a time."""
    first, last = local_date(start, zone_offset), local_date(end, zone_offset)
    return [(source_id, day) for day in sorted({first, last})]
