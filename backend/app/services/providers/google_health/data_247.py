"""Google Health API 24/7 handler.

Drives Google's fetch operations from one registry. Every metric is read at native
resolution by the operation ``google_use_reconcile`` picks — ``dataPoints:reconcile`` (one
merged, deduplicated stream across sources, matching the native health app) or ``dataPoints``
list (raw per-source points with device attribution). Windowed ``dataPoints:rollUp`` is
disabled (#1577) and the configured granularity no longer selects it; ``dataPoints:dailyRollUp``
still backs the derived daily metrics. Sleep, workouts and nutrition come from the sessions
endpoint and are handled separately.
"""

from collections.abc import Callable, Iterator
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from functools import partial
from typing import Any, NoReturn
from uuid import UUID, uuid4

from app.config import settings
from app.constants.google_health_endpoints import (
    DAILY_ROLLUP_ENDPOINT,
    LIST_ENDPOINT,
    PAIRED_DEVICES_ENDPOINT,
    RECONCILE_ENDPOINT,
    ROLLUP_ENDPOINT,
)
from app.database import DbSession
from app.repositories.data_point_series_repository import WriteCounts
from app.repositories.provider_settings_repository import ProviderSettingsRepository
from app.repositories.user_connection_repository import UserConnectionRepository
from app.schemas.enums import GRANULARITY_WINDOW_SECONDS, DataGranularity, DeviceType, SampleRoute, SeriesType
from app.schemas.enums.aggregation_method import daily_total_flag
from app.schemas.model_crud.activities import CalendarPeriod, TimeSeriesSampleCreate
from app.schemas.providers.google import (
    DailyRollupMetric,
    DailyRollupSpec,
    DataTypeMetric,
    DerivedDailyMetric,
    ListSpec,
    RollupSpec,
    TimeShape,
)
from app.services.devices.source_observations import record_provider_observations
from app.services.providers.api_client import make_authenticated_request
from app.services.providers.google_health.helpers import (
    GOOGLE_HEALTH_API_SOURCE,
    chunk_range,
    civil_interval,
    extract_form_factor,
    extract_source,
    next_page_token,
    observation_values,
    parse_date,
    parse_interval,
    parse_page,
    parse_rfc3339,
    physical_interval,
    read_level_sum,
    read_number,
    source_provenance,
    time_filter,
    zone_offset_from,
)
from app.services.providers.google_health.metrics import DAILY_ROLLUP_METRICS, DERIVED_DAILY_METRICS, METRICS
from app.services.providers.google_health.nutrition import GoogleHealthApiNutrition
from app.services.providers.google_health.sleep import GoogleHealthApiSleep
from app.services.providers.sync_247_result import Sync247Result, Sync247Run
from app.services.providers.templates.base_247_data import Base247DataTemplate
from app.services.providers.templates.base_oauth import BaseOAuthTemplate
from app.services.raw_payload_storage import store_raw_payload
from app.services.timeseries_service import timeseries_service
from app.utils.dates import window_seconds
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)

# Series that more than one Google data type feeds with a different estimate. A row of
# these records which data type wrote it, verbatim, under ``estimate_method``: Fitbit's
# running VO2max (run-vo2-max) and the generic vo2-max are different algorithms, and once
# both sit in vo2_max on one data source nothing else on the row tells them apart.
LABELLED_ESTIMATES: frozenset[SeriesType] = frozenset({SeriesType.vo2_max})


_PROVENANCE_KEYS = ("recording_method", "platform", "application", "manufacturer", "form_factor")


def _merged(*parts: dict[str, Any] | None) -> dict[str, Any] | None:
    merged: dict[str, Any] = {}
    for part in parts:
        if part:
            merged.update(part)
    return merged or None


def estimate_metadata(data_type: str, series_type: SeriesType) -> dict[str, Any] | None:
    """The ``provider_metadata`` naming the data type behind an estimate, or None."""
    return {"estimate_method": data_type} if series_type in LABELLED_ESTIMATES else None


class UnsupportedGranularityError(RuntimeError):
    """The configured granularity needs the windowed rollUp operation, which is disabled."""

    def __init__(self, granularity: DataGranularity):
        super().__init__(
            f"Google Health data_granularity '{granularity.value}' needs the windowed rollUp "
            "operation, which is disabled (#1577). Its data types were skipped; set the provider's "
            "granularity to 'raw' to resume them. Sleep and derived daily totals are unaffected."
        )


class GoogleHealth247Data(Base247DataTemplate):
    """Fetches Google 24/7 metrics (list/reconcile + dailyRollUp) and persists them as SeriesSample."""

    # rollUp enforces windowSize * pageSize <= the data type's max range; list default page.
    MAX_PAGE_SIZE = 10_000
    LIST_PAGE_SIZE = 1_000

    def __init__(self, oauth: BaseOAuthTemplate, connection_repo: UserConnectionRepository, api_base_url: str):
        super().__init__(provider_name="google_health", api_base_url=api_base_url, oauth=oauth)
        self.connection_repo = connection_repo
        self.settings_repo = ProviderSettingsRepository()
        self.sleep = GoogleHealthApiSleep(oauth, connection_repo, api_base_url)
        self.nutrition = GoogleHealthApiNutrition(oauth, connection_repo, api_base_url)

    # -- orchestration ---------------------------------------------------------

    def load_and_save_all(
        self,
        db: DbSession,
        user_id: UUID,
        start_time: datetime | str | None = None,
        end_time: datetime | str | None = None,
        is_first_sync: bool = False,
    ) -> Sync247Result:
        """Fetch + persist every registered metric; failures are isolated per metric."""
        start_time, end_time = self.resolve_window(start_time, end_time)
        granularity = (
            self.settings_repo.get_data_granularity(db, self.provider_name) or settings.default_data_granularity
        )
        run = self.sync_run(db, user_id)

        # These types can only be read at native resolution now, so an aggregating granularity
        # cannot be honoured — skip them rather than quietly storing raw rows against the
        # setting. The raise waits until the work that does not aggregate has had its turn.
        granularity_supported = granularity is DataGranularity.RAW

        if granularity_supported:
            for metric in METRICS:
                if metric.use_list(granularity):
                    build = partial(self._native_samples, db, user_id, metric, start_time, end_time)
                else:
                    build = partial(self._rollup_samples, db, user_id, metric, start_time, end_time, granularity)
                self._store_samples(run, metric.data_type, build)

        for derived in DERIVED_DAILY_METRICS:
            build = partial(self._derived_daily_samples, db, user_id, derived, start_time, end_time)
            self._store_samples(run, derived.name, build)

        for daily in DAILY_ROLLUP_METRICS:
            build = partial(self._daily_rollup_samples, db, user_id, daily, start_time, end_time)
            self._store_samples(run, daily.name, build)

        # No savepoint: create_or_merge_sleep commits per session, which a begin_nested() would not survive.
        with run.step("sleep", commit=True, capture=True) as step:
            step.record(self.sleep.load_and_save(db, user_id, start_time, end_time))

        with run.step("nutrition-log", savepoint=True, commit=True, rollback_on_error=True, capture=True) as step:
            step.record(self.nutrition.load_and_save(db, user_id, start_time, end_time))

        with run.step("paired-devices", savepoint=True, commit=True, rollback_on_error=True, capture=True) as step:
            step.record(self.save_paired_devices(db, user_id))

        # Every attempted data type failed (e.g. ACCOUNT_NOT_LINKED) — the caller marks
        # the sync FAILED off ``all_failed`` rather than treating it as an empty success.
        run.log_summary(granularity=granularity.value)
        if not granularity_supported:
            raise UnsupportedGranularityError(granularity)
        return run.result

    def save_paired_devices(self, db: DbSession, user_id: UUID) -> int:
        """Register each device the account has paired, by Google's own id for it.

        ``users/me/pairedDevices`` lists the account's hardware: ``name``
        (``users/{user}/pairedDevices/{id}``, stable per unit) and ``deviceVersion`` (the
        product name). It was never called, though its scope is requested. It says which
        units an account owns, not which one recorded a reading; that stays with each
        point's ``dataSource``. ``macAddress`` is personal data and is not stored.

        Read from the published spec; ``oauth_google_paired_devices`` logs what came back
        so the first live account confirms the shape.
        """
        from app.repositories.device_repository import DeviceRepository
        from app.schemas.enums.device_registry import DeviceIdentityKind, IdentityConfidence
        from app.services.devices.identity import IdentityClaim

        response = make_authenticated_request(
            db=db,
            user_id=user_id,
            connection_repo=self.connection_repo,
            oauth=self.oauth,
            api_base_url=self.api_base_url,
            provider_name=self.provider_name,
            endpoint=PAIRED_DEVICES_ENDPOINT,
            method="GET",
        )
        devices = response.get("pairedDevices") if isinstance(response, dict) else None
        logger.info(
            "Google Health paired devices",
            action="oauth_google_paired_devices",
            user_id=str(user_id),
            listed=len(devices) if isinstance(devices, list) else None,
            keys=sorted(response) if isinstance(response, dict) else type(response).__name__,
        )
        if not isinstance(devices, list):
            return 0
        repo = DeviceRepository()
        registered = 0
        for paired in devices:
            if not isinstance(paired, dict) or not isinstance(paired.get("name"), str):
                continue
            unit_id = paired["name"].rsplit("/", 1)[-1]
            model = paired.get("deviceVersion") if isinstance(paired.get("deviceVersion"), str) else None
            claim = IdentityClaim(
                route=self.provider_name,
                kind=DeviceIdentityKind.GOOGLE_PAIRED_DEVICE,
                value=unit_id,
                confidence=IdentityConfidence.STRONG,
            )
            device = repo.find_by_claim(db, user_id, claim)
            if device is not None:
                repo.touch_seen(db, device)
                continue
            created = repo.create(
                db,
                user_id=user_id,
                model_raw=model,
                actor="system:google_paired_devices",
                reason="Device listed by users/me/pairedDevices",
                detected=True,
            )
            repo.add_claim(db, created, claim, actor="system:google_paired_devices")
            if model:
                model_claim = IdentityClaim(
                    route=self.provider_name,
                    kind=DeviceIdentityKind.MODEL_STRING,
                    value=model,
                    confidence=IdentityConfidence.WEAK,
                )
                repo.add_claim(db, created, model_claim, actor="system:google_paired_devices")
            registered += 1
        db.commit()
        return registered

    def _store_samples(self, run: Sync247Run, name: str, build: Callable[[], list[TimeSeriesSampleCreate]]) -> None:
        """Fetch and write one data type in a savepoint, so a failure rolls back only that type."""
        with run.step(name, savepoint=True, commit=True, rollback_on_error=True, capture=True) as step:
            samples = build()
            if samples:
                step.record(timeseries_service.bulk_create_samples(run.db, samples))
                self._record_sources(run.db, samples)

    def sync_data_type(
        self,
        db: DbSession,
        user_id: UUID,
        data_type: str,
        start_time: datetime,
        end_time: datetime,
    ) -> WriteCounts | None:
        """Fetch + persist a single 24/7 metric over an explicit window (webhook-triggered).

        Returns None when ``data_type`` is not a registered metric. Sleep, exercise and
        nutrition-log are owned by their own handlers and are routed there by the webhook
        handler before ever reaching here, so an unrecognised type is a safe no-op. Raises
        UnsupportedGranularityError, which the webhook handler reports without a 5xx.
        """
        metric = next((m for m in METRICS if m.data_type == data_type), None)
        if metric is None:
            return None
        granularity = (
            self.settings_repo.get_data_granularity(db, self.provider_name) or settings.default_data_granularity
        )
        if granularity is not DataGranularity.RAW:
            raise UnsupportedGranularityError(granularity)
        if metric.use_list(granularity):
            samples = self._native_samples(db, user_id, metric, start_time, end_time)
        else:
            samples = self._rollup_samples(db, user_id, metric, start_time, end_time, granularity)
        if not samples:
            return None
        counts = timeseries_service.bulk_create_samples(db, samples)
        db.commit()
        self._record_sources(db, samples)
        return counts

    def _record_sources(self, db: DbSession, samples: list[TimeSeriesSampleCreate]) -> None:
        """Date what each sample's dataSource stated onto the data source it was written to."""
        by_source: dict[tuple[str | None, str | None], list[TimeSeriesSampleCreate]] = {}
        for sample in samples:
            if sample.provider_metadata and any(k in sample.provider_metadata for k in _PROVENANCE_KEYS):
                key = (sample.device_model, sample.device_type.value if sample.device_type else None)
                by_source.setdefault(key, []).append(sample)
        rows = []
        for group in by_source.values():
            try:
                data_source = timeseries_service.crud.create_data_source(db, group[0])
            except Exception:
                db.rollback()
                logger.exception("Google Health device record skipped", provider=self.provider_name)
                continue
            for sample in group:
                values = observation_values(sample.provider_metadata, sample.device_model)
                if values is not None:
                    rows.append((data_source.id, values, sample.recorded_at, sample.recorded_at))
        if rows:
            record_provider_observations(db, samples[0].user_id, self.provider_name, rows)

    def _log_metric_failure(self, data_type: str, user_id: UUID, error: Exception) -> None:
        logger.error(
            "Google 24/7 sync failed for data type",
            exc_info=error,
            user_id=str(user_id),
            provider=self.provider_name,
            data_type=data_type,
        )

    # -- rollUp operation ------------------------------------------------------

    def _rollup_samples(
        self,
        db: DbSession,
        user_id: UUID,
        metric: DataTypeMetric,
        start_time: datetime,
        end_time: datetime,
        granularity: DataGranularity,
    ) -> list[TimeSeriesSampleCreate]:
        """Roll up one metric at the granularity's window and map to samples.

        Unreachable while ``use_list`` is pinned to True; kept for when window starts are floored.
        """
        spec = metric.rollup_spec
        if spec is None:
            return []
        # RAW falls back to the finest aggregate (hourly) for rollUp-only data types.
        window_seconds = GRANULARITY_WINDOW_SECONDS.get(granularity, GRANULARITY_WINDOW_SECONDS[DataGranularity.HOURLY])
        windows_per_day = GRANULARITY_WINDOW_SECONDS[DataGranularity.DAILY] // window_seconds
        page_size = min(spec.max_range_days * windows_per_day, self.MAX_PAGE_SIZE)
        is_daily_total = granularity == DataGranularity.DAILY

        endpoint = ROLLUP_ENDPOINT.format(data_type=metric.data_type)
        samples: list[TimeSeriesSampleCreate] = []
        for chunk_start, chunk_end in chunk_range(start_time, end_time, spec.max_range_days):
            body = {
                "range": physical_interval(chunk_start, chunk_end),
                "windowSize": f"{window_seconds}s",
                "pageSize": page_size,
            }
            for point in self._fetch_rollup_pages(db, user_id, endpoint, body):
                value_obj = point.get(metric.value_key)
                recorded_at = parse_rfc3339(point.get("startTime"))
                if not isinstance(value_obj, dict) or recorded_at is None:
                    continue
                for series_type, field, subfield, scale in self._bindings(metric.series_type, spec):
                    value = read_number(value_obj, field, subfield, scale)
                    # Google sends 0 for a field the device does not measure (SDNN on Pixel Watch,
                    # #1586); for the counters a 0 adds nothing to a sum. Neither is worth a row.
                    if value is None or value == 0:
                        continue
                    samples.append(
                        self._sample(
                            user_id,
                            recorded_at,
                            value,
                            series_type,
                            is_daily_total,
                            window=None if is_daily_total else window_seconds,
                            provider_metadata=estimate_metadata(metric.data_type, series_type),
                        )
                    )
        return samples

    def _fetch_rollup_pages(
        self,
        db: DbSession,
        user_id: UUID,
        endpoint: str,
        body: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """POST one rollUp/dailyRollUp body, following pageToken to exhaustion.

        Only the windowed rollUp body sets ``pageSize``: its page must hold a whole range at the
        requested window (windowSize * pageSize <= max range). dailyRollUp's default page is
        1440 one-day windows, far beyond its 14/90-day range cap, so it never paginates in practice.
        """
        points: list[dict[str, Any]] = []
        page_token: str | None = None
        seen: set[str] = set()
        while True:
            response = make_authenticated_request(
                db=db,
                user_id=user_id,
                connection_repo=self.connection_repo,
                oauth=self.oauth,
                api_base_url=self.api_base_url,
                provider_name=self.provider_name,
                endpoint=endpoint,
                method="POST",
                json_data=body if page_token is None else {**body, "pageToken": page_token},
            )
            store_raw_payload(
                source="api_response",
                provider=self.provider_name,
                payload=response,
                user_id=str(user_id),
                trace_id=endpoint,
            )
            page = parse_page(response, endpoint)
            points.extend(page.rollup_data_points)
            page_token = next_page_token(page, seen, endpoint)
            if not page_token:
                break
        return points

    # -- dailyRollUp operation -------------------------------------------------

    def _derived_daily_samples(
        self,
        db: DbSession,
        user_id: UUID,
        metric: DerivedDailyMetric,
        start_time: datetime,
        end_time: datetime,
    ) -> list[TimeSeriesSampleCreate]:
        """Combine two civil-day totals into one daily-total series.

        Both operands are fetched here, so the metric never depends on another having run.
        A day missing from either side is skipped rather than treated as a zero operand, and
        so is a negative result — energy cannot go below zero, so it means the operands did
        not describe the same thing.
        """
        family = metric.data_source_family
        left = self._daily_totals(db, user_id, metric.left, start_time, end_time, family)
        right = self._daily_totals(db, user_id, metric.right, start_time, end_time, family)
        samples = []
        for day in sorted(left.keys() & right.keys()):
            value = metric.operation(left[day], right[day])
            if value >= 0:
                samples.append(self._sample(user_id, day, value, metric.series_type, True))
        return samples

    def _daily_rollup_samples(
        self,
        db: DbSession,
        user_id: UUID,
        metric: DailyRollupMetric,
        start_time: datetime,
        end_time: datetime,
    ) -> list[TimeSeriesSampleCreate]:
        """One daily-total sample per civil day the data type reports."""
        totals = self._daily_totals(db, user_id, metric.spec, start_time, end_time, metric.data_source_family)
        return [self._sample(user_id, day, value, metric.series_type, True) for day, value in sorted(totals.items())]

    def _daily_totals(
        self,
        db: DbSession,
        user_id: UUID,
        spec: DailyRollupSpec,
        start_time: datetime,
        end_time: datetime,
        data_source_family: str,
    ) -> dict[datetime, Decimal]:
        """Civil-day totals for one data type, keyed on the civil date at midnight UTC.

        The range is widened a day each way: the low end re-reads the previous civil day so
        the partial written before midnight is finalised on the next sync, and the high end
        covers the civil day the window ends in whatever the user's offset is.
        """
        endpoint = DAILY_ROLLUP_ENDPOINT.format(data_type=spec.data_type)
        start = datetime.combine(start_time.date() - timedelta(days=1), time.min, tzinfo=timezone.utc)
        end = datetime.combine(end_time.date() + timedelta(days=1), time.min, tzinfo=timezone.utc)

        totals: dict[datetime, Decimal] = {}
        for chunk_start, chunk_end in chunk_range(start, end, spec.max_range_days):
            body = {
                "range": civil_interval(chunk_start.date(), chunk_end.date()),
                "windowSizeDays": 1,
                "dataSourceFamily": data_source_family,
            }
            for point in self._fetch_rollup_pages(db, user_id, endpoint, body):
                day = parse_date((point.get("civilStartTime") or {}).get("date"))
                value_obj = point.get(spec.value_key)
                if day is None or not isinstance(value_obj, dict):
                    continue
                value = (
                    read_level_sum(value_obj, spec.field, spec.level_sum, spec.scale)
                    if spec.level_sum
                    else read_number(value_obj, spec.field, None, spec.scale)
                )
                if value is not None:
                    # Windows are disjoint civil days, so two points on one date are
                    # different sources of the same day, never duplicates — sum them.
                    totals[day] = totals.get(day, Decimal(0)) + value
        return totals

    # -- native-resolution operation (reconcile / list) ------------------------

    def _native_samples(
        self,
        db: DbSession,
        user_id: UUID,
        metric: DataTypeMetric,
        start_time: datetime,
        end_time: datetime,
    ) -> list[TimeSeriesSampleCreate]:
        """Fetch native-resolution points and map those within the sync window to samples.

        Picks the operation per ``google_use_reconcile``: reconcile returns one merged,
        deduplicated stream across all sources (no dataSource, so no device attribution);
        list returns raw per-source points that carry a dataSource we attribute a device from.
        Both share the union-key payload shape and timestamp shapes; the fetch is bounded to
        the window server-side via the AIP-160 filter, and the client-side check below is the
        precise gate.
        """
        spec = metric.list_spec
        if spec is None:
            return []
        reconcile = settings.google_use_reconcile
        template = RECONCILE_ENDPOINT if reconcile else LIST_ENDPOINT
        endpoint = template.format(data_type=metric.data_type)
        point_filter = time_filter(metric.data_type, spec.time, start_time, end_time, spec.session_interval)

        samples: list[TimeSeriesSampleCreate] = []
        for point in self._fetch_points(db, user_id, endpoint, point_filter):
            # Both operations nest the payload under the type's union key.
            value_obj = point.get(metric.value_key)
            if not isinstance(value_obj, dict):
                continue
            recorded_at, zone_offset = self._point_time(value_obj, spec.time)
            if recorded_at is None or not self._in_window(spec.time, recorded_at, start_time, end_time):
                continue
            width = window_seconds(*parse_interval(value_obj.get("interval")))
            # Only list points carry a dataSource; reconciled points are already merged.
            device_model = None if reconcile else extract_source(point.get("dataSource"))[1]
            device_type = None if reconcile else extract_form_factor(point.get("dataSource"))
            provenance = None if reconcile else source_provenance(point.get("dataSource"))
            for series_type, field, subfield, scale in self._bindings(metric.series_type, spec):
                value = read_number(value_obj, field, subfield, scale)
                if value is None or value == 0:
                    continue
                samples.append(
                    self._sample(
                        user_id,
                        recorded_at,
                        value,
                        series_type,
                        spec.is_daily_total,
                        zone_offset,
                        device_model,
                        device_type,
                        width,
                        _merged(estimate_metadata(metric.data_type, series_type), provenance),
                    )
                )
            # Unlike the readings above, a difference of zero is a measurement: the night sat on
            # the baseline.
            for derived in spec.derived or ():
                left = read_number(value_obj, derived.field, None, derived.scale)
                right = read_number(value_obj, derived.against, None, derived.scale)
                if left is None or right is None:
                    continue
                samples.append(
                    self._sample(
                        user_id,
                        recorded_at,
                        left - right,
                        derived.series_type,
                        spec.is_daily_total,
                        zone_offset,
                        device_model,
                        device_type,
                        width,
                        provenance,
                    )
                )
        return samples

    @staticmethod
    def _bindings(
        primary: SeriesType,
        spec: RollupSpec | ListSpec,
    ) -> Iterator[tuple[SeriesType, str, str | None, Decimal]]:
        """Yield (series, field, subfield, scale) for the spec's primary + extra series."""
        yield primary, spec.field, spec.subfield, spec.scale
        for sf in spec.extra or ():
            yield sf.series_type, sf.field, sf.subfield, sf.scale

    @staticmethod
    def _point_time(point: dict[str, Any], shape: TimeShape) -> tuple[datetime | None, str | None]:
        """Resolve a list data point's (timestamp, zone_offset) from its declared record shape."""
        match shape:
            case TimeShape.INTERVAL:
                interval = point.get("interval") or {}
                recorded_at = parse_rfc3339(interval.get("startTime") or interval.get("endTime"))
                return recorded_at, zone_offset_from(interval.get("startUtcOffset"))
            case TimeShape.SAMPLE:
                sample_time = point.get("sampleTime") or {}
                return parse_rfc3339(sample_time.get("physicalTime")), zone_offset_from(sample_time.get("utcOffset"))
            case TimeShape.DATE:
                return parse_date(point.get("date")), None

    @staticmethod
    def _in_window(shape: TimeShape, recorded_at: datetime, start_time: datetime, end_time: datetime) -> bool:
        """Whether a point belongs to this sync window, matching :func:`time_filter`.

        Daily points are stamped midnight, so an intraday window would never contain one;
        they are compared by date instead, reaching back a day for a total published late.
        """
        if shape is TimeShape.DATE:
            return (start_time.date() - timedelta(days=1)) <= recorded_at.date() <= end_time.date()
        return start_time <= recorded_at < end_time

    def _fetch_points(
        self, db: DbSession, user_id: UUID, endpoint: str, point_filter: str | None = None
    ) -> list[dict[str, Any]]:
        """GET a native-resolution endpoint (list or reconcile), following pageToken.

        Both return their points under ``dataPoints`` and paginate identically.
        """
        points: list[dict[str, Any]] = []
        page_token: str | None = None
        seen: set[str] = set()
        while True:
            params: dict[str, Any] = {"pageSize": self.LIST_PAGE_SIZE}
            if point_filter:
                params["filter"] = point_filter
            if page_token:
                params["pageToken"] = page_token
            response = make_authenticated_request(
                db=db,
                user_id=user_id,
                connection_repo=self.connection_repo,
                oauth=self.oauth,
                api_base_url=self.api_base_url,
                provider_name=self.provider_name,
                endpoint=endpoint,
                method="GET",
                params=params,
            )
            store_raw_payload(
                source="api_response",
                provider=self.provider_name,
                payload=response,
                user_id=str(user_id),
                trace_id=endpoint,
            )
            page = parse_page(response, endpoint)
            points.extend(page.data_points)
            page_token = next_page_token(page, seen, endpoint)
            if not page_token:
                break
        return points

    def _sample(
        self,
        user_id: UUID,
        recorded_at: datetime,
        value: Any,
        series_type: SeriesType,
        is_daily_total: bool,
        zone_offset: str | None = None,
        device_model: str | None = None,
        device_type: DeviceType | None = None,
        window: int | None = None,
        provider_metadata: dict[str, Any] | None = None,
    ) -> TimeSeriesSampleCreate:
        return TimeSeriesSampleCreate(
            route=(SampleRoute.GOOGLE_HEALTH_DAILY if is_daily_total else SampleRoute.GOOGLE_HEALTH_SAMPLES),
            id=uuid4(),
            user_id=user_id,
            source=GOOGLE_HEALTH_API_SOURCE,
            provider=self.provider_name,
            device_model=device_model,
            device_type=device_type,
            recorded_at=recorded_at,
            zone_offset=zone_offset,
            window_seconds=window,
            value=value,
            series_type=series_type,
            # Only SUM series carry the daily-vs-intraday distinction; for AVG/MAX it stays None,
            # or bucketed /timeseries reads would drop the daily rows as "totals" (see daily_total_flag).
            is_daily_total=daily_total_flag(series_type, is_daily_total),
            period=CalendarPeriod.of_date(recorded_at.date(), zone_offset) if is_daily_total else None,
            external_id=(
                f"{series_type.value}:{recorded_at.isoformat()}" if series_type is SeriesType.active_energy else None
            ),
            provider_metadata=provider_metadata,
        )

    # -- unused Base247DataTemplate hooks --------------------------------------
    # Google uses load_and_save_all(); the sleep/recovery/activity-sample split is unused.

    def _unsupported(self, feature: str) -> NoReturn:
        raise NotImplementedError(f"Google Health API 24/7 uses load_and_save_all(); {feature} is not used")

    def get_sleep_data(self, db: DbSession, user_id: UUID, start_time: datetime, end_time: datetime) -> list[dict]:
        self._unsupported("get_sleep_data")

    def normalize_sleep(self, raw_sleep: dict[str, Any], user_id: UUID) -> dict[str, Any]:
        self._unsupported("normalize_sleep")

    def get_recovery_data(self, db: DbSession, user_id: UUID, start_time: datetime, end_time: datetime) -> list[dict]:
        self._unsupported("get_recovery_data")

    def normalize_recovery(self, raw_recovery: dict[str, Any], user_id: UUID) -> dict[str, Any]:
        self._unsupported("normalize_recovery")

    def get_activity_samples(
        self, db: DbSession, user_id: UUID, start_time: datetime, end_time: datetime
    ) -> list[dict]:
        self._unsupported("get_activity_samples")

    def normalize_activity_samples(
        self, raw_samples: list[dict[str, Any]], user_id: UUID
    ) -> dict[str, list[dict[str, Any]]]:
        self._unsupported("normalize_activity_samples")

    def get_daily_activity_statistics(
        self, db: DbSession, user_id: UUID, start_date: datetime, end_date: datetime
    ) -> list[dict]:
        self._unsupported("get_daily_activity_statistics")

    def normalize_daily_activity(self, raw_stats: dict[str, Any], user_id: UUID) -> dict[str, Any]:
        self._unsupported("normalize_daily_activity")
