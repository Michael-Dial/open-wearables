"""Service for daily summaries (sleep, activity, recovery, body)."""

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from app.config import settings
from app.constants.devices_map import infer_device_type_from_model
from app.database import DbSession
from app.models import EventRecord, HealthScore, SeriesSample, User
from app.repositories import EventRecordRepository
from app.repositories.data_point_series_repository import (
    ActiveMinutesResult,
    DataPointSeriesRepository,
    IntensityMinutesResult,
)
from app.repositories.health_score_repository import HealthScoreRepository
from app.repositories.series_aggregate_repository import (
    SeriesAggregateRepository,
    daily_activity,
)
from app.repositories.user_repository import UserRepository
from app.schemas.enums import (
    DeviceType,
    HealthScoreCategory,
    ProviderName,
    SeriesType,
    get_series_type_id,
)
from app.schemas.model_crud.activities import SleepStage
from app.schemas.responses.activity import (
    ActivitySummary,
    ActivityTotals,
    BloodPressure,
    BodyAveraged,
    BodyLatest,
    BodySlowChanging,
    BodySummary,
    HeartRateStats,
    IntensityMinutes,
    RecoverySummary,
    SleepSessionSummary,
    SleepStagesSummary,
    SleepSummary,
    SleepVitalsProvenance,
)
from app.schemas.utils import (
    PaginatedResponse,
    Pagination,
    SourceMetadata,
    TimeseriesMetadata,
)
from app.schemas.utils.metadata import device_metadata_fields
from app.services.aggregate_backfill_service import days_from_samples
from app.services.priority_service import priority_service
from app.services.sources.relay_dedup import (
    RelayDedupPlan,
    build_event_plan,
    build_score_plan,
    build_series_plan,
    relay_dedup_metadata,
)
from app.utils.pagination import (
    decode_activity_cursor,
    encode_activity_cursor,
    encode_cursor,
)
from app.utils.sleep_stages import awakenings, significant_awakenings
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)


def _device_fields_by_id(db: DbSession, user_id: UUID, rows: list[dict]) -> dict[UUID, dict]:
    """Attribution fields for every device the rows reference, in one query.

    These summaries are aggregates over raw columns rather than ORM rows, so the
    relationship SourceMetadata.from_data_source reads is not available here. A user
    owns a handful of devices, so one query up front is cheaper than a join carried
    through the group by, and far cheaper than resolving per row.
    """
    # Imported here rather than at module scope: device_repository reaches into
    # app.services.devices for the identity claim type, so a top-level import would
    # close a cycle through this package's __init__.
    from app.repositories.device_repository import DeviceRepository

    device_ids = {row["device_id"] for row in rows if row.get("device_id")}
    if not device_ids:
        return {}
    devices = DeviceRepository().list_for_user(db, user_id)
    return {d.id: device_metadata_fields(d) for d in devices if d.id in device_ids}


def _attribution(row: dict, device_fields: dict[UUID, dict]) -> dict:
    """The device half of a row's SourceMetadata, registry first.

    The row's own ``device_type`` was inferred from the provider's model string, which
    on a relayed stream names the phone that ran the writing app. Where the registry
    knows better it says so, and device_metadata_fields overwrites the inference.
    """
    fields: dict = {"device_type": row.get("device_type"), "device_id": row.get("device_id")}
    fields.update(device_fields.get(row.get("device_id")) or {})
    return fields


def _account_str(row: Mapping) -> str:
    """The row's account as it sits in a cursor or sort key; empty for none."""
    account = row.get("user_connection_id")
    return str(account) if account else ""


def _activity_key(day: date, row: Mapping) -> tuple:
    """What joins one day's activity rows from their separate queries.

    The account is in it because two units of one brand on two accounts report the
    same source and model: keyed without it, one account's active minutes or workout
    elevation would be read into the other's row.
    """
    return (day, row["source"], row.get("device_model"), row.get("user_connection_id"))


def _page_key(row: Mapping) -> tuple:
    """The activity cursor's ordering, for sorting and for comparing against a cursor."""
    return (row["activity_date"], row["source"] or "", row.get("device_model") or "", _account_str(row))


# Activity summary constants
DEFAULT_MAX_HR = 190  # Assumes ~30 years old when birth_date unavailable
ACTIVE_STEPS_THRESHOLD = 30  # Steps per minute to be considered "active"
METERS_PER_FLOOR = 3.0  # Standard floor height for floors_climbed calculation

# HR zone percentages (as fraction of max HR)
HR_ZONE_LIGHT = (0.50, 0.63)  # 50-63% of max HR
HR_ZONE_MODERATE = (0.64, 0.76)  # 64-76% of max HR
HR_ZONE_VIGOROUS = (0.77, 0.93)  # 77-93% of max HR

# Body summary constants
BP_TIMESTAMP_TOLERANCE_SECONDS = 5  # Max time difference for valid systolic/diastolic pair

BODY_SLOW_CHANGING_SERIES = [
    SeriesType.weight,
    SeriesType.height,
    SeriesType.body_fat_percentage,
    SeriesType.body_mass_index,
    SeriesType.lean_body_mass,
]

BODY_AVERAGED_SERIES = [
    SeriesType.resting_heart_rate,
    SeriesType.heart_rate_variability_sdnn,
    SeriesType.heart_rate_variability_rmssd,
]

# The recovery summary's vitals by the key its rows carry, and the score components that stand in for them.
RECOVERY_SERIES = {
    SeriesType.resting_heart_rate: "resting_heart_rate",
    SeriesType.heart_rate_variability_sdnn: "avg_hrv_sdnn",
    SeriesType.heart_rate_variability_rmssd: "avg_hrv_rmssd",
    SeriesType.oxygen_saturation: "avg_spo2",
}
RECOVERY_COMPONENTS = {
    "resting_heart_rate": "resting_heart_rate",
    "avg_hrv_rmssd": "hrv_rmssd_milli",
    "avg_spo2": "spo2_percentage",
}
# Taken whole from the best-ranked source that has them, as the activity summary's metric groups.
RECOVERY_METRIC_GROUPS: tuple[tuple[str, ...], ...] = (
    *((key,) for key in RECOVERY_SERIES.values()),
    ("sleep_duration_seconds", "sleep_efficiency_percent"),
    ("recovery_score",),
)

# Default settings for body summary
DEFAULT_AVERAGE_PERIOD_DAYS = 7
DEFAULT_LATEST_WINDOW_HOURS = 4


# The series types a daily activity summary is built from. Named once so the aggregate
# query, the archive query and the coverage the relay rule measures all mean the same
# set - a type measured but not covered would be deduplicated on someone else's evidence.
ACTIVITY_SERIES: list[SeriesType] = [
    SeriesType.steps,
    SeriesType.active_energy,
    SeriesType.basal_energy,
    SeriesType.total_energy,
    SeriesType.heart_rate,
    SeriesType.distance_walking_running,
    SeriesType.flights_climbed,
    SeriesType.active_time,
]


def _midnight(day: date) -> datetime:
    """A calendar date as the UTC midnight that starts it."""
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)


def _interruptions_count(sessions: list[dict]) -> int | None:
    """Significant awakenings across the day's main sleeps; None without main sleep or a usable timeline."""
    main_sessions = [s for s in sessions if not s["is_nap"]]
    if not main_sessions:
        return None
    count = 0
    for session in main_sessions:
        durations = awakenings([SleepStage(**stage) for stage in session["sleep_stages"] or []])
        if durations is None:
            return None
        count += significant_awakenings(durations)
    return count


# A sleep row's physiology keys, by the summary field each one fills.
_VITAL_FIELDS = {
    "avg_hr": "avg_heart_rate_bpm",
    "avg_resting_hr": "resting_heart_rate_bpm",
    "avg_hrv_sdnn": "avg_hrv_sdnn_ms",
    "avg_hrv_rmssd": "avg_hrv_rmssd_ms",
    "avg_resp": "avg_respiratory_rate",
    "avg_spo2": "avg_spo2_percent",
}


def _vitals_provenance(provenance: dict | None) -> SleepVitalsProvenance | None:
    """Where each of a night's vitals came from (fork), under the summary field it explains."""
    if not provenance:
        return None
    return SleepVitalsProvenance.model_validate({field: provenance.get(key) for key, field in _VITAL_FIELDS.items()})


class SummariesService:
    """Service for aggregating daily health summaries."""

    def __init__(self):
        self.event_record_repo = EventRecordRepository(EventRecord)
        self.data_point_repo = DataPointSeriesRepository(SeriesSample)
        self.series_aggregate_repo = SeriesAggregateRepository()
        self.user_repo = UserRepository(User)
        self.health_score_repo = HealthScoreRepository(HealthScore)

    # Keys that identify a summary row rather than measure anything on it.
    _NON_METRIC_KEYS: frozenset[str] = frozenset(
        {
            "activity_date",
            "sleep_date",
            "recovery_date",
            "workout_date",
            "provider",
            "source",
            "device_model",
            "device_type",
            "record_id",
            "recorded_at",
        }
    )

    @staticmethod
    def _relay_plan(
        db_session: DbSession,
        user_id: UUID,
        include_redundant_relays: bool,
        *,
        series: list[SeriesType] | None = None,
        categories: list[str] | None = None,
        score_categories: list[str] | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        include_archive: bool = False,
    ) -> RelayDedupPlan | None:
        """The redundant relays a summary must not count, or None when the rule is off.

        A summary reads one kind of row, so each caller asks for the one plan it needs:
        series types for activity, event categories for sleep, score categories for
        recovery. The spans are measured exactly as they are for the underlying
        listings, so a summary and the rows behind it never disagree about what counts.
        """
        if not settings.relay_dedup_enabled or include_redundant_relays:
            return None
        if series is not None:
            plan = build_series_plan(
                db_session,
                user_id,
                [get_series_type_id(t) for t in series],
                start,
                end,
                include_archive=include_archive,
            )
        elif categories is not None:
            plan = build_event_plan(db_session, user_id, categories, start, end)
        else:
            plan = build_score_plan(db_session, user_id, score_categories or [], start, end)
        return plan if plan.applied else None

    @classmethod
    def _populated_metric_count(cls, entry: dict) -> int:
        """How many metrics on this row actually carry a value.

        Used only to break a tie between rows the configured priorities rank
        equally. Zero counts as absent: a row reporting 0 steps measured nothing,
        it just exists.
        """
        count = 0
        for key, value in entry.items():
            if key in cls._NON_METRIC_KEYS or value is None or isinstance(value, bool):
                continue
            if isinstance(value, (int, float, Decimal)):
                count += 1 if value else 0
            elif isinstance(value, dict):
                count += 1 if any(v for v in value.values()) else 0
        return count

    @staticmethod
    def _entry_device_type(entry: dict) -> DeviceType | None:
        """The device type a summary row should be ranked by.

        Prefers the ``device_type`` every summary query selects from ``data_source``:
        it is resolved once at ingest from the hardware model *and* the source name,
        so it is set even when the provider reported no model. Re-deriving it from
        ``device_model`` alone leaves such a row at the 99 sentinel — which is how an
        Apple Watch that HealthKit identified only by name ("Ali's Apple Watch", no
        productType) lost every day to the iPhone that recorded the same date and
        vanished from the summaries. Falls back to inference for legacy rows stored
        before the column was populated.
        """
        stored = entry.get("device_type")
        if stored:
            try:
                return DeviceType(stored)
            except ValueError:
                pass
        inferred = infer_device_type_from_model(entry.get("device_model"))
        return inferred if inferred != DeviceType.UNKNOWN else None

    def _filter_by_priority(
        self,
        db_session: DbSession,
        user_id: UUID,
        results: list[dict] | list,
        date_key: str = "activity_date",
        fill: tuple[tuple[str, ...], ...] = (),
    ) -> list[dict] | list:
        """Filter results to highest priority source per date.

        Args:
            results: List of dicts with date, source (provider), device_model
            date_key: Key name for date field (activity_date or sleep_date)
            fill: Groups of keys the winner lacks entirely, taken whole from the best entry that has any of them

        Returns:
            Filtered list with only highest priority entry per date
        """
        if not results:
            return results

        ranking = priority_service.get_source_ranking(db_session)

        # Group results by date
        by_date: dict[date, list[dict]] = defaultdict(list)
        for result in results:
            dt = result[date_key]
            by_date[dt].append(result)

        # For each date, pick highest priority
        filtered = []
        for dt, entries in by_date.items():
            if len(entries) == 1:
                filtered.append(entries[0])
                continue

            # Sort by priority
            def sort_key(entry: dict) -> tuple[int, int, int, str, str]:
                raw_provider = entry.get("provider") or entry.get("source")
                try:
                    provider = ProviderName(raw_provider)
                except ValueError:
                    provider = ProviderName.UNKNOWN

                device_model = entry.get("device_model")
                device_type = self._entry_device_type(entry)
                provider_priority, device_type_priority = ranking.rank(provider, device_type)

                # Below the configured priorities, prefer the row that actually
                # measured something, then order deterministically. One device can
                # produce several rows for a day - Apple splits a watch across a
                # "Michael's Apple Watch" row and a "Michael's Apple Watch Ultra 3"
                # row - and with an all-equal key the winner fell out of Postgres's
                # arbitrary group order, so a row of zeroes could silently take the
                # day and drop every other source with it.
                return (
                    provider_priority,
                    device_type_priority,
                    -self._populated_metric_count(entry),
                    device_model or "",
                    str(entry.get("source") or ""),
                )

            entries_sorted = sorted(entries, key=sort_key)
            winner = dict(entries_sorted[0]) if fill else entries_sorted[0]
            for keys in fill:
                if all(winner.get(key) is None for key in keys):
                    donor = next((e for e in entries_sorted if any(e.get(key) is not None for key in keys)), None)
                    if donor is not None:
                        winner.update({key: donor.get(key) for key in keys})
            filtered.append(winner)

        return filtered

    def _get_user_max_hr(self, db_session: DbSession, user_id: UUID, reference_date: datetime) -> int:
        """Calculate user's max HR based on age.

        Uses formula: max_hr = 220 - age
        Falls back to DEFAULT_MAX_HR if birth_date is not available.
        """
        user = self.user_repo.get(db_session, user_id)
        if not user or not user.personal_record or not user.personal_record.birth_date:
            return DEFAULT_MAX_HR

        # Calculate age as of the reference date
        birth_date = user.personal_record.birth_date
        age = reference_date.year - birth_date.year
        # Adjust if birthday hasn't occurred yet this year
        if (reference_date.month, reference_date.day) < (birth_date.month, birth_date.day):
            age -= 1

        max_hr = 220 - age
        return max(max_hr, 100)  # Ensure reasonable minimum

    def _get_hr_zone_thresholds(self, max_hr: int) -> dict[str, int]:
        """Calculate HR zone thresholds as percentages of max HR.

        Returns dict with keys: light_min, light_max, moderate_max, vigorous_max
        """
        return {
            "light_min": int(max_hr * HR_ZONE_LIGHT[0]),
            "light_max": int(max_hr * HR_ZONE_LIGHT[1]),
            "moderate_max": int(max_hr * HR_ZONE_MODERATE[1]),
            "vigorous_max": int(max_hr * HR_ZONE_VIGOROUS[1]),
        }

    def get_sleep_summaries(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_date: datetime,
        end_date: datetime,
        cursor: str | None,
        limit: int,
        filter_by_priority: bool = True,
        include_redundant_relays: bool = False,
    ) -> PaginatedResponse[SleepSummary]:
        """Get daily sleep summaries aggregated by date, provider, and device."""
        logger.debug(
            "Fetching sleep summaries",
            user_id=str(user_id),
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
        )

        # Get aggregated data from repository (now returns list of dicts)
        relay_plan = self._relay_plan(
            db_session, user_id, include_redundant_relays, categories=["sleep"], start=start_date, end=end_date
        )
        results = self.event_record_repo.get_sleep_summaries(
            db_session, user_id, start_date, end_date, cursor, limit, relay_plan, page_by_date=filter_by_priority
        )

        # Collapse to the highest-priority source per date, unless the caller
        # wants every source (filter_by_priority=false) — downstream apps that do
        # their own reconciliation need access to all sources' summaries.
        if filter_by_priority:
            results = self._filter_by_priority(db_session, user_id, results, date_key="sleep_date")

        # Check if there's more data
        has_more = len(results) > limit
        if has_more:
            results = results[:limit]

        device_fields = _device_fields_by_id(db_session, user_id, results)

        # Generate cursors
        next_cursor: str | None = None
        previous_cursor: str | None = None

        if results:
            # Use the last result for next cursor
            last_result = results[-1]
            last_date = last_result["sleep_date"]
            last_id = last_result["record_id"]
            last_date_midnight = _midnight(last_date)
            if has_more:
                next_cursor = encode_cursor(last_date_midnight, last_id, "next")

            # Previous cursor if we had a cursor (not first page)
            if cursor:
                first_result = results[0]
                first_date = first_result["sleep_date"]
                first_id = first_result["record_id"]
                first_date_midnight = _midnight(first_date)
                previous_cursor = encode_cursor(first_date_midnight, first_id, "prev")

        # Transform to schema
        data = []
        for result in results:
            # Build sleep stages if any stage data is available
            stages = None
            has_stage_data = any(
                result.get(key) is not None for key in ["deep_minutes", "light_minutes", "rem_minutes", "awake_minutes"]
            )
            if has_stage_data:
                stages = SleepStagesSummary(
                    deep_minutes=result.get("deep_minutes"),
                    light_minutes=result.get("light_minutes"),
                    rem_minutes=result.get("rem_minutes"),
                    awake_minutes=result.get("awake_minutes"),
                )

            hr_avg = result.get("avg_hr")
            avg_hr: int | None = int(round(hr_avg)) if hr_avg is not None else None
            resting_hr = result.get("avg_resting_hr")
            resting_heart_rate_bpm: int | None = int(round(resting_hr)) if resting_hr is not None else None
            avg_hrv_sdnn: float | None = result.get("avg_hrv_sdnn")
            avg_hrv_rmssd: float | None = result.get("avg_hrv_rmssd")
            avg_respiratory_rate: float | None = result.get("avg_resp")
            avg_spo2_percent: float | None = result.get("avg_spo2")

            raw_sessions = result.get("sessions") or []
            sessions = [
                SleepSessionSummary(
                    start_time=s["start_time"],
                    end_time=s["end_time"],
                    zone_offset=s.get("zone_offset"),
                    duration_minutes=s.get("duration_minutes"),
                    is_nap=s["is_nap"],
                )
                for s in raw_sessions
            ]

            main_minutes = result.get("total_duration_minutes")
            nap_minutes = result.get("nap_duration_minutes")
            total_duration_minutes = None
            if main_minutes is not None or nap_minutes is not None:
                total_duration_minutes = (main_minutes or 0) + (nap_minutes or 0)

            main_sessions = [s for s in sessions if not s.is_nap]
            longest_main = max(main_sessions, key=lambda s: s.duration_minutes or 0, default=None)
            start_time = longest_main.start_time if longest_main else result["min_start_time"]
            end_time = longest_main.end_time if longest_main else result["max_end_time"]
            zone_offset = longest_main.zone_offset if longest_main else None

            summary = SleepSummary(
                date=result["sleep_date"],
                source=SourceMetadata(
                    provider=result.get("provider") or "unknown",
                    source=result.get("source"),
                    device=result.get("device_model"),
                    data_source_id=result.get("data_source_id"),
                    user_connection_id=result.get("user_connection_id"),
                    **_attribution(result, device_fields),
                ),
                start_time=start_time,
                end_time=end_time,
                zone_offset=zone_offset,
                duration_minutes=result["total_duration_minutes"],
                total_duration_minutes=total_duration_minutes,
                sessions=sessions or None,
                time_in_bed_minutes=result.get("time_in_bed_minutes"),
                efficiency_percent=result.get("efficiency_percent"),
                stages=stages,
                interruptions_count=_interruptions_count(raw_sessions),
                nap_count=result.get("nap_count"),
                nap_duration_minutes=result.get("nap_duration_minutes"),
                avg_heart_rate_bpm=avg_hr,
                resting_heart_rate_bpm=resting_heart_rate_bpm,
                avg_hrv_sdnn_ms=avg_hrv_sdnn,
                avg_hrv_rmssd_ms=avg_hrv_rmssd,
                avg_respiratory_rate=avg_respiratory_rate,
                avg_spo2_percent=avg_spo2_percent,
                vitals_provenance=_vitals_provenance(result.get("vitals_provenance")),
            )
            data.append(summary)

        return PaginatedResponse(
            data=data,
            pagination=Pagination(
                has_more=has_more,
                next_cursor=next_cursor,
                previous_cursor=previous_cursor,
            ),
            metadata=TimeseriesMetadata(
                sample_count=len(data),
                start_time=start_date,
                end_time=end_date,
                relay_dedup=relay_dedup_metadata(relay_plan),
            ),
        )

    def get_recovery_summaries(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_date: datetime,
        end_date: datetime,
        cursor: str | None,
        limit: int,
        filter_by_priority: bool = True,
        include_redundant_relays: bool = False,
    ) -> PaginatedResponse[RecoverySummary]:
        """Get daily recovery summaries from HealthScore(RECOVERY) records.

        Metrics come from the components JSONB stored alongside the recovery score:
        resting_heart_rate, hrv_rmssd_milli, spo2_percentage.
        """
        relay_plan = self._relay_plan(
            db_session,
            user_id,
            include_redundant_relays,
            score_categories=[HealthScoreCategory.RECOVERY.value],
            start=start_date,
            end=end_date,
        )
        results = self.health_score_repo.get_recovery_summaries(
            db_session,
            user_id,
            start_date,
            end_date,
            cursor,
            limit,
            relay_plan,
            page_by_date=filter_by_priority,
        )

        if filter_by_priority:
            results = self._filter_by_priority(db_session, user_id, results, date_key="recovery_date")

        has_more = len(results) > limit
        if has_more:
            results = results[:limit]

        next_cursor: str | None = None
        previous_cursor: str | None = None

        if results:
            last_result = results[-1]
            if has_more:
                next_cursor = encode_cursor(last_result["recorded_at"], last_result["record_id"], "next")

            if cursor:
                first_result = results[0]
                previous_cursor = encode_cursor(first_result["recorded_at"], first_result["record_id"], "prev")

        device_fields = _device_fields_by_id(db_session, user_id, results)

        data = [
            RecoverySummary(
                date=r["recovery_date"],
                source=SourceMetadata(
                    provider=r.get("provider") or "unknown",
                    source=r.get("source"),
                    device=r.get("device_model"),
                    data_source_id=r.get("data_source_id"),
                    user_connection_id=r.get("user_connection_id"),
                    original_source_name=r.get("original_source_name"),
                    **_attribution(r, device_fields),
                ),
                sleep_duration_seconds=None,
                sleep_efficiency_percent=None,
                resting_heart_rate_bpm=int(r["resting_heart_rate"])
                if r.get("resting_heart_rate") is not None
                else None,
                avg_hrv_rmssd_ms=float(r["hrv_rmssd_milli"]) if r.get("hrv_rmssd_milli") is not None else None,
                avg_spo2_percent=float(r["spo2_percentage"]) if r.get("spo2_percentage") is not None else None,
                recovery_score=r.get("recovery_score"),
            )
            for r in results
        ]

        return PaginatedResponse(
            data=data,
            pagination=Pagination(
                has_more=has_more,
                next_cursor=next_cursor,
                previous_cursor=previous_cursor,
            ),
            metadata=TimeseriesMetadata(
                sample_count=len(data),
                start_time=start_date,
                end_time=end_date,
                relay_dedup=relay_dedup_metadata(relay_plan),
            ),
        )

    def get_activity_summaries(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_date: datetime,
        end_date: datetime,
        cursor: str | None,
        limit: int,
        sort_order: str = "asc",
        filter_by_priority: bool = True,
        include_redundant_relays: bool = False,
    ) -> PaginatedResponse[ActivitySummary]:
        """Get daily activity summaries aggregated by date, provider, and device.

        Aggregates include:
        - Steps (sum from time-series)
        - Distance (sum from time-series)
        - Calories (active + basal from time-series)
        - Elevation (from workouts total_elevation_gain)
        - Floors (from flights_climbed time-series OR elevation)
        - Heart rate stats (avg, max, min)
        - Active/sedentary minutes (based on step threshold)
        - Intensity minutes (HR zones using max HR = 220 - age):
          light 50-63%, moderate 64-76%, vigorous 77-93%

        Only the page's days are aggregated (upstream), so the cost follows the page
        rather than the period. ``filter_by_priority`` and ``include_redundant_relays``
        are the fork's: the first collapses each date to its highest-priority source
        and defaults on here (off on /timeseries - see the pin test), the second keeps
        an aggregator's copy of a maker that is also connected directly.
        """
        logger.debug(
            "Fetching activity summaries",
            user_id=str(user_id),
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
        )

        # What the redundant-relay rule leaves out of every part of this summary. Built
        # once, over the whole period: the aggregate, the archive, the active minutes
        # and the intensity minutes all have to drop the same rows, or a day's steps and
        # its active minutes would come from different sets of sources. The plan's
        # conditions are bounded by the span each direct route covers, so applying it
        # to one page's window drops exactly what it would drop from the period.
        relay_plan = self._relay_plan(
            db_session,
            user_id,
            include_redundant_relays,
            series=ACTIVITY_SERIES,
            start=start_date,
            end=end_date,
            include_archive=True,
        )

        results = self._activity_page_days(
            db_session, user_id, start_date, end_date, cursor, limit, sort_order, relay_plan, filter_by_priority
        )

        # Check for more data
        has_more = len(results) > limit
        if has_more:
            results = results[:limit]

        # Generate cursors
        next_cursor: str | None = None
        previous_cursor: str | None = None

        if results:
            # Next cursor points to last item's compound key
            if has_more:
                last = results[-1]
                next_cursor = encode_activity_cursor(
                    last["activity_date"],
                    last["source"] or "",
                    last.get("device_model"),
                    "next",
                    account_id=_account_str(last),
                )

            # Previous cursor if we had a cursor (not first page)
            if cursor:
                first = results[0]
                previous_cursor = encode_activity_cursor(
                    first["activity_date"],
                    first["source"] or "",
                    first.get("device_model"),
                    "prev",
                    account_id=_account_str(first),
                )

        # The per-day extras, for this page's dates only.
        page_dates = [r["activity_date"] for r in results]
        page_start = _midnight(min(page_dates)) if page_dates else start_date
        page_end = _midnight(max(page_dates)) + timedelta(days=1) if page_dates else start_date

        # Get workout aggregates (elevation, distance, energy from workouts)
        workout_aggregates = self.event_record_repo.get_daily_workout_aggregates(
            db_session,
            user_id,
            page_start,
            page_end,
            self._relay_plan(
                db_session, user_id, include_redundant_relays, categories=["workout"], start=start_date, end=end_date
            ),
        )

        # Build lookup dict for workout data by (date, source, device, account)
        # Keyed by provider as well (upstream #1863): two providers can report one device
        # under the same source name, and only the row's own provider's workouts are its own.
        workout_lookup: dict[tuple, dict] = {
            (*_activity_key(wa["workout_date"], wa), wa.get("provider")): wa for wa in workout_aggregates
        }

        # Get active/sedentary minutes from step data
        activity_minutes = self.data_point_repo.get_daily_active_minutes(
            db_session,
            user_id,
            page_start,
            page_end,
            active_threshold=ACTIVE_STEPS_THRESHOLD,
            relay_plan=relay_plan,
        )

        # Build lookup for activity minutes
        activity_lookup: dict[tuple, ActiveMinutesResult] = {
            _activity_key(am["activity_date"], am): am for am in activity_minutes
        }

        # Get intensity minutes from HR data
        # Calculate HR zone thresholds based on user's max HR (220 - age)
        max_hr = self._get_user_max_hr(db_session, user_id, start_date)
        hr_zones = self._get_hr_zone_thresholds(max_hr)
        intensity_minutes_data = self.data_point_repo.get_daily_intensity_minutes(
            db_session,
            user_id,
            page_start,
            page_end,
            light_min=hr_zones["light_min"],
            light_max=hr_zones["light_max"],
            moderate_max=hr_zones["moderate_max"],
            vigorous_max=hr_zones["vigorous_max"],
            relay_plan=relay_plan,
        )

        # Build lookup for intensity minutes
        intensity_lookup: dict[tuple, IntensityMinutesResult] = {
            _activity_key(im["activity_date"], im): im for im in intensity_minutes_data
        }

        # Transform to schema
        data = []
        for result in results:
            # Look up workout data for this day/provider/device
            result_key = _activity_key(result["activity_date"], result)
            workout_data = workout_lookup.get((*result_key, result.get("provider")), {})
            activity_data = activity_lookup.get(result_key, {})
            intensity_data = intensity_lookup.get(result_key, {})

            # Get elevation from workouts
            elevation_meters = workout_data.get("elevation_meters")

            # Calculate floors: prefer flights_climbed from time-series, fallback to elevation
            flights_climbed = result.get("flights_climbed_sum")
            if flights_climbed is not None:
                floors_climbed = flights_climbed
            elif elevation_meters is not None and elevation_meters > 0:
                floors_climbed = int(elevation_meters / METERS_PER_FLOOR)
            else:
                floors_climbed = None

            # Distance from time-series only
            # Note: workout distance (from WorkoutDetails) is typically a subset of daily distance,
            # not additive - providers report daily totals that include workout distance
            ts_distance = result.get("distance_sum")
            total_distance = float(ts_distance) if ts_distance is not None else None

            # Build heart rate stats if available
            hr_stats = None
            if result.get("hr_avg") is not None:
                hr_stats = HeartRateStats(
                    avg_bpm=result.get("hr_avg"),
                    max_bpm=result.get("hr_max"),
                    min_bpm=result.get("hr_min"),
                )

            # Calculate total calories from time-series data
            # Note: workout energy (from WorkoutDetails) is typically a subset of active_energy,
            # not additive - providers report daily totals that include workout calories
            active_cal = result.get("active_energy_sum")
            basal_cal = result.get("basal_energy_sum")
            total_cal = result.get("total_energy_sum")
            if total_cal is None and active_cal is not None and basal_cal is not None:
                total_cal = active_cal + basal_cal

            # Active minutes: prefer the provider-reported daily active time (Garmin
            # activeTimeInSeconds, Oura high+medium+low activity time, Polar active_duration).
            # Fall back to the step-threshold heuristic only when the provider doesn't report it.
            # Sedentary stays on the step-threshold path (no cross-provider source yet).
            active_mins = result.get("active_time_minutes")
            if active_mins is None:
                active_mins = activity_data.get("active_minutes")
            sedentary_mins = activity_data.get("sedentary_minutes")

            # Get intensity minutes from HR data
            intensity_mins = None
            if intensity_data:
                light = intensity_data.get("light_minutes", 0)
                moderate = intensity_data.get("moderate_minutes", 0)
                vigorous = intensity_data.get("vigorous_minutes", 0)
                intensity_mins = IntensityMinutes(
                    light=light,
                    moderate=moderate,
                    vigorous=vigorous,
                )

            summary = ActivitySummary(
                date=result["activity_date"],
                source=SourceMetadata(
                    provider=result.get("provider") or "unknown",
                    source=result.get("source"),
                    device=result.get("device_model"),
                    device_type=result.get("device_type"),
                    user_connection_id=result.get("user_connection_id"),
                ),
                steps=result.get("steps_sum"),
                distance_meters=total_distance,
                floors_climbed=floors_climbed,
                elevation_meters=elevation_meters,
                active_calories_kcal=active_cal,
                total_calories_kcal=total_cal,
                active_minutes=active_mins,
                sedentary_minutes=sedentary_mins,
                intensity_minutes=intensity_mins,
                heart_rate=hr_stats,
            )
            data.append(summary)

        return PaginatedResponse(
            data=data,
            pagination=Pagination(
                has_more=has_more,
                next_cursor=next_cursor,
                previous_cursor=previous_cursor,
            ),
            metadata=TimeseriesMetadata(
                sample_count=len(data),
                start_time=start_date,
                end_time=end_date,
                relay_dedup=relay_dedup_metadata(relay_plan),
            ),
        )

    def get_activity_totals(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_date: datetime,
        end_date: datetime,
        include_redundant_relays: bool = False,
    ) -> ActivityTotals:
        """The daily summaries' steps, distance and active energy, added up over the period.

        Only the daily sums: the per-day extras the summaries attach (workouts, active
        and intensity minutes) are most of their cost and none of a total. The same days
        the default summaries return - one per date after source priority, with the same
        redundant relays left out - so a total matches what paging through them adds up to.
        """
        relay_plan = self._relay_plan(
            db_session,
            user_id,
            include_redundant_relays,
            series=ACTIVITY_SERIES,
            start=start_date,
            end=end_date,
            include_archive=True,
        )
        days = self._activity_days(db_session, user_id, start_date, end_date, relay_plan, filter_by_priority=True)
        steps = [float(day["steps_sum"]) for day in days if day.get("steps_sum") is not None]
        return ActivityTotals(
            days=len(days),
            steps=round(sum(steps)),
            distance_meters=sum(float(day.get("distance_sum") or 0) for day in days),
            active_calories_kcal=sum(float(day.get("active_energy_sum") or 0) for day in days),
            avg_steps=round(sum(steps) / len(steps)) if steps else None,
        )

    def _activity_days(
        self,
        db_session: DbSession,
        user_id: UUID,
        start: datetime,
        end: datetime,
        relay_plan: "RelayDedupPlan | None",
        filter_by_priority: bool,
    ) -> list[dict]:
        """The rows for [start, end) from the day aggregates, collapsed per date when asked.

        One row per day, device and account (daily_activity keys on the account), with an
        aggregator's day left out where the brand's own API covers it. Archived days need no
        merge any more: the aggregate backfill copied them into the day rows.

        Sorted by the full cursor key, not the date alone: the cursor compares on
        (date, source, device, account), which only walks a list sorted the same way.
        Sorted by date only, a day holding several sources could skip or repeat a row
        at a page boundary.
        """
        results = daily_activity(db_session, user_id, start, end, days_from_samples(db_session), relay_plan)
        # Upstream #1863: a day with a workout but no time series still gets a row. The
        # workout read hides redundant relays whenever the series read does.
        workout_plan = (
            self._relay_plan(db_session, user_id, False, categories=["workout"], start=start, end=end)
            if relay_plan is not None
            else None
        )
        results = self._add_workout_only_days(db_session, user_id, start, end, results, workout_plan)
        if filter_by_priority:
            results = self._filter_by_priority(db_session, user_id, results, date_key="activity_date")
        return sorted(results, key=_page_key)

    def _add_workout_only_days(
        self,
        db_session: DbSession,
        user_id: UUID,
        start: datetime,
        end: datetime,
        results: list,
        relay_plan: "RelayDedupPlan | None" = None,
    ) -> list:
        """Add an empty row per source for dates that have workouts but no time-series data."""
        covered = {r["activity_date"] for r in results}
        extra = [
            {
                "activity_date": wa["workout_date"],
                "provider": wa["provider"],
                "source": wa["source"],
                "device_model": wa["device_model"],
                "device_type": wa["device_type"],
                # The account keys the day's row like every other activity row (_activity_key).
                "user_connection_id": wa.get("user_connection_id"),
                "steps_sum": None,
                "active_energy_sum": None,
                "basal_energy_sum": None,
                "total_energy_sum": None,
                "hr_avg": None,
                "hr_max": None,
                "hr_min": None,
                "distance_sum": None,
                "flights_climbed_sum": None,
                "active_time_minutes": None,
            }
            for wa in self.event_record_repo.get_daily_workout_aggregates(db_session, user_id, start, end, relay_plan)
            if wa["workout_date"] not in covered
        ]
        if not extra:
            return results
        return sorted([*results, *extra], key=lambda r: r["activity_date"])

    def _activity_page_days(
        self,
        db_session: DbSession,
        user_id: UUID,
        start_date: datetime,
        end_date: datetime,
        cursor: str | None,
        limit: int,
        sort_order: str,
        relay_plan: "RelayDedupPlan | None",
        filter_by_priority: bool,
    ) -> list[dict]:
        """The rows for one page, in page order, plus one more if there is a next page.

        Aggregates a window that starts limit + 2 days wide from where the page
        begins, and widens it fourfold until it holds enough rows or reaches the
        edge of the period. A user with daily data needs one pass; a sparse one a few.
        Unfiltered, a day can hold several rows, so the window holds at least as many
        rows as days and a dense multi-source user still needs only one pass.
        """
        cursor_date: date | None = None
        direction = "next"
        cursor_key: tuple = ()
        if cursor:
            cursor_date, cursor_provider, cursor_device, cursor_account, direction = decode_activity_cursor(cursor)
            cursor_key = (cursor_date, cursor_provider, cursor_device or "", cursor_account or "")
        # Which way the page runs from its anchor: into the past, or the future.
        backwards = (sort_order == "desc") == (direction != "prev")

        # The page, one more to tell there is a next, and the cursor's own day,
        # which the window holds and the cursor then drops.
        span = timedelta(days=limit + 2)
        # A window over half the period is not worth a second, wider pass.
        if span * 2 >= end_date - start_date:
            span = end_date - start_date
        while True:
            if backwards:
                anchor = min(end_date, _midnight(cursor_date) + timedelta(days=1)) if cursor_date else end_date
                window = (max(start_date, anchor - span), anchor)
                complete = window[0] <= start_date
            else:
                anchor = max(start_date, _midnight(cursor_date)) if cursor_date else start_date
                window = (anchor, min(end_date, anchor + span))
                complete = window[1] >= end_date

            results = self._activity_days(db_session, user_id, *window, relay_plan, filter_by_priority)
            if sort_order == "desc":
                results = list(reversed(results))

            # Compound key (date, source, device, account), so a date two sources or two
            # accounts share is not skipped. A backwards page keeps the keys below the
            # cursor, else above.
            if cursor:
                results = [
                    r for r in results if (_page_key(r) < cursor_key if backwards else _page_key(r) > cursor_key)
                ]
                if direction == "prev":
                    results = list(reversed(results))

            if complete or len(results) > limit:
                return results
            span *= 4

    def _calculate_age(self, birth_date: date, reference_date: date) -> int:
        """Calculate age in years from birth date to reference date."""
        age = reference_date.year - birth_date.year
        # Adjust if birthday hasn't occurred yet this year
        if (reference_date.month, reference_date.day) < (birth_date.month, birth_date.day):
            age -= 1
        return age

    def _calculate_bmi(self, weight_kg: float | None, height_cm: float | None) -> float | None:
        """Calculate BMI from weight (kg) and height (cm).

        BMI = weight(kg) / height(m)^2
        """
        if weight_kg is None or height_cm is None or height_cm <= 0:
            return None
        height_m = height_cm / 100.0
        bmi = weight_kg / (height_m * height_m)
        return round(bmi, 1)

    def get_body_summary(
        self,
        db_session: DbSession,
        user_id: UUID,
        average_period_days: int = DEFAULT_AVERAGE_PERIOD_DAYS,
        latest_window_hours: int = DEFAULT_LATEST_WINDOW_HOURS,
    ) -> BodySummary | None:
        """Get comprehensive body metrics with semantic grouping.

        Returns body data organized into three categories:
        - slow_changing: Slow-changing values (weight, height, body fat, muscle mass, BMI, age)
        - averaged: Vitals averaged over a period (resting HR, HRV)
        - latest: Point-in-time readings only if recent (body temperature, blood pressure)

        Args:
            average_period_days: Days to average vitals over (1-7)
            latest_window_hours: Hours for "latest" readings to be considered valid (1-24)

        Returns:
            BodySummary with structured data, or None if no data exists

        Raises:
            ValueError: If parameters are out of valid range
        """
        if not 1 <= average_period_days <= 7:
            raise ValueError("average_period_days must be between 1 and 7")
        if not 1 <= latest_window_hours <= 24:
            raise ValueError("latest_window_hours must be between 1 and 24")

        logger.debug(
            "Fetching body summary",
            user_id=str(user_id),
            average_period_days=average_period_days,
            latest_window_hours=latest_window_hours,
        )

        now = datetime.now(timezone.utc)

        # Get user for age calculation
        user = self.user_repo.get(db_session, user_id)
        birth_date = None
        if user and user.personal_record:
            birth_date = user.personal_record.birth_date

        ranking = priority_service.get_source_ranking(db_session)

        # --- SLOW-CHANGING: the preferred source's reading on each metric's newest day ---
        slow_changing_values = self.data_point_repo.get_ranked_latest_values(
            db_session, user_id, now, BODY_SLOW_CHANGING_SERIES, ranking
        )

        weight_data = slow_changing_values.get(SeriesType.weight)
        height_data = slow_changing_values.get(SeriesType.height)
        body_fat_data = slow_changing_values.get(SeriesType.body_fat_percentage)
        muscle_mass_data = slow_changing_values.get(SeriesType.lean_body_mass)
        bmi_data = slow_changing_values.get(SeriesType.body_mass_index)

        weight_kg = weight_data.value if weight_data else None
        height_cm = height_data.value if height_data else None
        body_fat_pct = body_fat_data.value if body_fat_data else None
        muscle_mass_kg = muscle_mass_data.value if muscle_mass_data else None

        # Use stored BMI if available, otherwise calculate from weight and height
        bmi = bmi_data.value if bmi_data else self._calculate_bmi(weight_kg, height_cm)

        # Calculate age
        age = self._calculate_age(birth_date, now.date()) if birth_date else None

        # The source named is the best-ranked of those the slow-changing values came from, the newest among equals.
        named = min(
            (data for data in (weight_data, height_data, body_fat_data, muscle_mass_data, bmi_data) if data),
            key=lambda data: (*ranking.rank(data.provider, data.device_type), -data.recorded_at.timestamp()),
            default=None,
        )
        provider = "unknown"
        source_name = None
        device_id = None
        device_type = None
        if named:
            provider = named.provider or "unknown"
            source_name = named.source
            device_id = named.device_model
            device_type = named.device_type

        body_slow_changing = BodySlowChanging(
            weight_kg=weight_kg,
            height_cm=height_cm,
            body_fat_percent=body_fat_pct,
            muscle_mass_kg=muscle_mass_kg,
            bmi=bmi,
            age=age,
        )

        # --- AVERAGED: the vitals' day values over the period ---
        # A resting pulse or a night's HRV is a day value for most providers, so the day rows hold every
        # device's: the provider's where it sent one, ours rolled up from the samples where it did not.
        period_end = now
        period_start = now - timedelta(days=average_period_days)

        first_day, last_day = period_start.date(), period_end.date()
        nights = self.event_record_repo.night_values(
            db_session, user_id, [get_series_type_id(t) for t in BODY_AVERAGED_SERIES], first_day, last_day
        )
        averages = self.series_aggregate_repo.period_averages(
            db_session,
            user_id,
            BODY_AVERAGED_SERIES,
            first_day,
            last_day,
            ranking,
            nights,
            days_from_samples(db_session),
        )

        resting_hr_avg = averages.get(SeriesType.resting_heart_rate)
        resting_hr = int(round(resting_hr_avg)) if resting_hr_avg else None
        hrv_sdnn_raw = averages.get(SeriesType.heart_rate_variability_sdnn)
        hrv_sdnn_avg = round(hrv_sdnn_raw, 1) if hrv_sdnn_raw is not None else None
        hrv_rmssd_raw = averages.get(SeriesType.heart_rate_variability_rmssd)
        hrv_rmssd_avg = round(hrv_rmssd_raw, 1) if hrv_rmssd_raw is not None else None

        body_averaged = BodyAveraged(
            period_days=average_period_days,
            resting_heart_rate_bpm=resting_hr,
            avg_hrv_sdnn_ms=hrv_sdnn_avg,
            avg_hrv_rmssd_ms=hrv_rmssd_avg,
            period_start=period_start,
            period_end=period_end,
        )

        # --- LATEST: Get recent point-in-time readings ---
        latest_window_start = now - timedelta(hours=latest_window_hours)

        def latest_reading(series_type: SeriesType) -> tuple[float, datetime] | None:
            return self.data_point_repo.get_latest_reading_within_window(
                db_session, user_id, series_type, latest_window_start, now, ranking
            )

        body_temp_reading = latest_reading(SeriesType.body_temperature)
        # Whoop and Polar report skin temperature once a night, as a day value.
        skin_temp_reading = latest_reading(SeriesType.skin_temperature) or self.series_aggregate_repo.latest_day_value(
            db_session, user_id, SeriesType.skin_temperature, latest_window_start.date(), ranking
        )
        # Get blood pressure readings within the window
        bp_systolic_reading = latest_reading(SeriesType.blood_pressure_systolic)
        bp_diastolic_reading = latest_reading(SeriesType.blood_pressure_diastolic)

        body_temp_celsius, body_temp_measured_at = body_temp_reading or (None, None)
        skin_temp_celsius, skin_temp_measured_at = skin_temp_reading or (None, None)

        # Blood pressure readings are only meaningful as a pair recorded at the same time.
        # Validate that both readings exist and their timestamps match within tolerance.
        # This guards against inconsistent or corrupted data where systolic and diastolic
        # might come from different measurement sessions.
        blood_pressure = None
        bp_measured_at = None

        if bp_systolic_reading and bp_diastolic_reading:
            systolic, systolic_at = bp_systolic_reading
            diastolic, diastolic_at = bp_diastolic_reading
            if abs((systolic_at - diastolic_at).total_seconds()) <= BP_TIMESTAMP_TOLERANCE_SECONDS:
                blood_pressure = BloodPressure(
                    avg_systolic_mmhg=int(round(systolic)),
                    avg_diastolic_mmhg=int(round(diastolic)),
                    # For single point-in-time reading, no min/max/count needed
                    max_systolic_mmhg=None,
                    max_diastolic_mmhg=None,
                    min_systolic_mmhg=None,
                    min_diastolic_mmhg=None,
                    reading_count=1,
                )
                bp_measured_at = max(systolic_at, diastolic_at)

        # Check if we have any data at all
        has_slow_changing = any([weight_kg, height_cm, body_fat_pct, muscle_mass_kg])
        has_averaged = any([resting_hr, hrv_sdnn_avg, hrv_rmssd_avg])
        has_latest = any([body_temp_celsius, skin_temp_celsius, blood_pressure])

        if not (has_slow_changing or has_averaged or has_latest):
            return None

        body_latest = BodyLatest(
            body_temperature_celsius=body_temp_celsius,
            body_temperature_measured_at=body_temp_measured_at,
            skin_temperature_celsius=skin_temp_celsius,
            skin_temperature_measured_at=skin_temp_measured_at,
            blood_pressure=blood_pressure,
            blood_pressure_measured_at=bp_measured_at,
        )

        return BodySummary(
            source=SourceMetadata(
                provider=provider,
                source=source_name,
                device=device_id,
                device_type=device_type,
            ),
            slow_changing=body_slow_changing,
            averaged=body_averaged,
            latest=body_latest,
        )


summaries_service = SummariesService()
