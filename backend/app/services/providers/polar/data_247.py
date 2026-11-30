from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from http import HTTPStatus
from typing import Any, TypeVar
from uuid import UUID, uuid4

from pydantic import BaseModel, ValidationError

from app.config import settings
from app.constants.series_types.polar import (
    ANS_CHARGE_STATUS_LABELS,
    BODY_TEMP_SERIES_TYPE,
    CIRCADIAN_QUALITY_LABELS,
    CIRCADIAN_QUALITY_VALUES,
    GRADE_CLASSIFICATION_LABELS,
    HYPNOGRAM_STAGE_MAP,
    NIGHTLY_RECHARGE_STATUS_LABELS,
    SLEEP_INERTIA_LABELS,
)
from app.database import DbSession
from app.models import DataSource
from app.repositories.data_point_series_repository import WriteCounts
from app.repositories.user_connection_repository import UserConnectionRepository
from app.schemas.enums import (
    EventCategory,
    HealthScoreCategory,
    ProviderName,
    SampleRoute,
    SeriesType,
    daily_total_flag,
)
from app.schemas.model_crud.activities import (
    CalendarPeriod,
    EventRecordCreate,
    EventRecordDetailCreate,
    HealthScoreCreate,
    ScoreComponent,
    SleepStage,
    TimeSeriesSampleCreate,
)
from app.schemas.providers.polar import (
    CardioLoadJSON,
    ContinuousHeartRateJSON,
    DailyActivityJSON,
    NightlyRechargeJSON,
    PhysicalInfoJSON,
    PolarWebhookEventType,
    SleepJSON,
)
from app.schemas.providers.polar.elixir import (
    BodyTemperaturePeriodJSON,
    EcgTestResultJSON,
    SkinTemperatureJSON,
    Spo2TestResultJSON,
    Spo2TestStatus,
)
from app.schemas.providers.polar.sleepwise import (
    AlertnessJSON,
    CircadianBedtimeJSON,
    CircadianBedtimeQuality,
    CircadianBedtimeResultType,
    GradeType,
)
from app.services.devices.source_observations import blank_values, record_provider_observations
from app.services.event_record_service import event_record_service
from app.services.health_score_service import health_score_service
from app.services.providers.api_client import make_authenticated_request
from app.services.providers.polar.coverage import ACTIVITY_SERIES, PHYSICAL_INFO_SERIES
from app.services.providers.polar.v4_data import polar_v4_data
from app.services.providers.sync_247_result import Sync247Result
from app.services.providers.templates.base_247_data import Base247DataTemplate
from app.services.providers.templates.base_oauth import BaseOAuthTemplate
from app.services.raw_payload_storage import store_raw_payload
from app.services.timeseries_service import timeseries_service
from app.utils.connection_context import get_active_connection_id
from app.utils.conversion import seconds_to_minutes, sum_optional
from app.utils.dates import offset_of, offset_to_iso
from app.utils.exceptions import ProviderError
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)

_T = TypeVar("_T", bound=BaseModel)


def _clear_of_daily_totals(at: datetime) -> datetime:
    """``at``, or one second later when it falls on a UTC midnight, where Polar daily totals sit."""
    if at.hour == at.minute == at.second == at.microsecond == 0:
        return at + timedelta(seconds=1)
    return at


def _expand_repeated_steps(points: list[tuple[datetime, int]], interval: timedelta) -> dict[datetime, int]:
    """Polar omits a sample repeating the previous count, so a longer gap after a non-zero one holds repeats."""
    expanded: dict[datetime, int] = {}
    next_times: list[datetime | None] = [at for at, _ in points[1:]]
    for (at, count), next_at in zip(points, [*next_times, None], strict=True):
        repeats = (next_at - at) // interval if count and next_at and interval > timedelta(0) else 1
        for step in range(max(repeats, 1)):
            expanded[at + step * interval] = count
    return expanded


class Polar247Data(Base247DataTemplate):
    def __init__(
        self,
        provider_name: str,
        api_base_url: str,
        oauth: BaseOAuthTemplate,
    ):
        super().__init__(provider_name, api_base_url, oauth)
        self.connection_repo = UserConnectionRepository()

    def _make_api_request(
        self,
        db: DbSession,
        user_id: UUID,
        endpoint: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        try:
            result = make_authenticated_request(
                db=db,
                user_id=user_id,
                connection_repo=self.connection_repo,
                oauth=self.oauth,
                api_base_url=self.api_base_url,
                provider_name=self.provider_name,
                endpoint=endpoint,
                method="GET",
                params=params,
                headers=headers,
            )
            store_raw_payload(
                source="api_response",
                provider="polar",
                payload=result,
                user_id=str(user_id),
                trace_id=endpoint,
            )
            return result
        except ProviderError as e:
            # 404 = no data for this date / feature not available on this device
            # 204 No Content: api_client fails to parse the empty body as JSON
            if e.upstream_status in (HTTPStatus.NOT_FOUND, HTTPStatus.NO_CONTENT):
                return None
            raise

    def _parse_time_key(self, key: str) -> time:
        parts = key.split(":")
        h, m = int(parts[0]), int(parts[1])
        s = int(parts[2]) if len(parts) > 2 else 0
        return time(h, m, s)

    def _hhmm_to_datetimes(
        self,
        items: dict[str, Any],
        anchor: datetime,
    ) -> list[tuple[datetime, Any]]:
        """Convert dict[HH:MM or HH:MM:SS, value] to [(datetime, value)], handling midnight crossover."""
        result: list[tuple[datetime, Any]] = []
        current_date = anchor.date()
        prev_t: time | None = None
        for key, val in items.items():
            t = self._parse_time_key(key)
            if prev_t is not None and t < prev_t:
                current_date += timedelta(days=1)
            result.append((datetime.combine(current_date, t, tzinfo=anchor.tzinfo), val))
            prev_t = t
        return result

    def _parse(self, raw: dict[str, Any], schema: type[_T], user_id: UUID, context: str) -> _T | None:
        try:
            return schema.model_validate(raw)
        except ValidationError as e:
            logger.warning(
                "Polar validation error", provider="polar", context=context, user_id=str(user_id), error=str(e)
            )
            return None

    # -------------------------------------------------------------------------
    # Sleep - GET /v3/users/sleep, GET /v3/users/sleep/{date} and GET /v3/users/sleep/available
    # -------------------------------------------------------------------------

    @staticmethod
    def _night_window(night: dict[str, Any]) -> tuple[datetime, datetime] | None:
        try:
            start, end = datetime.fromisoformat(night["start_time"]), datetime.fromisoformat(night["end_time"])
        except (KeyError, TypeError, ValueError):
            return None
        return (start, end) if start.tzinfo and end.tzinfo else None

    def _get_available_sleep(self, db: DbSession, user_id: UUID) -> dict[date, tuple[datetime, datetime] | None]:
        """Dates with sleep in the last 28 days, with the night's start and end when Polar gives them."""
        response = self._make_api_request(db, user_id, "/v3/users/sleep/available")
        nights = (response or {}).get("available", [])
        return {date.fromisoformat(night["date"]): self._night_window(night) for night in nights if night.get("date")}

    @staticmethod
    def _unstored_late_nights(
        db: DbSession, user_id: UUID, late: dict[date, tuple[datetime, datetime] | None]
    ) -> set[date]:
        """Late nights with no stored Polar sleep by id or, as after a merge with the next night, by overlap.

        Fork: nights are keyed by the bare date (not upstream's ``sleep-<date>``), and both checks stay within
        the account being synced, so a second Polar account's night never hides this one's.
        """
        connection_id = get_active_connection_id()
        stored = event_record_service.crud.get_by_external_ids(
            db, user_id, [d.isoformat() for d in late], provider=ProviderName.POLAR
        )
        if connection_id is not None and stored:
            # Only this account's nights count as stored
            own_sources = {
                source_id
                for (source_id,) in db.query(DataSource.id).filter(
                    DataSource.id.in_({record.data_source_id for record in stored.values()}),
                    DataSource.user_connection_id == connection_id,
                )
            }
            stored = {key: record for key, record in stored.items() if record.data_source_id in own_sources}
        stored_ids = set(stored)
        late = {d: window for d, window in late.items() if d.isoformat() not in stored_ids}
        windows = [window for window in late.values() if window]
        if not windows:
            return set(late)
        stored = event_record_service.crud.sleep_windows(
            db,
            user_id,
            min(s for s, _ in windows),
            max(e for _, e in windows),
            ProviderName.POLAR,
            connection_id,
        )
        return {
            d
            for d, window in late.items()
            if window is None or not any(s < window[1] and e > window[0] for s, e in stored)
        }

    def get_sleep_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        date_range = {
            start_time.date() + timedelta(days=i) for i in range((end_time.date() - start_time.date()).days + 1)
        }
        available = self._get_available_sleep(db, user_id)
        # Nights show up in /sleep/available after the watch syncs, often after their date left the window
        late = {d: window for d, window in available.items() if d not in date_range}
        late_dates = self._unstored_late_nights(db, user_id, late) if late else set()
        sleep_data = []
        for d in sorted(date_range.intersection(available) | late_dates):
            response = self._make_api_request(db, user_id, f"/v3/users/sleep/{d.isoformat()}")
            if response:
                sleep_data.append(response)
        return sleep_data

    def _parse_hypnogram(
        self,
        hypnogram: dict[str, int],
        sleep_start: datetime,
        sleep_end: datetime,
    ) -> list[SleepStage]:
        entries = self._hhmm_to_datetimes(hypnogram, sleep_start)
        if not entries:
            return []

        # Group consecutive runs of the same stage into a single SleepStage
        stages: list[SleepStage] = []
        group_start, current_val = entries[0]

        for dt, stage_val in entries[1:]:
            if stage_val != current_val:
                stage_type = HYPNOGRAM_STAGE_MAP.get(current_val)
                if stage_type is not None:
                    stages.append(SleepStage(stage=stage_type, start_time=group_start, end_time=dt))
                group_start = dt
                current_val = stage_val

        stage_type = HYPNOGRAM_STAGE_MAP.get(current_val)
        if stage_type is not None:
            stages.append(SleepStage(stage=stage_type, start_time=group_start, end_time=sleep_end))
        return stages

    def _parse_sleep_hr_samples(
        self,
        hr_samples: dict[str, int],
        sleep_start: datetime,
        user_id: UUID,
    ) -> list[TimeSeriesSampleCreate]:
        return [
            TimeSeriesSampleCreate(
                route=SampleRoute.POLAR_SLEEP,
                id=uuid4(),
                user_id=user_id,
                provider=ProviderName.POLAR,
                source=ProviderName.POLAR,
                recorded_at=dt,
                value=bpm,
                series_type=SeriesType.heart_rate,
            )
            # _recharge_times, not _hhmm_to_datetimes: a night that starts at 23:5x with its
            # first sample after midnight would otherwise land a whole day early, on top of
            # the night before.
            for dt, bpm in self._recharge_times(hr_samples, sleep_start)
        ]

    SleepNormalized = tuple[
        EventRecordCreate, EventRecordDetailCreate, HealthScoreCreate | None, list[TimeSeriesSampleCreate]
    ]

    def normalize_sleep(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
    ) -> list[SleepNormalized]:  # ty:ignore[incompatible-method-override]
        results: list[Polar247Data.SleepNormalized] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, SleepJSON, user_id, "sleep")) is None:
                continue
            if not parsed.date or not parsed.sleep_start_time or not parsed.sleep_end_time:
                logger.warning(
                    "Sleep record missing date or start/end time",
                    provider="polar",
                    user_id=str(user_id),
                    date=parsed.date,
                )
                continue

            sleep_id = uuid4()
            start_dt = datetime.fromisoformat(parsed.sleep_start_time)
            end_dt = datetime.fromisoformat(parsed.sleep_end_time)
            duration_seconds = int((end_dt - start_dt).total_seconds())

            light_s = parsed.light_sleep
            deep_s = parsed.deep_sleep
            rem_s = parsed.rem_sleep
            awake_s = parsed.total_interruption_duration
            # Sleep Polar couldn't stage (a loose strap, say) is still sleep
            asleep_s = sum_optional(light_s, deep_s, rem_s, parsed.unrecognized_sleep_stage)
            # Polar reports no efficiency. Its "actual sleep" share is the night minus its interruptions,
            # all the time awake between falling asleep and waking up, over the night
            efficiency_score = (
                round(Decimal(duration_seconds - awake_s) * 100 / duration_seconds, 2)
                if awake_s is not None and duration_seconds > 0 and 0 <= awake_s <= duration_seconds
                else None
            )
            sleep_stages = self._parse_hypnogram(parsed.hypnogram, start_dt, end_dt) if parsed.hypnogram else None

            record = EventRecordCreate(
                id=sleep_id,
                category=EventCategory.SLEEP,
                type="sleep_session",
                source_name="Polar",
                # Stable per-night key. Without it, re-syncing the same night can't be
                # recognised as a re-ingestion, so it takes the merge path and sums
                # sleep_time_in_bed_minutes into the existing row on every sync.
                external_id=parsed.date or start_dt.date().isoformat(),
                source=ProviderName.POLAR,
                provider_device_id=parsed.device_id,
                duration_seconds=duration_seconds,
                start_datetime=start_dt,
                end_datetime=end_dt,
                zone_offset=offset_of(start_dt),
                provider=ProviderName.POLAR,
                user_id=user_id,
            )
            detail = EventRecordDetailCreate(
                record_id=sleep_id,
                sleep_total_duration_minutes=seconds_to_minutes(asleep_s),
                sleep_time_in_bed_minutes=duration_seconds // 60 if duration_seconds else None,
                sleep_efficiency_score=efficiency_score,
                sleep_deep_minutes=seconds_to_minutes(deep_s),
                sleep_light_minutes=seconds_to_minutes(light_s),
                sleep_rem_minutes=seconds_to_minutes(rem_s),
                sleep_awake_minutes=seconds_to_minutes(awake_s),
                sleep_stages=sleep_stages,
            )

            score: HealthScoreCreate | None = None
            if parsed.sleep_score is not None:
                raw_components: dict[str, float | int | None] = {
                    "sleep_time": parsed.group_duration_score,
                    "long_interruptions": parsed.long_interruption_duration,
                    "continuity": parsed.continuity,
                    "actual_sleep": parsed.group_solidity_score,
                    "rem_sleep": parsed.rem_sleep,
                    "deep_sleep": parsed.deep_sleep,
                }
                components: dict[str, ScoreComponent] = {
                    k: ScoreComponent(value=v) for k, v in raw_components.items() if v is not None
                }
                # The wake-up, with the offset Polar's timestamps carry
                end_offset = end_dt.utcoffset()
                score = HealthScoreCreate(
                    id=uuid4(),
                    user_id=user_id,
                    provider=ProviderName.POLAR,
                    category=HealthScoreCategory.SLEEP,
                    value=parsed.sleep_score,
                    recorded_at=end_dt,
                    zone_offset=offset_to_iso(int(end_offset.total_seconds())) if end_offset is not None else None,
                    components=components or None,
                    event_record_id=sleep_id,
                )

            hr_samples = (
                self._parse_sleep_hr_samples(parsed.heart_rate_samples, start_dt, user_id)
                if parsed.heart_rate_samples
                else []
            )
            hr_samples = [s.model_copy(update={"provider_device_id": parsed.device_id}) for s in hr_samples]
            results.append((record, detail, score, hr_samples))
        return results

    # -------------------------------------------------------------------------
    # Daily Activity - GET /v3/users/activities
    # -------------------------------------------------------------------------

    def get_daily_activity_statistics(
        self,
        db: DbSession,
        user_id: UUID,
        start_date: datetime,
        end_date: datetime,
    ) -> list[dict[str, Any]]:
        # Polar enforces a max 28-day window per request
        results: list[dict[str, Any]] = []
        chunk_start = start_date
        while chunk_start < end_date:
            chunk_end = min(chunk_start + timedelta(days=27), end_date)
            params = {
                "from": chunk_start.date().isoformat(),
                "to": chunk_end.date().isoformat(),
                "steps": "true",
                "activity_zones": "true",
                "inactivity_stamps": "false",
            }
            response = self._make_api_request(db, user_id, "/v3/users/activities", params=params)
            results.extend(response or [])
            chunk_start = chunk_end + timedelta(days=1)
        return results

    def normalize_daily_activity(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
        sleep_starts: dict[str, datetime] | None = None,
        utc_offsets: Mapping[date, int] | None = None,
    ) -> list[TimeSeriesSampleCreate]:  # ty:ignore[incompatible-method-override]
        """The day's totals, plus its intraday step samples where they can be placed in time.

        ``sleep_starts`` (night date -> sleep start with its offset), else ``utc_offsets``
        (local day -> minutes east of UTC), is what places the intraday samples; see
        ``_day_utc_offset``. A day neither places gets only its totals.
        """
        sleep_starts = sleep_starts or {}
        utc_offsets = utc_offsets or {}
        samples: list[TimeSeriesSampleCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, DailyActivityJSON, user_id, "daily_activity")) is None:
                continue
            if not parsed.start_time:
                continue
            # Local midnight read as UTC (upstream's stamp), made explicit: left naive, it sat
            # in one batch with the tz-aware intraday samples and the write failed comparing
            # them, losing the day's totals along with its samples.
            recorded_at = datetime.fromisoformat(parsed.start_time)
            if recorded_at.tzinfo is None:
                recorded_at = recorded_at.replace(tzinfo=timezone.utc)
            for attr, series_type in ACTIVITY_SERIES.items():
                value = getattr(parsed, attr)
                if value is None:
                    continue
                samples.append(
                    TimeSeriesSampleCreate(
                        route=SampleRoute.POLAR_DAILY_ACTIVITY,
                        id=uuid4(),
                        user_id=user_id,
                        provider=ProviderName.POLAR,
                        source=ProviderName.POLAR,
                        recorded_at=recorded_at,
                        value=Decimal(str(value)),
                        series_type=series_type,
                        is_daily_total=daily_total_flag(series_type, is_daily=True),
                        period=CalendarPeriod.of_date(recorded_at.date()),
                    )
                )
            samples.extend(self._build_step_samples(parsed, user_id, recorded_at, sleep_starts, utc_offsets))
        return samples

    def _build_step_samples(
        self,
        parsed: DailyActivityJSON,
        user_id: UUID,
        daily_total_at: datetime,
        sleep_starts: dict[str, datetime],
        utc_offsets: Mapping[date, int],
    ) -> list[TimeSeriesSampleCreate]:
        """The row's intraday step samples, placed at true UTC with the day's offset.

        Fork: Polar stamps these on a zoneless local clock ("2024-01-15T07:10"), and read
        as UTC every bout lands off by the wearer's offset - a 07:10 walk in Ohio in summer
        stored at 03:10. The daily-activity row carries no offset either, so the day is
        placed with ``_day_utc_offset``: that day's sleep record, else a nearby stored
        Polar record or the account timezone. A day none of these places gets no
        intraday samples (its totals are unaffected) rather than a guessed zone.

        The day's totals are stored at its local midnight read as UTC (``daily_total_at``,
        upstream's convention, kept so existing rows still match), and a sample on the
        same instant would overwrite one: the unique key has no is_daily_total. A sample
        that lands exactly on a UTC midnight - one bin a day at most, for a whole-hour
        offset - is therefore stamped one second later instead of being dropped.
        """
        steps = parsed.samples.steps if parsed.samples else None
        if not steps:
            return []
        day = daily_total_at.date()
        utc_offset = self._day_utc_offset(day, sleep_starts, utc_offsets)
        if utc_offset is None:
            logger.warning(
                "Polar intraday steps skipped: no UTC offset to place the day's clock times",
                provider="polar",
                user_id=str(user_id),
                date=day.isoformat(),
            )
            return []
        zone = timezone(utc_offset)
        zone_offset = offset_to_iso(int(utc_offset.total_seconds()))
        points: list[tuple[datetime, int]] = []
        for sample in steps.samples:
            try:
                points.append((datetime.fromisoformat(sample.timestamp), sample.steps))
            except ValueError:
                logger.warning(
                    "Skipping Polar step sample with an unreadable timestamp",
                    provider="polar",
                    user_id=str(user_id),
                )
        points.sort()
        counts = _expand_repeated_steps(points, timedelta(milliseconds=steps.interval_ms))
        if sum(counts.values()) > steps.total_steps:
            # A gap that is not a run of repeats, e.g. the device stopped; keep only what was sent.
            logger.warning(
                "Polar step samples exceed the day's total once expanded; storing them as sent",
                provider="polar",
                user_id=str(user_id),
            )
            counts = dict(points)
        return [
            TimeSeriesSampleCreate(
                route=SampleRoute.POLAR_DAILY_ACTIVITY,
                id=uuid4(),
                user_id=user_id,
                provider=ProviderName.POLAR,
                source=ProviderName.POLAR,
                recorded_at=_clear_of_daily_totals(local.replace(tzinfo=zone).astimezone(timezone.utc)),
                zone_offset=zone_offset,
                window_seconds=steps.interval_ms // 1000 or None,
                value=Decimal(count),
                series_type=SeriesType.steps,
                is_daily_total=daily_total_flag(SeriesType.steps, is_daily=False),
            )
            for local, count in sorted(counts.items())
        ]

    @staticmethod
    def _day_utc_offset(
        day: date, sleep_starts: dict[str, datetime], utc_offsets: Mapping[date, int]
    ) -> timedelta | None:
        """The UTC offset to place a local day's zoneless clock times on, or None.

        First the offset Polar stated on that day's sleep record: the night ending that
        morning, else the night starting that evening. A day the watch was not worn to bed
        has neither, and falls back to ``utc_offsets`` (minutes east of UTC, from
        ``_fallback_utc_offsets``) rather than losing the day's samples.
        """
        anchor = sleep_starts.get(day.isoformat()) or sleep_starts.get((day + timedelta(days=1)).isoformat())
        if anchor is not None and (offset := anchor.utcoffset()) is not None:
            return offset
        minutes = utc_offsets.get(day)
        return timedelta(minutes=minutes) if minutes is not None else None

    def _fallback_utc_offsets(self, db: DbSession, user_id: UUID, first: date, last: date) -> dict[date, int]:
        """Per local day, the offset v4 PPI is placed with: a stored Polar record near the day, else the account's.

        Best effort: a failure leaves the days to their sleep records alone.
        """
        try:
            return polar_v4_data.ppi_utc_offsets(db, user_id, first, last)
        except Exception as e:  # noqa: BLE001 - placement fallback only; the sync goes on
            logger.warning(
                "Polar fallback UTC offset lookup failed", provider="polar", user_id=str(user_id), error=str(e)
            )
            return {}

    # -------------------------------------------------------------------------
    # Continuous Heart Rate - GET /v3/users/continuous-heart-rate/{date}
    # -------------------------------------------------------------------------

    def get_continuous_hr_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        chunk_start = start_time
        while chunk_start < end_time:
            chunk_end = min(chunk_start + timedelta(days=27), end_time)
            params = {"from": chunk_start.date().isoformat(), "to": chunk_end.date().isoformat()}
            response = self._make_api_request(db, user_id, "/v3/users/continuous-heart-rate", params=params)
            results.extend((response or {}).get("heart_rates", []))
            chunk_start = chunk_end + timedelta(days=1)
        return results

    def normalize_continuous_hr(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
        sleep_starts: dict[str, datetime] | None = None,
        utc_offsets: Mapping[date, int] | None = None,
    ) -> list[TimeSeriesSampleCreate]:
        """Continuous heart rate, placed at true UTC with the day's offset.

        Fork: Polar stamps these on a zoneless local clock (``date`` plus "HH:MM:SS"), the
        same as the intraday steps. Read as UTC, every sample landed off by the wearer's
        offset - a run at 22:44 in Ohio in October stored at 18:44, and the samples stored
        at the run's real instant were the wearer asleep at 02:44. The day is placed the
        way _build_step_samples places it, with ``_day_utc_offset``. A day that cannot be
        placed is skipped and logged rather than stored at a guessed instant.
        """
        sleep_starts = sleep_starts or {}
        utc_offsets = utc_offsets or {}
        samples: list[TimeSeriesSampleCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, ContinuousHeartRateJSON, user_id, "continuous_hr")) is None:
                continue
            if not parsed.date or not parsed.heart_rate_samples:
                continue
            try:
                day = datetime.fromisoformat(parsed.date).date()
            except ValueError:
                continue
            utc_offset = self._day_utc_offset(day, sleep_starts, utc_offsets)
            if utc_offset is None:
                logger.warning(
                    "Polar continuous heart rate skipped: no UTC offset to place the day's clock times",
                    provider="polar",
                    user_id=str(user_id),
                    date=day.isoformat(),
                )
                continue
            zone = timezone(utc_offset)
            zone_offset = offset_to_iso(int(utc_offset.total_seconds()))
            samples_dict = {s.sample_time: s.heart_rate for s in parsed.heart_rate_samples if s.sample_time}
            samples.extend(
                TimeSeriesSampleCreate(
                    route=SampleRoute.POLAR_CONTINUOUS_HR,
                    id=uuid4(),
                    user_id=user_id,
                    provider=ProviderName.POLAR,
                    source=ProviderName.POLAR,
                    recorded_at=local.replace(tzinfo=zone).astimezone(timezone.utc),
                    zone_offset=zone_offset,
                    value=bpm,
                    series_type=SeriesType.heart_rate,
                )
                for local, bpm in self._hhmm_to_datetimes(samples_dict, datetime.combine(day, time()))
            )
        return samples

    # -------------------------------------------------------------------------
    # Cardio Load - GET /v3/users/cardio-load/{date}
    # -------------------------------------------------------------------------

    def get_cardio_load_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        chunk_start = start_time
        while chunk_start < end_time:
            chunk_end = min(chunk_start + timedelta(days=27), end_time)
            params = {"from": chunk_start.date().isoformat(), "to": chunk_end.date().isoformat()}
            response = self._make_api_request(db, user_id, "/v3/users/cardio-load/date", params=params)
            results.extend(response or [])
            chunk_start = chunk_end + timedelta(days=1)
        return results

    def normalize_cardio_load(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
    ) -> list[HealthScoreCreate]:
        scores: list[HealthScoreCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, CardioLoadJSON, user_id, "cardio_load")) is None:
                continue
            if parsed.cardio_load is None or not parsed.date:
                continue
            if parsed.cardio_load_status == "LOAD_STATUS_NOT_AVAILABLE":
                continue
            raw_components: dict[str, float | int | None] = {
                "strain": parsed.strain,
                "tolerance": parsed.tolerance,
                "cardio_load_ratio": parsed.cardio_load_ratio,
            }
            if parsed.cardio_load_level:
                lvl = parsed.cardio_load_level
                raw_components.update(
                    {
                        "level_very_low": lvl.very_low,
                        "level_low": lvl.low,
                        "level_medium": lvl.medium,
                        "level_high": lvl.high,
                        "level_very_high": lvl.very_high,
                    }
                )
            components = {k: ScoreComponent(value=v) for k, v in raw_components.items() if v is not None}
            scores.append(
                HealthScoreCreate(
                    id=uuid4(),
                    user_id=user_id,
                    provider=ProviderName.POLAR,
                    category=HealthScoreCategory.STRAIN,
                    value=parsed.cardio_load,
                    recorded_at=datetime.fromisoformat(parsed.date),
                    components=components or None,
                )
            )
        return scores

    # -------------------------------------------------------------------------
    # Nightly Recharge - GET /v3/users/nightly-recharge/{date}
    # -------------------------------------------------------------------------

    def get_nightly_recharge_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        response = self._make_api_request(db, user_id, "/v3/users/nightly-recharge")
        return (response or {}).get("recharges", [])

    NightlyRechargeNormalized = tuple[list[HealthScoreCreate], list[TimeSeriesSampleCreate]]

    def normalize_nightly_recharge(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
        sleep_starts: dict[str, datetime] | None = None,
    ) -> NightlyRechargeNormalized:
        """The night's score, its HRV and breathing averages as day values, and its breathing rate per window.

        HRV and breathing rate averages are Polar's four-hour figures from early sleep (upstream #1722, #2058).
        They are stored as the night's day values (``period`` = the night's date): what a day read returns
        for Polar, Polar's own nightly figure, not a sample at a time of day it does not describe.

        Breathing rate per window (``breathing_samples``, keyed "HH:MM" local clock time) is placed on the
        night with ``_recharge_times``, anchored on the night's sleep start and its offset - the same anchor
        normalize_nightly_recharge_hrv uses. A night with no sleep record to anchor on gets no windows (it
        still gets its score and day values): a bare date read as UTC midnight is up to a day off for anyone
        west of Greenwich and lands the windows outside the night they describe.

        Fork divergence: upstream also writes HRV windows here. The fork's only RMSSD window writer is
        normalize_nightly_recharge_hrv, so they are not written twice.

        sleep_starts maps the night's date to its sleep start, whose offset places Polar's local HH:MM keys.
        """
        sleep_starts = sleep_starts or {}
        scores: list[HealthScoreCreate] = []
        samples: list[TimeSeriesSampleCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, NightlyRechargeJSON, user_id, "nightly_recharge")) is None:
                continue
            if not parsed.date:
                continue
            # The score keys on the night's date: Polar sends a bare date, so it is read as
            # UTC midnight rather than left naive.
            recorded_at = datetime.fromisoformat(parsed.date).replace(tzinfo=timezone.utc)
            sleep_start = sleep_starts.get(parsed.date)
            utc_offset = sleep_start.utcoffset() if sleep_start is not None else None
            if parsed.breathing_samples and sleep_start is not None and utc_offset is not None:
                for window_start, value in self._recharge_times(parsed.breathing_samples, sleep_start):
                    if value is None or value <= 0:
                        continue
                    samples.append(
                        TimeSeriesSampleCreate(
                            route=SampleRoute.POLAR_NIGHTLY_RECHARGE,
                            id=uuid4(),
                            user_id=user_id,
                            provider=ProviderName.POLAR,
                            source=ProviderName.POLAR,
                            recorded_at=window_start,
                            zone_offset=offset_to_iso(int(utc_offset.total_seconds())),
                            value=Decimal(str(value)),
                            series_type=SeriesType.respiratory_rate,
                        )
                    )
            for value, series_type in (
                (parsed.heart_rate_variability_avg, SeriesType.heart_rate_variability_rmssd),
                (parsed.breathing_rate_avg, SeriesType.respiratory_rate),
            ):
                if value is not None:
                    samples.append(
                        TimeSeriesSampleCreate(
                            route=SampleRoute.POLAR_NIGHTLY_RECHARGE,
                            id=uuid4(),
                            user_id=user_id,
                            provider=ProviderName.POLAR,
                            source=ProviderName.POLAR,
                            recorded_at=recorded_at,
                            value=value,
                            series_type=series_type,
                            period=CalendarPeriod.of_date(recorded_at.date()),
                        )
                    )
            # Polar withholds the status until it has three nights to compare against.
            if parsed.nightly_recharge_status is None:
                continue
            components: dict[str, ScoreComponent] = {}
            for key, val in {
                "heart_rate_avg": parsed.heart_rate_avg,
                "beat_to_beat_avg": parsed.beat_to_beat_avg,
                "heart_rate_variability_avg": parsed.heart_rate_variability_avg,
                "breathing_rate_avg": parsed.breathing_rate_avg,
                "ans_charge": parsed.ans_charge,
            }.items():
                if val is not None:
                    components[key] = ScoreComponent(value=val)
            if parsed.ans_charge_status is not None:
                components["ans_charge_status"] = ScoreComponent(
                    value=parsed.ans_charge_status,
                    qualifier=ANS_CHARGE_STATUS_LABELS.get(parsed.ans_charge_status),
                )
            scores.append(
                HealthScoreCreate(
                    id=uuid4(),
                    user_id=user_id,
                    provider=ProviderName.POLAR,
                    category=HealthScoreCategory.RECOVERY,
                    value=parsed.nightly_recharge_status,
                    qualifier=NIGHTLY_RECHARGE_STATUS_LABELS.get(parsed.nightly_recharge_status),
                    recorded_at=recorded_at,
                    components=components or None,
                )
            )
        return scores, samples

    # Nightly Recharge states its HRV as 5-minute RMSSD windows (AccessLink v3
    # `hrv_samples`, keyed "HH:MM" local clock time, one value per 5 minutes).
    RECHARGE_HRV_INTERVAL_SECONDS = 300

    def normalize_nightly_recharge_hrv(
        self,
        raw_items: list[dict[str, Any]],
        sleep_starts: dict[str, datetime],
        user_id: UUID,
    ) -> list[TimeSeriesSampleCreate]:
        """Expand each night's `hrv_samples` into RMSSD samples at each window's start.

        The keys are a wall clock with no offset. The night's sleep record carries the
        offset (`sleep_start_time`), so each night is anchored on its own sleep start:
        a night with no sleep record to anchor on is skipped and logged, not placed on a
        guessed zone. A series placed an hour off still looks like a clean series and
        misaligns with every reference recording.
        """
        samples: list[TimeSeriesSampleCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, NightlyRechargeJSON, user_id, "nightly_recharge")) is None:
                continue
            if not parsed.hrv_samples or not parsed.date:
                continue
            sleep_start = sleep_starts.get(parsed.date)
            utc_offset = sleep_start.utcoffset() if sleep_start is not None else None
            if sleep_start is None or utc_offset is None:
                logger.warning(
                    "Polar Nightly Recharge HRV skipped: no sleep record to anchor its clock times",
                    provider="polar",
                    user_id=str(user_id),
                    date=parsed.date,
                )
                continue
            for recorded_at, value in self._recharge_times(parsed.hrv_samples, sleep_start):
                if value is None or value <= 0:
                    continue
                samples.append(
                    TimeSeriesSampleCreate(
                        route=SampleRoute.POLAR_NIGHTLY_RECHARGE,
                        id=uuid4(),
                        user_id=user_id,
                        provider=ProviderName.POLAR,
                        source=ProviderName.POLAR,
                        recorded_at=recorded_at,
                        zone_offset=offset_to_iso(int(utc_offset.total_seconds())),
                        value=Decimal(str(value)),
                        series_type=SeriesType.heart_rate_variability_rmssd,
                        provider_metadata={"interval_seconds": self.RECHARGE_HRV_INTERVAL_SECONDS},
                    )
                )
        return samples

    def _recharge_times(self, items: dict[str, Any], sleep_start: datetime) -> list[tuple[datetime, Any]]:
        """Place "HH:MM" keys on the night that starts at `sleep_start`.

        `_hhmm_to_datetimes` starts on the anchor's calendar date, which is a day off when the
        night crosses midnight between the sleep start and the first key: a night starting at
        23:10 whose first window is 00:05, or (upstream #2058) a sleep start at 00:00:59 whose
        first window is 23:59 the evening before. The first key is moved to the day nearest the
        sleep start, and the rest follow it.
        """
        entries = self._hhmm_to_datetimes(items, sleep_start)
        if not entries:
            return []
        shift = timedelta(days=round((sleep_start - entries[0][0]) / timedelta(days=1)))
        return [(at + shift, value) for at, value in entries]

    # -------------------------------------------------------------------------
    # SleepWise — Alertness: GET /v3/users/sleepwise/alertness
    # -------------------------------------------------------------------------

    def get_alertness_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        params = {
            "from": start_time.date().isoformat(),
            "to": end_time.date().isoformat(),
        }
        response = self._make_api_request(db, user_id, "/v3/users/sleepwise/alertness", params=params)
        return response or []

    def normalize_alertness(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
    ) -> list[HealthScoreCreate]:
        scores: list[HealthScoreCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, AlertnessJSON, user_id, "alertness")) is None:
                continue
            # Only score primary results — additional are supplementary assessments
            if parsed.grade is None or parsed.grade_type != GradeType.PRIMARY:
                continue
            if not parsed.period_start_time:
                continue
            components: dict[str, ScoreComponent] = {}
            if parsed.grade_validity_seconds is not None:
                components["grade_validity_seconds"] = ScoreComponent(value=parsed.grade_validity_seconds)
            if parsed.sleep_inertia is not None:
                components["sleep_inertia"] = ScoreComponent(
                    value=None,
                    qualifier=SLEEP_INERTIA_LABELS.get(parsed.sleep_inertia),
                )
            if parsed.sleep_type is not None:
                components["sleep_type"] = ScoreComponent(value=None, qualifier=parsed.sleep_type.value)
            scores.append(
                HealthScoreCreate(
                    id=uuid4(),
                    user_id=user_id,
                    provider=ProviderName.POLAR,
                    category=HealthScoreCategory.READINESS,
                    value=parsed.grade,
                    qualifier=GRADE_CLASSIFICATION_LABELS.get(parsed.grade_classification)
                    if parsed.grade_classification
                    else None,
                    recorded_at=datetime.fromisoformat(parsed.period_start_time),
                    components=components or None,
                )
            )
        return scores

    # -------------------------------------------------------------------------
    # SleepWise — Circadian Bedtime: GET /v3/users/sleepwise/circadian-bedtime
    # -------------------------------------------------------------------------

    def get_circadian_bedtime_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        params = {
            "from": start_time.date().isoformat(),
            "to": end_time.date().isoformat(),
        }
        response = self._make_api_request(db, user_id, "/v3/users/sleepwise/circadian-bedtime", params=params)
        return response or []

    def normalize_circadian_bedtime(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
    ) -> list[HealthScoreCreate]:
        scores: list[HealthScoreCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, CircadianBedtimeJSON, user_id, "circadian_bedtime")) is None:
                continue
            if parsed.quality is None or parsed.quality == CircadianBedtimeQuality.UNKNOWN:
                continue
            if not parsed.period_start_time:
                continue
            components: dict[str, ScoreComponent] = {}
            if parsed.sleep_gate_start_time and parsed.sleep_gate_end_time:
                components["sleep_gate_start"] = ScoreComponent(value=None, qualifier=parsed.sleep_gate_start_time)
                components["sleep_gate_end"] = ScoreComponent(value=None, qualifier=parsed.sleep_gate_end_time)
            if parsed.result_type is not None and parsed.result_type != CircadianBedtimeResultType.UNKNOWN:
                components["result_type"] = ScoreComponent(value=None, qualifier=parsed.result_type.value)
            scores.append(
                HealthScoreCreate(
                    id=uuid4(),
                    user_id=user_id,
                    provider=ProviderName.POLAR,
                    category=HealthScoreCategory.SLEEP,
                    value=CIRCADIAN_QUALITY_VALUES.get(parsed.quality),
                    qualifier=CIRCADIAN_QUALITY_LABELS.get(parsed.quality),
                    recorded_at=datetime.fromisoformat(parsed.period_start_time),
                    components=components or None,
                )
            )
        return scores

    # -------------------------------------------------------------------------
    # Elixir biosensing: GET /v3/users/biosensing/*
    # -------------------------------------------------------------------------

    def _get_biosensing(
        self,
        db: DbSession,
        user_id: UUID,
        endpoint: str,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        """Fetch a biosensing list endpoint; Polar enforces a max 28-day window per request."""
        # Polar takes dates, both ends inclusive, so the chunks advance by date: advancing by
        # datetime would skip the last day when the window ends earlier in the day than it starts.
        results: list[dict[str, Any]] = []
        chunk_start = start_time.date()
        last_day = end_time.date()
        while chunk_start <= last_day:
            chunk_end = min(chunk_start + timedelta(days=27), last_day)
            params = {"from": chunk_start.isoformat(), "to": chunk_end.isoformat()}
            results.extend(self._make_api_request(db, user_id, endpoint, params=params) or [])
            chunk_start = chunk_end + timedelta(days=1)
        return results

    # -------------------------------------------------------------------------
    # Elixir — Body Temperature: GET /v3/users/biosensing/bodytemperature
    # -------------------------------------------------------------------------

    def get_body_temperature_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        return self._get_biosensing(db, user_id, "/v3/users/biosensing/bodytemperature", start_time, end_time)

    def normalize_body_temperature(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
    ) -> list[TimeSeriesSampleCreate]:
        samples: list[TimeSeriesSampleCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, BodyTemperaturePeriodJSON, user_id, "body_temperature")) is None:
                continue
            if not parsed.samples or not parsed.start_time or not parsed.measurement_type:
                continue
            series_type = BODY_TEMP_SERIES_TYPE.get(parsed.measurement_type)
            if series_type is None:
                continue
            anchor = datetime.fromisoformat(parsed.start_time)
            samples.extend(
                TimeSeriesSampleCreate(
                    route=SampleRoute.POLAR_BODY_TEMPERATURE,
                    id=uuid4(),
                    user_id=user_id,
                    provider=ProviderName.POLAR,
                    source=ProviderName.POLAR,
                    recorded_at=anchor + timedelta(milliseconds=s.recording_time_delta_milliseconds or 0),
                    value=s.temperature_celsius,
                    series_type=series_type,
                    provider_metadata=self._device_metadata(parsed.source_device_id),
                )
                for s in parsed.samples
                if s.temperature_celsius is not None
            )
        return samples

    # -------------------------------------------------------------------------
    # Elixir — Sleep Skin Temperature: GET /v3/users/biosensing/skintemperature
    # -------------------------------------------------------------------------

    def get_sleep_skin_temperature_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        return self._get_biosensing(db, user_id, "/v3/users/biosensing/skintemperature", start_time, end_time)

    def normalize_sleep_skin_temperature(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
    ) -> list[TimeSeriesSampleCreate]:
        samples: list[TimeSeriesSampleCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, SkinTemperatureJSON, user_id, "sleep_skin_temperature")) is None:
                continue
            if not parsed.sleep_date:
                continue
            # A bare date, anchored to UTC midnight like the Nightly Recharge night.
            recorded_at = datetime.fromisoformat(parsed.sleep_date).replace(tzinfo=timezone.utc)
            if parsed.sleep_time_skin_temperature_celsius is not None:
                samples.append(
                    TimeSeriesSampleCreate(
                        route=SampleRoute.POLAR_SLEEP_SKIN_TEMPERATURE,
                        id=uuid4(),
                        user_id=user_id,
                        provider=ProviderName.POLAR,
                        source=ProviderName.POLAR,
                        recorded_at=recorded_at,
                        value=parsed.sleep_time_skin_temperature_celsius,
                        series_type=SeriesType.skin_temperature,
                        period=CalendarPeriod.of_date(recorded_at.date()),
                    )
                )
            if parsed.deviation_from_baseline_celsius is not None:
                samples.append(
                    TimeSeriesSampleCreate(
                        route=SampleRoute.POLAR_SLEEP_SKIN_TEMPERATURE,
                        id=uuid4(),
                        user_id=user_id,
                        provider=ProviderName.POLAR,
                        source=ProviderName.POLAR,
                        recorded_at=recorded_at,
                        value=parsed.deviation_from_baseline_celsius,
                        series_type=SeriesType.skin_temperature_deviation,
                        period=CalendarPeriod.of_date(recorded_at.date()),
                    )
                )
        return samples

    # -------------------------------------------------------------------------
    # Elixir — SpO2: GET /v3/users/biosensing/spo2
    # -------------------------------------------------------------------------

    def get_spo2_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        return self._get_biosensing(db, user_id, "/v3/users/biosensing/spo2", start_time, end_time)

    def normalize_spo2(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
    ) -> list[TimeSeriesSampleCreate]:
        samples: list[TimeSeriesSampleCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, Spo2TestResultJSON, user_id, "spo2")) is None:
                continue
            if parsed.test_status != Spo2TestStatus.PASSED or parsed.test_time is None:
                continue
            recorded_at = datetime.fromtimestamp(parsed.test_time, tz=timezone.utc)
            if parsed.blood_oxygen_percent is not None:
                samples.append(
                    TimeSeriesSampleCreate(
                        route=SampleRoute.POLAR_SPO2_TEST,
                        id=uuid4(),
                        user_id=user_id,
                        provider=ProviderName.POLAR,
                        source=ProviderName.POLAR,
                        recorded_at=recorded_at,
                        provider_metadata=self._device_metadata(parsed.source_device_id),
                        value=parsed.blood_oxygen_percent,
                        series_type=SeriesType.oxygen_saturation,
                    )
                )
            if parsed.heart_rate_variability_ms is not None:
                samples.append(
                    TimeSeriesSampleCreate(
                        route=SampleRoute.POLAR_SPO2_TEST,
                        id=uuid4(),
                        user_id=user_id,
                        provider=ProviderName.POLAR,
                        source=ProviderName.POLAR,
                        recorded_at=recorded_at,
                        provider_metadata=self._device_metadata(parsed.source_device_id),
                        value=parsed.heart_rate_variability_ms,
                        series_type=SeriesType.heart_rate_variability_rmssd,
                    )
                )
        return samples

    # -------------------------------------------------------------------------
    # Elixir — Wrist ECG: GET /v3/users/biosensing/ecg
    # -------------------------------------------------------------------------

    def get_wrist_ecg_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        return self._get_biosensing(db, user_id, "/v3/users/biosensing/ecg", start_time, end_time)

    def normalize_wrist_ecg(
        self,
        raw_items: list[dict[str, Any]],
        user_id: UUID,
    ) -> list[TimeSeriesSampleCreate]:
        samples: list[TimeSeriesSampleCreate] = []
        for raw in raw_items:
            if (parsed := self._parse(raw, EcgTestResultJSON, user_id, "wrist_ecg")) is None:
                continue
            if parsed.test_time is None:
                continue
            recorded_at = datetime.fromtimestamp(parsed.test_time, tz=timezone.utc)
            if parsed.heart_rate_variability_ms is not None:
                samples.append(
                    TimeSeriesSampleCreate(
                        route=SampleRoute.POLAR_WRIST_ECG,
                        id=uuid4(),
                        user_id=user_id,
                        provider=ProviderName.POLAR,
                        source=ProviderName.POLAR,
                        recorded_at=recorded_at,
                        provider_metadata=self._device_metadata(parsed.source_device_id),
                        value=parsed.heart_rate_variability_ms,
                        series_type=SeriesType.heart_rate_variability_rmssd,
                    )
                )
            if parsed.average_heart_rate_bpm is not None:
                samples.append(
                    TimeSeriesSampleCreate(
                        route=SampleRoute.POLAR_WRIST_ECG,
                        id=uuid4(),
                        user_id=user_id,
                        provider=ProviderName.POLAR,
                        source=ProviderName.POLAR,
                        recorded_at=recorded_at,
                        provider_metadata=self._device_metadata(parsed.source_device_id),
                        value=parsed.average_heart_rate_bpm,
                        series_type=SeriesType.heart_rate,
                    )
                )
        return samples

    # -------------------------------------------------------------------------
    # Physical info: GET /v3/users/physical-info
    # -------------------------------------------------------------------------

    def get_physical_info(self, db: DbSession, user_id: UUID) -> dict[str, Any] | None:
        """The user's current profile. The endpoint has no history and takes no date range."""
        response = self._make_api_request(db, user_id, "/v3/users/physical-info")
        return response if isinstance(response, dict) else None

    def normalize_physical_info(self, raw: dict[str, Any] | None, user_id: UUID) -> list[TimeSeriesSampleCreate]:
        """One sample per profile figure, stamped at the profile's last modification.

        ``modified`` dates the profile, not the field: a weight change re-stamps an unchanged
        threshold at the new time, so a row says "the setting as of then", never "set then".
        A profile with neither ``modified`` nor ``created`` gives nothing rather than a guessed
        time. A heart rate or VO2max of zero is no setting, so it is left out like a missing one.
        """
        if raw is None or (parsed := self._parse(raw, PhysicalInfoJSON, user_id, "physical_info")) is None:
            return []
        stamp = parsed.modified or parsed.created
        try:
            recorded_at = datetime.fromisoformat(stamp) if stamp else None
        except ValueError:
            recorded_at = None
        if recorded_at is None:
            logger.warning("Polar physical info has no usable timestamp, skipped", user_id=str(user_id))
            return []
        if recorded_at.tzinfo is None:
            recorded_at = recorded_at.replace(tzinfo=timezone.utc)
        samples: list[TimeSeriesSampleCreate] = []
        for field_name, series_type in PHYSICAL_INFO_SERIES.items():
            value = getattr(parsed, field_name)
            if not value or value <= 0:
                continue
            samples.append(
                TimeSeriesSampleCreate(
                    route=SampleRoute.POLAR_PHYSICAL_INFO,
                    id=uuid4(),
                    user_id=user_id,
                    provider=ProviderName.POLAR,
                    source=ProviderName.POLAR,
                    recorded_at=recorded_at,
                    value=value,
                    series_type=series_type,
                )
            )
        return samples

    # -------------------------------------------------------------------------
    # Persistence helpers
    # -------------------------------------------------------------------------

    def _save_timeseries(self, db: DbSession, samples: list[TimeSeriesSampleCreate]) -> WriteCounts:
        counts = WriteCounts(0, 0)
        if samples:
            counts = timeseries_service.bulk_create_samples(db, samples)
            self._record_source_devices(db, samples)
        return counts

    @staticmethod
    def _device_metadata(source_device_id: str | None) -> dict[str, str] | None:
        """The Elixir result's ``source_device_id``, kept on each sample it produced."""
        return {"source_device_id": source_device_id} if source_device_id else None

    def _record_source_devices(self, db: DbSession, samples: list[TimeSeriesSampleCreate]) -> None:
        """Date each Polar device an Elixir result names by the samples it produced.

        Body temperature, SpO2 and wrist ECG results carry ``source_device_id``, the same
        per-device uuid Polar stamps on a night's sleep. Those samples are not keyed by it
        (re-keying would split each series' history across two sources), so it was
        dropped; it is now on each sample and in the data source's dated device record.
        """
        stamped = [s for s in samples if s.provider_metadata and s.provider_metadata.get("source_device_id")]
        if not stamped:
            return
        try:
            data_source = timeseries_service.crud.create_data_source(db, stamped[0])
        except Exception:
            db.rollback()
            logger.exception("Polar device record skipped", provider="polar")
            return
        rows = [
            (
                data_source.id,
                blank_values()
                | {"source_name": "Polar", "device_local_identifier": str(s.provider_metadata["source_device_id"])},
                s.recorded_at,
                s.recorded_at,
            )
            for s in stamped
            if s.provider_metadata
        ]
        record_provider_observations(db, stamped[0].user_id, self.provider_name, rows)

    def _save_scores(self, db: DbSession, scores: list[HealthScoreCreate]) -> WriteCounts:
        if scores:
            return health_score_service.bulk_create(db, scores)
        return WriteCounts(0, 0)

    def fetch_and_save_from_webhook(
        self,
        db: DbSession,
        user_id: UUID,
        event_type: PolarWebhookEventType | str,
        path: str,
    ) -> dict[str, int]:
        """Fetch a single entity from the webhook URL path and save it. Used by webhook handler."""
        params = {"activity_zones": "true"} if event_type == PolarWebhookEventType.ACTIVITY_SUMMARY else None
        raw = self._make_api_request(db, user_id, path, params=params)
        if not raw:
            return {}

        match event_type:
            case PolarWebhookEventType.SLEEP:
                count = 0
                for record, detail, score, hr_samples in self.normalize_sleep([raw], user_id):
                    event_record_service.claim_sleep_stored_without_id(db, user_id, record)
                    stored = event_record_service.create_or_merge_sleep(
                        db, user_id, record, detail, settings.sleep_end_gap_minutes, merge_adjacent=False
                    )
                    count += 1
                    if score:
                        health_score_service.bulk_create(db, [score.model_copy(update={"event_record_id": stored.id})])
                    if hr_samples:
                        timeseries_service.bulk_create_samples(db, hr_samples)
                return {"sleep": count}

            case PolarWebhookEventType.ACTIVITY_SUMMARY:
                day = self._raw_day(raw.get("start_time"))
                return {
                    "daily_activity": self._save_timeseries(
                        db,
                        self.normalize_daily_activity(
                            [raw],
                            user_id,
                            self._activity_sleep_starts(db, user_id, raw),
                            self._fallback_utc_offsets(db, user_id, day, day) if day else None,
                        ),
                    )
                }

            case PolarWebhookEventType.CONTINUOUS_HEART_RATE:
                day = self._raw_day(raw.get("date"))
                return {
                    "continuous_hr": self._save_timeseries(
                        db,
                        self.normalize_continuous_hr(
                            [raw],
                            user_id,
                            self._day_sleep_starts(db, user_id, raw),
                            self._fallback_utc_offsets(db, user_id, day, day) if day else None,
                        ),
                    )
                }

            case PolarWebhookEventType.SLEEP_WISE_ALERTNESS:
                return {"alertness": self._save_scores(db, self.normalize_alertness([raw], user_id))}

            case PolarWebhookEventType.SLEEP_WISE_CIRCADIAN_BEDTIME:
                return {"circadian_bedtime": self._save_scores(db, self.normalize_circadian_bedtime([raw], user_id))}

            case PolarWebhookEventType.PHYSICAL_INFORMATION:
                return {"physical_info": self._save_timeseries(db, self.normalize_physical_info(raw, user_id))}

            case _:
                logger.warning(
                    "Targeted webhook fetch not implemented for event type",
                    provider="polar",
                    event_type=str(event_type),
                )
                return {}

    def _save_sleep(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
        raw_items: list[dict[str, Any]] | None = None,
    ) -> int:
        """Returns the number of sleep sessions saved (score and HR rows ride along)."""
        if raw_items is None:
            raw_items = self.get_sleep_data(db, user_id, start_time, end_time)
        normalized = self.normalize_sleep(raw_items, user_id)
        count = 0
        scores: list[HealthScoreCreate] = []
        hr_samples: list[TimeSeriesSampleCreate] = []

        for record, detail, score, hr in normalized:
            try:
                event_record_service.claim_sleep_stored_without_id(db, user_id, record)
                stored = event_record_service.create_or_merge_sleep(
                    db, user_id, record, detail, settings.sleep_end_gap_minutes, merge_adjacent=False
                )
                count += 1
                # A re-sync keeps the stored night, not the id normalize_sleep drew for it
                if score:
                    scores.append(score.model_copy(update={"event_record_id": stored.id}))
                hr_samples.extend(hr)
            except Exception as e:
                logger.error(
                    "Failed to save Polar sleep record",
                    exc_info=e,
                    provider="polar",
                    task="_save_sleep",
                    user_id=str(user_id),
                )

        self._save_scores(db, scores)
        self._save_timeseries(db, hr_samples)
        return count

    def _save_nightly_recharge(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
        sleep_items: Callable[[], list[dict[str, Any]]],
    ) -> int:
        """Save the night's score and samples, reporting the series writes.

        The sync report splits inserts from updates, which only the series write can tell it:
        health scores are inserted with on_conflict_do_nothing and report nothing back.
        The sleep records are read only when a night has samples to anchor.
        """
        raw_items = self.get_nightly_recharge_data(db, user_id, start_time, end_time)
        needs_anchor = any(item.get("hrv_samples") or item.get("breathing_samples") for item in raw_items)
        sleep_starts = self._sleep_starts(sleep_items(), user_id) if needs_anchor else {}
        scores, samples = self.normalize_nightly_recharge(raw_items, user_id, sleep_starts)
        self._save_scores(db, scores)
        samples.extend(self.normalize_nightly_recharge_hrv(raw_items, sleep_starts, user_id))
        return self._save_timeseries(db, samples)

    def _activity_sleep_starts(self, db: DbSession, user_id: UUID, raw: dict[str, Any]) -> dict[str, datetime]:
        """The sleep starts that can place one webhook-delivered activity day: that night and the next.

        Best effort. A failed fetch leaves the day's intraday steps unplaced (skipped), never
        its totals unsaved.
        """
        start = raw.get("start_time")
        if not isinstance(start, str):
            return {}
        try:
            day = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
            return self._sleep_starts(self.get_sleep_data(db, user_id, day, day + timedelta(days=1)), user_id)
        except Exception as e:  # noqa: BLE001 - placement is optional; the totals must still save
            logger.warning(
                "Polar sleep fetch for intraday step placement failed",
                provider="polar",
                user_id=str(user_id),
                error=str(e),
            )
            return {}

    def _day_sleep_starts(self, db: DbSession, user_id: UUID, raw: dict[str, Any]) -> dict[str, datetime]:
        """The sleep starts that can place one webhook-delivered continuous-HR day: that night and the next.

        Best effort, like _activity_sleep_starts. A failed fetch leaves the day unplaced
        (skipped and logged), never stored at a guessed instant.
        """
        day_str = raw.get("date")
        if not isinstance(day_str, str):
            return {}
        try:
            day = datetime.fromisoformat(day_str).replace(tzinfo=timezone.utc)
            return self._sleep_starts(self.get_sleep_data(db, user_id, day, day + timedelta(days=2)), user_id)
        except Exception as e:  # noqa: BLE001 - placement is best effort
            logger.warning(
                "Polar sleep fetch for continuous heart rate placement failed",
                provider="polar",
                user_id=str(user_id),
                error=str(e),
            )
            return {}

    @staticmethod
    def _raw_day(value: Any) -> date | None:
        """The local day of a webhook-fetched row's ``date``/``start_time``, if readable."""
        if not isinstance(value, str):
            return None
        try:
            return datetime.fromisoformat(value).date()
        except ValueError:
            return None

    def _sleep_starts(self, raw_sleeps: list[dict[str, Any]], user_id: UUID) -> dict[str, datetime]:
        """Night date -> the sleep record's own start, with the offset Polar stated for it."""
        starts: dict[str, datetime] = {}
        for raw in raw_sleeps:
            parsed = self._parse(raw, SleepJSON, user_id, "sleep")
            if parsed is None or not parsed.date or not parsed.sleep_start_time:
                continue
            try:
                starts[parsed.date] = datetime.fromisoformat(parsed.sleep_start_time)
            except ValueError:
                continue
        return starts

    # -------------------------------------------------------------------------
    # Load and save all — entry point for sync_vendor_data task
    # -------------------------------------------------------------------------

    def load_and_save_all(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime | str | None = None,
        end_time: datetime | str | None = None,
        is_first_sync: bool = False,
    ) -> Sync247Result:
        start_time, end_time = self.resolve_window(start_time, end_time)

        # Fetched once and shared: Nightly Recharge's HRV series is a zoneless wall clock
        # that only the same night's sleep record can place.
        sleep_raw: list[dict[str, Any]] | None = None

        def sleep_items() -> list[dict[str, Any]]:
            nonlocal sleep_raw
            if sleep_raw is None:
                sleep_raw = self.get_sleep_data(db, user_id, start_time, end_time)
            return sleep_raw

        # Where a day has no sleep record to place its continuous HR and intraday steps.
        offsets_raw: dict[date, int] | None = None

        def fallback_offsets() -> dict[date, int]:
            nonlocal offsets_raw
            if offsets_raw is None:
                offsets_raw = self._fallback_utc_offsets(db, user_id, start_time.date(), end_time.date())
            return offsets_raw

        tasks: dict[str, Callable[[], WriteCounts | int]] = {
            "sleep": lambda: self._save_sleep(db, user_id, start_time, end_time, sleep_items()),
            "daily_activity": lambda: self._save_timeseries(
                db,
                self.normalize_daily_activity(
                    self.get_daily_activity_statistics(db, user_id, start_time, end_time),
                    user_id,
                    self._sleep_starts(sleep_items(), user_id),
                    fallback_offsets(),
                ),
            ),
            "continuous_hr": lambda: self._save_timeseries(
                db,
                self.normalize_continuous_hr(
                    self.get_continuous_hr_data(db, user_id, start_time, end_time),
                    user_id,
                    self._sleep_starts(sleep_items(), user_id),
                    fallback_offsets(),
                ),
            ),
            "cardio_load": lambda: self._save_scores(
                db, self.normalize_cardio_load(self.get_cardio_load_data(db, user_id, start_time, end_time), user_id)
            ),
            "nightly_recharge": lambda: self._save_nightly_recharge(db, user_id, start_time, end_time, sleep_items),
            "alertness": lambda: self._save_scores(
                db, self.normalize_alertness(self.get_alertness_data(db, user_id, start_time, end_time), user_id)
            ),
            "circadian_bedtime": lambda: self._save_scores(
                db,
                self.normalize_circadian_bedtime(
                    self.get_circadian_bedtime_data(db, user_id, start_time, end_time), user_id
                ),
            ),
            "body_temperature": lambda: self._save_timeseries(
                db,
                self.normalize_body_temperature(
                    self.get_body_temperature_data(db, user_id, start_time, end_time), user_id
                ),
            ),
            "sleep_skin_temperature": lambda: self._save_timeseries(
                db,
                self.normalize_sleep_skin_temperature(
                    self.get_sleep_skin_temperature_data(db, user_id, start_time, end_time), user_id
                ),
            ),
            "spo2": lambda: self._save_timeseries(
                db, self.normalize_spo2(self.get_spo2_data(db, user_id, start_time, end_time), user_id)
            ),
            "wrist_ecg": lambda: self._save_timeseries(
                db, self.normalize_wrist_ecg(self.get_wrist_ecg_data(db, user_id, start_time, end_time), user_id)
            ),
            # The profile as it is now: one request, whatever the sync window.
            "physical_info": lambda: self._save_timeseries(
                db, self.normalize_physical_info(self.get_physical_info(db, user_id), user_id)
            ),
            # AccessLink v4, and a no-op for users who have not authorised it. A full day of
            # optical beats is tens of thousands of rows, so this is the heaviest task here
            # by a wide margin; it is stored as pulse_to_pulse_interval rather than
            # rr_interval so it can never be mistaken for the ECG criterion.
            "ppi": lambda: polar_v4_data.load_ppi_samples(db, user_id, start_time, end_time),
        }

        run = self.sync_run(db, user_id)
        for data_type, fn in tasks.items():
            with run.step(data_type, commit=True, capture=True) as step:
                step.record(fn())

        run.log_summary()
        return run.result

    # -------------------------------------------------------------------------
    # Not implemented — Polar recovery and activity samples map to other modules
    # -------------------------------------------------------------------------

    def get_recovery_data(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        return []

    def normalize_recovery(
        self,
        raw_recovery: dict[str, Any],
        user_id: UUID,
    ) -> dict[str, Any]:
        return {}

    def get_activity_samples(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime,
        end_time: datetime,
    ) -> list[dict[str, Any]]:
        return []

    def normalize_activity_samples(
        self,
        raw_samples: list[dict[str, Any]],
        user_id: UUID,
    ) -> dict[str, list[dict[str, Any]]]:
        return {}
