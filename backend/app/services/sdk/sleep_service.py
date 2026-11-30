import contextlib
import json
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID, uuid4

from celery import current_app as celery_app
from redis.exceptions import LockError

from app.config import settings
from app.constants.celery_tasks import CeleryTask
from app.constants.devices_map import is_apple_own_source
from app.constants.series_types.sdk import (
    SleepPhase,
    get_apple_sleep_phase,
)
from app.constants.sleep import SleepStageType
from app.database import DbSession
from app.integrations.redis_client import get_redis_client
from app.models import EventRecord
from app.schemas.enums import DeviceType, EventCategory, HealthScoreCategory, ProviderName
from app.schemas.model_crud.activities import (
    EventRecordCreate,
    EventRecordDetailCreate,
    HealthScoreCreate,
    SleepStage,
)
from app.schemas.providers.mobile_sdk import (
    SLEEP_START_STAGES,
    SLEEP_START_STATES,
    SleepState,
    SleepStateStage,
    SyncRequestData,
)
from app.schemas.providers.mobile_sdk import (
    SyncRequest as SDKSyncRequest,
)
from app.services.event_record_service import event_record_service
from app.services.health_score_service import health_score_service
from app.services.sdk.device_resolution import extract_device_ids, extract_device_info, extract_reported_device_type
from app.utils.connection_context import active_connection, get_active_connection_id
from app.utils.dates import as_utc
from app.utils.sleep_stages import measured_stages
from app.utils.structured_logging import get_logger

logger = get_logger(__name__)

# Seconds before a sleep the lock kept out is tried again, growing with each attempt.
SLEEP_RETRY_SECONDS = 30

# (provider_device_id, source_app_id, device_manufacturer) as extract_device_ids returns them
SourceIds = tuple[str | None, str | None, str | None]

_STAGE_TO_METRIC: dict[str, str] = {
    "awake": "awake_seconds",
    "sleeping": "sleeping_seconds",
    "light": "light_seconds",
    "deep": "deep_seconds",
    "rem": "rem_seconds",
}


# Separates the user from the session scope inside a Redis key and inside the
# active-session set.  A unit separator cannot occur in a HealthKit source name or
# a device model, so a scope can never be confused for part of a user id.
_SCOPE_SEP = "\x1f"


def session_scope(
    provider: str | None,
    source_app_id: str | None,
    source_name: str | None,
    device_model: str | None,
    user_connection_id: UUID | None,
) -> str:
    """Identify which stream of sleep a session belongs to: one writer app on one account.

    Apple Health relays every sleep-writing app on the phone through one upload, so a
    user can have Oura, a bed sensor, a strap and the watch all reporting the same night.
    Scoping the state by writer keeps those nights separate; without it whichever record
    arrives first claims the session and every other source's stages are absorbed into it.

    Apple's own sources share one session (upstream #1876): the iPhone's in-bed sample
    belongs to the Watch's night. Split by device model, as the fork once did, the iPhone
    stored an in-bed-only night that read as sleep, and the Watch's night lost its time
    in bed. A record that names no writer app (SDKs before appId) keeps the fork's split
    by source name and device model, the only thing that tells two such streams apart.
    The account is part of the scope (fork): two accounts' nights must never be one session.
    """
    if is_apple_own_source(source_app_id):
        writer = "apple"
    elif source_app_id:
        writer = source_app_id
    else:
        writer = f"name:{source_name or 'unknown'}{_SCOPE_SEP}{device_model or ''}"
    account = str(user_connection_id) if user_connection_id else ""
    return f"{provider or ''}:{writer}{_SCOPE_SEP}{account}"


def state_scope(state: SleepState) -> str:
    """The scope a live session belongs to, derived from the session itself."""
    return session_scope(
        state.provider, state.source_app_id, state.source_name, state.device_model, state.user_connection_id
    )


def is_ready_to_finish(state: SleepState, now: datetime) -> bool:
    """True after the end gap, or for a session with Apple Watch sleep once its writer's uploads go quiet."""
    if now - as_utc(state.end_time) >= timedelta(minutes=settings.sleep_end_gap_minutes):
        return True
    return (
        state.has_apple_watch_sleep
        and state.last_received_at is not None
        and now - as_utc(state.last_received_at) >= timedelta(minutes=settings.sleep_upload_quiet_minutes)
    )


def key(user_id: str, scope: str = "") -> str:
    """Generate a key for the sleep state.

    An empty scope reproduces the pre-scoping key so sessions written by an older
    release are still found and finalised rather than stranded until their TTL.
    """
    if not scope:
        return f"sleep:active:{user_id}"
    return f"sleep:active:{user_id}{_SCOPE_SEP}{scope}"


SLEEP_SCORE_VALUE_TYPE = "sleepScore"


def _drop_leading_awake(
    stages: list[SleepStateStage],
    protect_from: datetime | None = None,
) -> list[SleepStateStage]:
    """Drop `awake` stages recorded before the night's first sleep stage.

    Awake only counts once sleep has begun, so this runs on the merged night, not on each
    upload: an upload that starts mid-night keeps its awakening. ``protect_from`` keeps
    stages at or after that moment, so awake a stored record already counted stays.
    """
    ordered = sorted(stages, key=lambda stage: stage.start_time)
    for index, stage in enumerate(ordered):
        if stage.stage in SLEEP_START_STAGES:
            # Cut by time, so awake that starts with the first sleep stage is kept in either order
            return [kept for kept in ordered if kept.start_time >= stage.start_time]
        if protect_from is not None and stage.start_time >= protect_from:
            return ordered[index:]
    return []


def _extract_sleep_score(values: list[dict[str, Any]] | None) -> float | None:
    """Return the provider sleep score carried in an SDK sleep entry's `values`, if any."""
    for value in values or []:
        if value.get("type") == SLEEP_SCORE_VALUE_TYPE and value.get("value") is not None:
            with contextlib.suppress(TypeError, ValueError):
                return float(value["value"])
    return None


def active_users_key() -> str:
    """Generate a key for the active users."""
    return "sleep:active_users"


def active_member(user_id: str, scope: str = "") -> str:
    """The member recorded in the active-session set for a (user, scope) pair.

    Legacy members are the bare user id, which parses back to an empty scope.
    """
    if not scope:
        return user_id
    return f"{user_id}{_SCOPE_SEP}{scope}"


def parse_active_member(member: str) -> tuple[str, str]:
    """Split an active-session member back into ``(user_id, scope)``."""
    user_id, _, scope = member.partition(_SCOPE_SEP)
    return user_id, scope


def load_sleep_state(user_id: str, scope: str = "") -> SleepState | None:
    """Load the sleep state from Redis."""
    sleep_state_key = key(user_id, scope)
    state = get_redis_client().get(sleep_state_key)
    if not state:
        return None
    try:
        if isinstance(state, bytes):
            state = state.decode("utf-8")
        return SleepState.model_validate_json(state)
    except Exception as e:
        logger.error("Failed to parse sleep state", exc_info=e, user_id=user_id)
        try:
            raw = json.loads(state)
            return SleepState.model_validate(raw)
        except Exception as fallback_e:
            logger.error("Legacy state migration failed; session will be dropped", exc_info=fallback_e, user_id=user_id)
            return None


def save_sleep_state(user_id: str, state: SleepState, scope: str | None = None) -> None:
    scope = state_scope(state) if scope is None else scope
    state_key = key(user_id, scope)
    get_redis_client().set(state_key, state.model_dump_json())
    get_redis_client().expire(state_key, settings.redis_sleep_ttl_seconds)
    get_redis_client().sadd(active_users_key(), active_member(user_id, scope))


def delete_sleep_state(user_id: str, state: SleepState | None = None, scope: str | None = None) -> None:
    if scope is None:
        scope = state_scope(state) if state is not None else ""
    get_redis_client().delete(key(user_id, scope))
    get_redis_client().srem(active_users_key(), active_member(user_id, scope))


def _writer_quiet(state: SleepState) -> bool:
    """True when the session's writer has sent nothing for the end gap."""
    if state.last_received_at is None:
        return True
    quiet_for = datetime.now(timezone.utc) - as_utc(state.last_received_at)
    return quiet_for >= timedelta(minutes=settings.sleep_end_gap_minutes)


def _create_new_sleep_state(
    start_time: datetime,
    end_time: datetime,
    id: str | None = None,
    provider: str | None = None,
    source_name: str | None = None,
    device_model: str | None = None,
    zone_offset: str | None = None,
    device_type: DeviceType | None = None,
    provider_device_id: str | None = None,
    source_app_id: str | None = None,
    device_manufacturer: str | None = None,
) -> SleepState:
    return SleepState(
        uuid=id or str(uuid4()),
        source_name=source_name or "unknown",
        device_model=device_model,
        device_type=device_type,
        provider_device_id=provider_device_id,
        source_app_id=source_app_id,
        device_manufacturer=device_manufacturer,
        provider=provider,
        user_connection_id=get_active_connection_id(),
        zone_offset=zone_offset,
        start_time=start_time,
        end_time=end_time,
        last_start_timestamp=start_time,
        last_end_timestamp=end_time,
        in_bed_seconds=0,
        awake_seconds=0,
        sleeping_seconds=0,
        light_seconds=0,
        deep_seconds=0,
        rem_seconds=0,
        stages=[],
    )


def _apply_transition(
    db_session: DbSession,
    user_id: str,
    state: SleepState,
    sleep_phase: SleepPhase,
    start_time: datetime,
    end_time: datetime,
    provider: str,
    uuid: str | None = None,
    source_name: str | None = None,
    device_model: str | None = None,
    zone_offset: str | None = None,
    device_type: DeviceType | None = None,
    provider_device_id: str | None = None,
    source_app_id: str | None = None,
    device_manufacturer: str | None = None,
) -> SleepState:
    """Apply a transition to the sleep state."""

    # Compute the gap using session boundaries (start_time / end_time) rather than
    # the timestamps of the last-processed sample.  This correctly handles payloads
    # that arrive out of chronological order: a sample that chains directly onto an
    # earlier part of the night will have a near-zero distance to the session window
    # even if it was enqueued after a later-night payload was already processed.
    if start_time <= state.end_time and end_time >= state.start_time:
        # New sample overlaps with the current session window → same session.
        delta_seconds = 0.0
    elif end_time <= state.start_time:
        # New sample is entirely before the session start.
        delta_seconds = (state.start_time - end_time).total_seconds()
    else:
        # New sample is entirely after the session end.
        delta_seconds = (start_time - state.end_time).total_seconds()

    if delta_seconds > settings.sleep_end_gap_minutes * 60:
        finish_sleep(db_session, user_id, state)
        state = _create_new_sleep_state(
            start_time,
            end_time,
            uuid,
            provider,
            source_name,
            device_model,
            zone_offset,
            device_type,
            provider_device_id,
            source_app_id,
            device_manufacturer,
        )

    if zone_offset and not state.zone_offset:
        state.zone_offset = zone_offset
    if device_type and not state.device_type and (source_name or "unknown") == state.source_name:
        state.device_type = device_type

    duration_seconds = (end_time - start_time).total_seconds()

    stage_label: SleepStageType

    match sleep_phase:
        case SleepPhase.IN_BED:
            state.in_bed_seconds += duration_seconds
            stage_label = SleepStageType.IN_BED
        case SleepPhase.AWAKE:
            state.awake_seconds += duration_seconds
            stage_label = SleepStageType.AWAKE
        case SleepPhase.ASLEEP_LIGHT:
            state.light_seconds += duration_seconds
            stage_label = SleepStageType.LIGHT
        case SleepPhase.ASLEEP_DEEP:
            state.deep_seconds += duration_seconds
            stage_label = SleepStageType.DEEP
        case SleepPhase.SLEEPING:
            state.sleeping_seconds += duration_seconds
            stage_label = SleepStageType.SLEEPING
        case SleepPhase.ASLEEP_REM:
            state.rem_seconds += duration_seconds
            stage_label = SleepStageType.REM
        case _:
            stage_label = SleepStageType.UNKNOWN

    if stage_label in SLEEP_START_STAGES:
        state.has_sleep_stage = True

    if end_time > state.end_time:
        state.end_time = end_time
    elif start_time < state.start_time:
        state.start_time = start_time

    state.last_start_timestamp = start_time
    state.last_end_timestamp = end_time

    state.stages.append(
        SleepStateStage(
            stage=stage_label,
            start_time=start_time,
            end_time=end_time,
        )
    )

    return state


class SleepIngestResult(TypedDict):
    """What a sleep batch actually did, as opposed to what it was handed."""

    applied: int  # records whose stage resolved and reached the state machine
    unmapped_stages: dict[str, int]  # stage label -> count, for stages we could not read
    incoming_by_source: dict[str, int]  # source label -> records offered, before any mapping
    applied_by_source: dict[str, int]  # source label -> records that reached the state machine


def handle_sleep_data(
    db_session: DbSession,
    request: SDKSyncRequest,
    user_id: str,
) -> SleepIngestResult:
    """
    Process SDK sleep data and track sleep sessions using Redis state.

    Sleep sessions are tracked in Redis and automatically finalized to the database when
    a gap of more than 2 hours (configurable) is detected between consecutive sleep records.

    A per-user Redis lock serializes concurrent calls so that parallel Celery tasks
    (e.g. from a bulk historical upload) accumulate stages into the same session instead
    of overwriting each other's state.

    Stale detection uses ``end_time`` (the last sleep-sample timestamp).  When a bulk
    historical upload finalizes a session whose ``end_time`` is in the past, the new
    session is merged with any adjacent record already in the database, so consecutive
    payloads within the same night are combined into a single session rather than being
    stored as separate fragments.

    Args:
        db_session: Database session for persisting finalized sleep records
        request: Parsed SDKSyncRequest containing sleep records
        user_id: User identifier for associating sleep data

    Flow:
        - Acquire a per-user Redis lock to prevent concurrent state corruption
        - Deduplicate incoming data based on start/end/stage/source
        - If no active session exists: Create new session in Redis (valid start states or `awake`)
        - If active session exists: Check gap between new sample and the session window
          * Gap > 2 hours: Finalize existing session, start new one
          * Otherwise: Accumulate sleep stage durations in existing session
        - Persist state once after the whole batch; dispatch the stale-sleep task
    """
    redis_client = get_redis_client()
    lock = redis_client.lock(f"sleep:lock:{user_id}", timeout=30, blocking_timeout=15)

    applied = 0
    unmapped_stages: Counter[str] = Counter()
    incoming_by_source: Counter[str] = Counter()
    applied_by_source: Counter[str] = Counter()

    try:
        acquired = lock.acquire()
        if not acquired:
            raise LockError(f"Could not acquire sleep processing lock for user {user_id}")

        provider = request.provider

        # Deduplicate, then split by reporting stream. Sorting before the split keeps
        # each stream chronological, which the gap logic in _apply_transition needs.
        seen = set()
        by_scope: dict[str, list[tuple[Any, str | None, str | None, DeviceType | None, SourceIds]]] = defaultdict(list)

        for item in sorted(request.data.sleep, key=lambda x: x.startDate):
            # Create a unique key for deduplication
            # SourceInfo is not hashable, use JSON dump
            source_key = item.source.model_dump_json() if item.source else None
            key_tuple = (item.startDate, item.endDate, item.stage, source_key)

            if key_tuple in seen:
                continue
            seen.add(key_tuple)

            device_model, _software_version, original_source_name = extract_device_info(item.source, provider)
            # Only routes whose deviceType is the platform's own classification report
            # one; on the Apple route it is the SDK's guess and comes back None.
            device_type = extract_reported_device_type(provider, item.source)
            source_ids = extract_device_ids(item.source)
            incoming_by_source[original_source_name or "unknown"] += 1
            by_scope[
                session_scope(provider, source_ids[1], original_source_name, device_model, get_active_connection_id())
            ].append((item, device_model, original_source_name, device_type, source_ids))

        # One session per reporting stream. A shared session would let whichever
        # source sorted first claim the night and swallow every other source's
        # stages, which is how a watch that records sleep every night can end up
        # owning no sessions at all.
        for scope, scoped_records in by_scope.items():
            current_state = load_sleep_state(user_id, scope)
            if current_state and current_state.user_connection_id is None:
                # A session saved before states carried their account.
                current_state.user_connection_id = get_active_connection_id()

            for sjson, device_model, original_source_name, device_type, source_ids in scoped_records:
                provider_device_id, source_app_id, device_manufacturer = source_ids
                sleep_phase = get_apple_sleep_phase(sjson.stage)

                if sleep_phase is None:
                    # A stage we cannot read is a discarded night, not a no-op. Count it
                    # so the caller can report it — silence here is what let an Apple
                    # Watch's staged sleep vanish while every other source kept working.
                    unmapped_stages[str(sjson.stage)] += 1
                    continue

                if not current_state:
                    # Awake may open a session (upstream #1904): a split upload can start with the
                    # awake before sleep. It is kept only once a sleep stage follows.
                    if sleep_phase not in SLEEP_START_STATES and sleep_phase is not SleepPhase.AWAKE:
                        continue

                    current_state = _create_new_sleep_state(
                        sjson.startDate,
                        sjson.endDate,
                        sjson.id,
                        provider,
                        original_source_name,
                        device_model,
                        sjson.zoneOffset,
                        device_type,
                        provider_device_id,
                        source_app_id,
                        device_manufacturer,
                    )

                elif sleep_phase in SLEEP_START_STATES and not current_state.has_sleep_stage and sjson.zoneOffset:
                    # The first sleep sample sets the night's offset, not the awake that opened it.
                    # The scope already fixes the source and device (fork: one session per stream).
                    current_state.zone_offset = sjson.zoneOffset

                current_state = _apply_transition(
                    db_session,
                    user_id,
                    current_state,
                    sleep_phase,
                    sjson.startDate,
                    sjson.endDate,
                    provider,
                    sjson.id,
                    original_source_name,
                    device_model,
                    sjson.zoneOffset,
                    device_type,
                    provider_device_id,
                    source_app_id,
                    device_manufacturer,
                )
                applied += 1
                applied_by_source[original_source_name or "unknown"] += 1
                # Upstream #1876's quiet-upload rule is for Apple Watch sleep. Read from the
                # Apple-own writer and its hardware model, not the SDK's deviceType, which on
                # the Apple route names the handset (see extract_reported_device_type).
                if is_apple_own_source(source_app_id) and (device_model or "").startswith("Watch"):
                    current_state.has_apple_watch_sleep = True

                # Samsung's SDK sends its own sleep score on the entry (upstream #1751).
                # A state here is already one device's stream, but a resumed state may
                # predate a provider switch, so it is still checked.
                sleep_score = _extract_sleep_score(sjson.values)
                if sleep_score is not None and current_state.provider == provider:
                    current_state.sleep_score = sleep_score

            if not current_state:
                continue

            # The writer uploaded just now: a session with Apple Watch sleep is finished once
            # these go quiet (is_ready_to_finish), not only after the end gap.
            now = datetime.now(timezone.utc)
            current_state.last_received_at = now

            # Persist the accumulated state once per stream, after its whole batch.
            save_sleep_state(user_id, current_state, scope)

            # Finalise synchronously if the session is already stale.  Historical
            # uploads have end_time far in the past so this fires immediately, but
            # finish_sleep now merges the result with any adjacent record already in
            # the DB — so each payload extends the growing record rather than
            # creating a separate session.
            if is_ready_to_finish(current_state, now):
                finish_sleep(db_session, user_id, current_state)

    finally:
        with contextlib.suppress(Exception):
            lock.release()

    # Dispatch the stale-sleep task so sessions that have gone quiet (including
    # other users' sessions) are finalised promptly without waiting for the next beat.
    celery_app.send_task(CeleryTask.FINALIZE_STALE_SLEEPS)

    return {
        "applied": applied,
        "unmapped_stages": dict(unmapped_stages),
        "incoming_by_source": dict(incoming_by_source),
        "applied_by_source": dict(applied_by_source),
    }


def save_sleep(db_session: DbSession, request: SDKSyncRequest, user_id: str) -> SleepIngestResult | None:
    """Save the request's sleep now, or, while another batch of the user holds the sleep lock, in a task that
    retries it; the ingest result when saved now, None when deferred. The lock is per user, so waiting for it is
    what a busy export needs.

    Fork: the task carries the account the upload arrived through. A session's scope and its data source
    come from the active connection, so a retry run outside that account would file the night elsewhere.
    """
    try:
        return handle_sleep_data(db_session, request, user_id)
    except LockError:
        sleep_only = request.model_copy(update={"data": SyncRequestData(sleep=request.data.sleep)})
        connection_id = get_active_connection_id()
        celery_app.send_task(
            CeleryTask.SAVE_SDK_SLEEP,
            args=[sleep_only.model_dump_json(), user_id],
            kwargs={"connection_id": str(connection_id) if connection_id else None},
            countdown=SLEEP_RETRY_SECONDS,
        )
        logger.warning(
            "Sleep lock busy; sleep saved by a retrying task",
            provider=request.provider,
            user_id=user_id,
            sleep_count=len(request.data.sleep),
        )
        return None


def _calculate_final_metrics(stages: list[SleepStateStage]) -> tuple[dict, list[SleepStage]]:
    """
    Recalculate metrics from stages, handling overlaps by prioritizing earlier segments.
    Returns (metrics_dict, cleaned_stages_list).

    Input stages are now list[SleepStateStage] Pydantic models with normalized stage values.
    """
    metrics = {
        "in_bed_seconds": 0,
        "awake_seconds": 0,
        "sleeping_seconds": 0,
        "light_seconds": 0,
        "deep_seconds": 0,
        "rem_seconds": 0,
    }

    # Determine processing strategy based on what stage types are present:
    # - Only in_bed (no sleeping/light/deep/rem): treat in_bed as sleeping (legacy devices)
    # - Detailed phases present (light/deep/rem): use only detailed + awake, drop sleeping wrapper
    # - Only sleeping (no detailed): use sleeping + awake as-is
    has_detailed = any(s.stage in ("light", "deep", "rem") for s in stages)
    has_sleep_data = any(s.stage in ("sleeping", "light", "deep", "rem") for s in stages)

    if not has_sleep_data:
        processable = [
            SleepStateStage(stage=SleepStageType.SLEEPING, start_time=s.start_time, end_time=s.end_time)
            if s.stage == "in_bed"
            else s
            for s in stages
            if s.stage != "unknown"
        ]
    elif has_detailed:
        processable = [s for s in stages if s.stage not in ("in_bed", "sleeping", "unknown")]
    else:
        processable = [s for s in stages if s.stage not in ("in_bed", "unknown")]

    sorted_processable = sorted(processable, key=lambda x: x.start_time)

    cleaned_stages: list[SleepStage] = []
    last_end = None

    for stage in sorted_processable:
        start = stage.start_time
        end = stage.end_time

        if last_end and start < last_end:
            start = last_end

        if start >= end:
            continue

        duration = (end - start).total_seconds()

        # Safe to access .stage (Pydantic model)
        phase_str = str(stage.stage)

        metric_key = _STAGE_TO_METRIC.get(phase_str)
        if metric_key:
            metrics[metric_key] += duration

        cleaned_stages.append(SleepStage(stage=SleepStageType(phase_str), start_time=start, end_time=end))
        last_end = end

    # 2. Process IN_BED duration separately (union of intervals)
    in_bed_raw = [s for s in stages if s.stage == "in_bed"]
    if in_bed_raw:
        sorted_in_bed = sorted(in_bed_raw, key=lambda x: x.start_time)
        current_start = None
        current_end = None

        for stage in sorted_in_bed:
            start = stage.start_time
            end = stage.end_time

            if current_start is None:
                current_start = start
                current_end = end
                continue

            if start < current_end:  # ty:ignore[unsupported-operator]
                current_end = max(current_end, end)  # ty:ignore[invalid-argument-type]
            else:
                metrics["in_bed_seconds"] += (current_end - current_start).total_seconds()  # ty:ignore[unsupported-operator]
                current_start = start
                current_end = end

        if current_start and current_end:
            metrics["in_bed_seconds"] += (current_end - current_start).total_seconds()
    else:
        metrics["in_bed_seconds"] = (
            metrics["awake_seconds"]
            + metrics["sleeping_seconds"]
            + metrics["light_seconds"]
            + metrics["deep_seconds"]
            + metrics["rem_seconds"]
        )

    return metrics, cleaned_stages


def finish_sleep(db_session: DbSession, user_id: str, state: SleepState) -> None:
    """Finish a sleep session and save the record to the database.

    Runs in the account the session arrived through. The most recent night is not
    stale when it is uploaded, so it is finalised by ``finalize_stale_sleeps``, which
    has no account scope of its own; without the session's account the night would be
    filed under a new connection-less data source instead of the device's own.
    """
    with active_connection(state.user_connection_id or get_active_connection_id()):
        _finish_sleep(db_session, user_id, state)


def _finish_sleep(db_session: DbSession, user_id: str, state: SleepState) -> None:
    """Save a finished sleep session, merging it with an adjacent stored one.

    Before creating a new record the function checks whether an existing adjacent
    sleep session is already in the database (gap ≤ ``sleep_end_gap_minutes``).
    When found, the two sessions are merged: the existing record is deleted and a
    new record is created from the combined stages.  This handles the Apple SDK
    pattern of sending one night's sleep as many consecutive small payloads — each
    payload is finalized immediately (historical data is available right away) and
    each merge step extends the accumulated DB record until the whole night is
    represented as a single session.
    """
    if not state.has_sleep_stage:
        # Awake alone waits for the writer's next upload; once the writer goes quiet it is dropped.
        if _writer_quiet(state):
            delete_sleep_state(user_id, state)
        return

    # The lookup spans the upload's own stages without its leading awake, so that awake
    # cannot bridge the night to an unrelated session (a nap, for example).
    _, own_stages = _calculate_final_metrics(_drop_leading_awake(state.stages))
    lookup_start = own_stages[0].start_time if own_stages else state.start_time
    lookup_end = own_stages[-1].end_time if own_stages else state.end_time

    # --- Merge with an adjacent existing session if one exists ---
    source_for_lookup = state.source_name if state.source_name != "unknown" else None
    adjacent = event_record_service.find_adjacent_sleep_record(
        db_session,
        UUID(user_id),
        lookup_start,
        lookup_end,
        settings.sleep_end_gap_minutes,
        source=source_for_lookup,
        provider=state.provider,
        source_app_id=state.source_app_id,
        # The upload task binds the account the batch arrived through; the record
        # written below resolves its data source from the same binding.
        user_connection_id=get_active_connection_id(),
    )

    # Deserialise the stored stages back to SleepStateStage so we can feed them into
    # _calculate_final_metrics together with the new stages. They go first, so a stored
    # stage keeps winning a tie with a new one.
    stages: list[SleepStateStage] = []
    if adjacent is not None and adjacent.sleep_detail and adjacent.sleep_detail.sleep_stages:
        for s in adjacent.sleep_detail.sleep_stages:
            with contextlib.suppress(Exception):
                stages.append(SleepStateStage.model_validate(s))
    stages += state.stages

    # Stored stages have no in_bed, so don't re-trim the awake the record already counted.
    stages = _drop_leading_awake(
        stages,
        protect_from=adjacent.start_datetime if adjacent is not None else None,
    )

    # Recalculate metrics from stages to handle overlaps/duplicates
    metrics, cleaned_stages = _calculate_final_metrics(stages)

    if cleaned_stages:
        start_time = cleaned_stages[0].start_time
        end_time = cleaned_stages[-1].end_time
    else:
        end_time = state.end_time
        start_time = state.start_time

    if adjacent is not None:
        # Expand the session window to cover both records.
        start_time = min(adjacent.start_datetime, start_time)
        end_time = max(adjacent.end_datetime, end_time)

        # Remove the old record before creating the merged one (cascade deletes detail).
        event_record_service.delete(db_session, adjacent.id)

    # ---

    total_duration = (end_time - start_time).total_seconds()
    total_sleep_seconds = (
        metrics["sleeping_seconds"] + metrics["light_seconds"] + metrics["deep_seconds"] + metrics["rem_seconds"]
    )
    time_in_bed_seconds = max(metrics["in_bed_seconds"], total_sleep_seconds + metrics["awake_seconds"])
    sleep_efficiency = (
        Decimal(str(total_sleep_seconds / time_in_bed_seconds * 100)) if time_in_bed_seconds > 0 else None
    )

    # Upstream #1953: a stage the source did not measure is None, not 0 minutes.
    has_phases, has_awake = measured_stages(cleaned_stages)

    sleep_record = EventRecordCreate(
        id=uuid4(),
        external_id=state.uuid,
        user_id=UUID(user_id),
        start_datetime=start_time,
        end_datetime=end_time,
        zone_offset=state.zone_offset,
        duration_seconds=int(total_duration),
        category=EventCategory.SLEEP,
        type="sleep_session",
        source_name=state.source_name or "unknown",
        source=source_for_lookup,
        provider=state.provider,
        device_model=state.device_model,
        device_type=state.device_type,
        provider_device_id=state.provider_device_id,
        source_app_id=state.source_app_id,
        device_manufacturer=state.device_manufacturer,
    )

    detail = EventRecordDetailCreate(
        record_id=sleep_record.id,
        sleep_total_duration_minutes=int(total_sleep_seconds // 60),
        sleep_time_in_bed_minutes=int(time_in_bed_seconds // 60),
        sleep_deep_minutes=int(metrics["deep_seconds"] // 60) if has_phases else None,
        sleep_rem_minutes=int(metrics["rem_seconds"] // 60) if has_phases else None,
        sleep_light_minutes=int(metrics["light_seconds"] // 60) if has_phases else None,
        sleep_awake_minutes=int(metrics["awake_seconds"] // 60) if has_awake else None,
        sleep_efficiency_score=sleep_efficiency,
        is_nap=False,  # re-flagged after the write
        sleep_stages=cleaned_stages or None,
    )

    try:
        created_or_existing_record = event_record_service.create(db_session, sleep_record)
        # Always use the returned record's ID (whether newly created or existing)
        detail_for_record = detail.model_copy(update={"record_id": created_or_existing_record.id})
        event_record_service.create_detail(db_session, detail_for_record, detail_type=EventCategory.SLEEP)
        _save_provider_sleep_score(db_session, user_id, state, created_or_existing_record, start_time)
        # Delete from Redis only after a successful DB write so a transient error
        # keeps the session available for the next periodic finalization attempt.
        delete_sleep_state(user_id, state)
        event_record_service.reclassify_sleep_naps_after_write(db_session, UUID(user_id), created_or_existing_record)
    except Exception as e:
        logger.error(
            "Error saving sleep record",
            provider=state.provider or "unknown",
            action="sleep_record_save_error",
            user_id=user_id,
            event_record_id=sleep_record.id,
            error=str(e),
        )


def _save_provider_sleep_score(
    db_session: DbSession,
    user_id: str,
    state: SleepState,
    record: EventRecord,
    start_time: datetime,
) -> None:
    """Persist the provider-computed sleep score (e.g. Samsung SLEEP_SCORE) linked to the session."""
    if state.sleep_score is None or state.provider is None:
        return
    try:
        provider = ProviderName(state.provider)
    except ValueError:
        return

    health_score_service.bulk_create(
        db_session,
        [
            HealthScoreCreate(
                id=uuid4(),
                user_id=UUID(user_id),
                data_source_id=record.data_source_id,
                provider=provider,
                category=HealthScoreCategory.SLEEP,
                value=state.sleep_score,
                recorded_at=start_time,
                zone_offset=state.zone_offset,
                event_record_id=record.id,
            )
        ],
    )
    db_session.commit()
