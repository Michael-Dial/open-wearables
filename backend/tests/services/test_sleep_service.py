"""
Tests for Apple HealthKit sleep service processing.

Tests the sleep pipeline (handle_sleep_data, _apply_transition, _calculate_final_metrics,
finish_sleep) using synthetic payloads modeled after real Apple HealthKit SDK data.

Apple Watch sleep data patterns:
- Older Apple Watch (pre-watchOS 9): only "in_bed" and "sleeping" stages
- Newer Apple Watch (watchOS 9+): "in_bed", "awake", "light", "deep", "rem" stages
"""

from collections.abc import Generator
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.constants.series_types.sdk import SleepPhase
from app.constants.sleep import SleepStageType
from app.models import DataSource, EventRecord, HealthScore, User
from app.schemas.enums import HealthScoreCategory, ProviderName
from app.schemas.model_crud.activities import (
    EventRecordCreate,
    EventRecordDetailCreate,
)
from app.schemas.providers.mobile_sdk import (
    SleepState,
    SleepStateStage,
    SyncRequest,
)
from app.services.sdk.sleep_service import (
    _apply_transition,
    _calculate_final_metrics,
    _create_new_sleep_state,
    _drop_leading_awake,
    finish_sleep,
    handle_sleep_data,
    is_ready_to_finish,
    load_sleep_state,
    session_scope,
)
from app.utils.connection_context import active_connection
from tests.factories import UserConnectionFactory, UserFactory


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00"))


def _saved_states_by_device(mock_redis: MagicMock) -> dict[str, SleepState]:
    """The session each device accumulated, read back out of the mocked Redis.

    Keyed by ``device_model`` because that is what distinguishes the streams in
    these payloads — the synthetic sources carry no name, so the source label is
    "unknown" for all of them.
    """
    states: dict[str, SleepState] = {}
    for call in mock_redis.set.call_args_list:
        state = SleepState.model_validate_json(call[0][1])
        states[state.device_model or "unknown"] = state
    return states


# ---------------------------------------------------------------------------
# Synthetic payload: older Apple Watch (pre-watchOS 9) with sleeping + in_bed
# Mimics pattern: Watch sends "sleeping" segments, iPhone sends "in_bed"
# ---------------------------------------------------------------------------
OLD_WATCH_PAYLOAD = {
    "provider": "apple",
    "sdkVersion": "0.5.0",
    "syncTimestamp": "2026-03-11T13:28:04Z",
    "data": {
        "records": [],
        "workouts": [],
        "sleep": [
            {
                "id": "aaaa1111-0000-0000-0000-000000000001",
                "parentId": None,
                "stage": "sleeping",
                "startDate": "2026-03-10T23:00:00Z",
                "endDate": "2026-03-10T23:50:00Z",
                "source": {
                    "device_type": "watch",
                    "device_model": "Watch3,3",
                },
            },
            {
                "id": "aaaa1111-0000-0000-0000-000000000002",
                "parentId": None,
                "stage": "sleeping",
                "startDate": "2026-03-10T23:52:00Z",
                "endDate": "2026-03-11T00:45:00Z",
                "source": {
                    "device_type": "watch",
                    "device_model": "Watch3,3",
                },
            },
            {
                "id": "aaaa1111-0000-0000-0000-000000000003",
                "parentId": None,
                "stage": "sleeping",
                "startDate": "2026-03-11T00:47:00Z",
                "endDate": "2026-03-11T01:30:00Z",
                "source": {
                    "device_type": "watch",
                    "device_model": "Watch3,3",
                },
            },
            {
                "id": "aaaa1111-0000-0000-0000-000000000004",
                "parentId": None,
                "stage": "in_bed",
                "startDate": "2026-03-10T22:55:00Z",
                "endDate": "2026-03-11T01:35:00Z",
                "source": {
                    "device_type": "phone",
                    "device_model": "iPhone15,2",
                },
            },
        ],
    },
}

# ---------------------------------------------------------------------------
# Synthetic payload: detailed stages (watchOS 9+ style)
# ---------------------------------------------------------------------------
DETAILED_STAGES_PAYLOAD = {
    "provider": "apple",
    "sdkVersion": "1.0.0",
    "syncTimestamp": "2026-03-11T13:28:04Z",
    "data": {
        "records": [],
        "workouts": [],
        "sleep": [
            {
                "id": "A001",
                "stage": "in_bed",
                "startDate": "2026-03-10T22:00:00Z",
                "endDate": "2026-03-11T06:00:00Z",
                "source": {"device_type": "phone", "device_model": "iPhone15,2"},
            },
            {
                "id": "A002",
                "stage": "light",
                "startDate": "2026-03-10T22:15:00Z",
                "endDate": "2026-03-10T23:00:00Z",
                "source": {"device_type": "watch", "device_model": "Watch7,1"},
            },
            {
                "id": "A003",
                "stage": "deep",
                "startDate": "2026-03-10T23:00:00Z",
                "endDate": "2026-03-11T00:30:00Z",
                "source": {"device_type": "watch", "device_model": "Watch7,1"},
            },
            {
                "id": "A004",
                "stage": "rem",
                "startDate": "2026-03-11T00:30:00Z",
                "endDate": "2026-03-11T01:15:00Z",
                "source": {"device_type": "watch", "device_model": "Watch7,1"},
            },
            {
                "id": "A005",
                "stage": "awake",
                "startDate": "2026-03-11T01:15:00Z",
                "endDate": "2026-03-11T01:25:00Z",
                "source": {"device_type": "watch", "device_model": "Watch7,1"},
            },
            {
                "id": "A006",
                "stage": "deep",
                "startDate": "2026-03-11T01:25:00Z",
                "endDate": "2026-03-11T02:30:00Z",
                "source": {"device_type": "watch", "device_model": "Watch7,1"},
            },
            {
                "id": "A007",
                "stage": "light",
                "startDate": "2026-03-11T02:30:00Z",
                "endDate": "2026-03-11T04:00:00Z",
                "source": {"device_type": "watch", "device_model": "Watch7,1"},
            },
            {
                "id": "A008",
                "stage": "rem",
                "startDate": "2026-03-11T04:00:00Z",
                "endDate": "2026-03-11T05:00:00Z",
                "source": {"device_type": "watch", "device_model": "Watch7,1"},
            },
            {
                "id": "A009",
                "stage": "light",
                "startDate": "2026-03-11T05:00:00Z",
                "endDate": "2026-03-11T05:45:00Z",
                "source": {"device_type": "watch", "device_model": "Watch7,1"},
            },
        ],
    },
}


class TestCalculateFinalMetrics:
    """Tests for _calculate_final_metrics with different stage combinations."""

    def test_sleeping_stages_only(self) -> None:
        """Older Apple Watch data: only 'sleeping' stages should NOT map to deep."""
        stages = [
            SleepStateStage(
                stage=SleepStageType.SLEEPING,
                start_time=_dt("2026-03-10T23:00:00Z"),
                end_time=_dt("2026-03-10T23:50:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.SLEEPING,
                start_time=_dt("2026-03-10T23:52:00Z"),
                end_time=_dt("2026-03-11T00:45:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.SLEEPING,
                start_time=_dt("2026-03-11T00:47:00Z"),
                end_time=_dt("2026-03-11T01:30:00Z"),
            ),
        ]

        metrics, cleaned = _calculate_final_metrics(stages)

        # "sleeping" should go to sleeping_seconds, NOT deep_seconds
        assert metrics["deep_seconds"] == 0
        assert metrics["light_seconds"] == 0
        assert metrics["rem_seconds"] == 0
        assert metrics["sleeping_seconds"] > 0

        # All cleaned stages should be SLEEPING type
        for s in cleaned:
            assert s.stage == SleepStageType.SLEEPING

        # Total sleeping time: 50min + 53min + 43min = 146min = 8760s
        total_sleeping = metrics["sleeping_seconds"]
        assert total_sleeping == pytest.approx(8760, abs=60)

    def test_sleeping_plus_in_bed(self) -> None:
        """Mixed old-style data: sleeping (watch) + in_bed (phone)."""
        stages = [
            SleepStateStage(
                stage=SleepStageType.SLEEPING,
                start_time=_dt("2026-03-10T23:00:00Z"),
                end_time=_dt("2026-03-11T01:30:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.IN_BED,
                start_time=_dt("2026-03-10T22:55:00Z"),
                end_time=_dt("2026-03-11T01:35:00Z"),
            ),
        ]

        metrics, cleaned = _calculate_final_metrics(stages)

        # deep should be 0 — sleeping is not deep
        assert metrics["deep_seconds"] == 0
        assert metrics["sleeping_seconds"] > 0
        # in_bed calculated from in_bed intervals
        assert metrics["in_bed_seconds"] > 0
        # Cleaned stages should only include sleeping (not in_bed)
        assert all(s.stage == SleepStageType.SLEEPING for s in cleaned)

    def test_detailed_stages(self) -> None:
        """Modern Apple Watch data with deep/light/rem/awake breakdown."""
        stages = [
            SleepStateStage(
                stage=SleepStageType.LIGHT, start_time=_dt("2026-03-10T22:15:00Z"), end_time=_dt("2026-03-10T23:00:00Z")
            ),
            SleepStateStage(
                stage=SleepStageType.DEEP, start_time=_dt("2026-03-10T23:00:00Z"), end_time=_dt("2026-03-11T00:30:00Z")
            ),
            SleepStateStage(
                stage=SleepStageType.REM, start_time=_dt("2026-03-11T00:30:00Z"), end_time=_dt("2026-03-11T01:15:00Z")
            ),
            SleepStateStage(
                stage=SleepStageType.AWAKE, start_time=_dt("2026-03-11T01:15:00Z"), end_time=_dt("2026-03-11T01:25:00Z")
            ),
            SleepStateStage(
                stage=SleepStageType.DEEP, start_time=_dt("2026-03-11T01:25:00Z"), end_time=_dt("2026-03-11T02:30:00Z")
            ),
        ]

        metrics, cleaned = _calculate_final_metrics(stages)

        assert metrics["sleeping_seconds"] == 0
        assert metrics["light_seconds"] == 45 * 60  # 45 min
        assert metrics["deep_seconds"] == (90 + 65) * 60  # 155 min
        assert metrics["rem_seconds"] == 45 * 60  # 45 min
        assert metrics["awake_seconds"] == 10 * 60  # 10 min

    def test_in_bed_fallback_includes_sleeping(self) -> None:
        """When no in_bed stages exist, in_bed_seconds should sum all sleep types."""
        stages = [
            SleepStateStage(
                stage=SleepStageType.SLEEPING,
                start_time=_dt("2026-03-11T00:00:00Z"),
                end_time=_dt("2026-03-11T06:00:00Z"),
            ),
        ]

        metrics, _ = _calculate_final_metrics(stages)

        # No in_bed stages → fallback includes sleeping_seconds
        assert metrics["in_bed_seconds"] == metrics["sleeping_seconds"] + metrics["awake_seconds"]

    def test_empty_stages(self) -> None:
        """Empty stages list should return zero metrics."""
        metrics, cleaned = _calculate_final_metrics([])

        assert metrics["sleeping_seconds"] == 0
        assert metrics["deep_seconds"] == 0
        assert metrics["in_bed_seconds"] == 0
        assert cleaned == []

    def test_only_in_bed_treated_as_sleeping(self) -> None:
        """When only in_bed stages exist (no sleep phases), treat in_bed as sleeping."""
        stages = [
            SleepStateStage(
                stage=SleepStageType.IN_BED,
                start_time=_dt("2026-04-10T22:30:00Z"),
                end_time=_dt("2026-04-11T06:00:00Z"),
            ),
        ]

        metrics, cleaned = _calculate_final_metrics(stages)

        # in_bed should be converted to sleeping
        assert metrics["sleeping_seconds"] == 7.5 * 3600
        assert metrics["deep_seconds"] == 0
        assert metrics["light_seconds"] == 0
        assert metrics["rem_seconds"] == 0
        # in_bed_seconds still calculated from original in_bed intervals
        assert metrics["in_bed_seconds"] == 7.5 * 3600
        # Hypnogram should show sleeping, not in_bed
        assert len(cleaned) == 1
        assert cleaned[0].stage == SleepStageType.SLEEPING

    def test_detailed_plus_sleeping_wrapper_excludes_sleeping(self) -> None:
        """When detailed phases + sleeping wrapper coexist, sleeping is dropped."""
        stages = [
            SleepStateStage(
                stage=SleepStageType.SLEEPING,
                start_time=_dt("2026-04-10T22:00:00Z"),
                end_time=_dt("2026-04-11T06:00:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.LIGHT,
                start_time=_dt("2026-04-10T22:10:00Z"),
                end_time=_dt("2026-04-10T23:00:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.DEEP,
                start_time=_dt("2026-04-10T23:00:00Z"),
                end_time=_dt("2026-04-11T01:00:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.REM,
                start_time=_dt("2026-04-11T01:00:00Z"),
                end_time=_dt("2026-04-11T02:00:00Z"),
            ),
        ]

        metrics, cleaned = _calculate_final_metrics(stages)

        # sleeping wrapper must NOT be counted
        assert metrics["sleeping_seconds"] == 0
        assert metrics["light_seconds"] == 50 * 60
        assert metrics["deep_seconds"] == 2 * 3600
        assert metrics["rem_seconds"] == 1 * 3600
        # Hypnogram should not contain sleeping
        stage_types = {s.stage for s in cleaned}
        assert SleepStageType.SLEEPING not in stage_types
        assert SleepStageType.IN_BED not in stage_types

    def test_detailed_plus_sleeping_plus_in_bed(self) -> None:
        """Full modern scenario: in_bed + sleeping wrapper + detailed phases."""
        stages = [
            SleepStateStage(
                stage=SleepStageType.IN_BED,
                start_time=_dt("2026-04-10T22:00:00Z"),
                end_time=_dt("2026-04-11T06:00:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.SLEEPING,
                start_time=_dt("2026-04-10T22:00:00Z"),
                end_time=_dt("2026-04-11T06:00:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.DEEP,
                start_time=_dt("2026-04-10T22:30:00Z"),
                end_time=_dt("2026-04-11T00:00:00Z"),
            ),
            SleepStateStage(
                stage=SleepStageType.LIGHT,
                start_time=_dt("2026-04-11T00:00:00Z"),
                end_time=_dt("2026-04-11T02:00:00Z"),
            ),
        ]

        metrics, cleaned = _calculate_final_metrics(stages)

        # Only detailed phases should be counted
        assert metrics["sleeping_seconds"] == 0
        assert metrics["deep_seconds"] == 1.5 * 3600
        assert metrics["light_seconds"] == 2 * 3600
        # in_bed still calculated from original intervals
        assert metrics["in_bed_seconds"] == 8 * 3600
        # Hypnogram: only deep + light
        stage_types = {s.stage for s in cleaned}
        assert stage_types == {SleepStageType.DEEP, SleepStageType.LIGHT}


class TestFinishSleep:
    """Tests for finish_sleep with different stage compositions."""

    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.delete_sleep_state")
    def test_finish_sleep_with_sleeping_stages(
        self,
        mock_delete_state: MagicMock,
        mock_event_service: MagicMock,
        db: Session,
    ) -> None:
        """Finish sleep with old-style 'sleeping' data should set correct totals."""
        user_id = str(uuid4())
        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        state = SleepState(
            uuid=str(uuid4()),
            source_name="Apple Watch",
            device_model="Watch3,3",
            provider="apple",
            start_time=_dt("2026-03-15T23:00:00Z"),
            end_time=_dt("2026-03-16T01:30:00Z"),
            last_start_timestamp=_dt("2026-03-16T00:47:00Z"),
            last_end_timestamp=_dt("2026-03-16T01:30:00Z"),
            sleeping_seconds=8760.0,
            stages=[
                SleepStateStage(
                    stage=SleepStageType.SLEEPING,
                    start_time=_dt("2026-03-15T23:00:00Z"),
                    end_time=_dt("2026-03-15T23:50:00Z"),
                ),
                SleepStateStage(
                    stage=SleepStageType.SLEEPING,
                    start_time=_dt("2026-03-15T23:52:00Z"),
                    end_time=_dt("2026-03-16T00:45:00Z"),
                ),
                SleepStateStage(
                    stage=SleepStageType.SLEEPING,
                    start_time=_dt("2026-03-16T00:47:00Z"),
                    end_time=_dt("2026-03-16T01:30:00Z"),
                ),
            ],
        )

        finish_sleep(db, user_id, state)

        # Verify create was called
        mock_event_service.create.assert_called_once()
        mock_event_service.create_detail.assert_called_once()

        # Check the detail payload
        detail_call = mock_event_service.create_detail.call_args
        detail = detail_call[0][1]  # second positional arg

        # Total duration should include sleeping time
        assert detail.sleep_total_duration_minutes > 0
        # Deep/rem/light should all be 0 (no breakdown available)
        # Upstream #1953: phases the watch did not stage are unreported, not 0 minutes
        assert detail.sleep_deep_minutes is None
        assert detail.sleep_rem_minutes is None
        assert detail.sleep_light_minutes is None
        # Stages should be present
        assert detail.sleep_stages is not None
        assert len(detail.sleep_stages) == 3
        assert all(s.stage == SleepStageType.SLEEPING for s in detail.sleep_stages)

    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.delete_sleep_state")
    def test_finish_sleep_with_detailed_stages(
        self,
        mock_delete_state: MagicMock,
        mock_event_service: MagicMock,
        db: Session,
    ) -> None:
        """Finish sleep with detailed stages should set deep/rem/light correctly."""
        user_id = str(uuid4())
        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        state = SleepState(
            uuid=str(uuid4()),
            source_name="Apple Watch",
            device_model="Watch7,1",
            provider="apple",
            start_time=_dt("2026-03-10T22:15:00Z"),
            end_time=_dt("2026-03-11T02:30:00Z"),
            last_start_timestamp=_dt("2026-03-11T01:25:00Z"),
            last_end_timestamp=_dt("2026-03-11T02:30:00Z"),
            light_seconds=2700.0,  # 45 min
            deep_seconds=9300.0,  # 155 min
            rem_seconds=2700.0,  # 45 min
            awake_seconds=600.0,  # 10 min
            stages=[
                SleepStateStage(
                    stage=SleepStageType.LIGHT,
                    start_time=_dt("2026-03-10T22:15:00Z"),
                    end_time=_dt("2026-03-10T23:00:00Z"),
                ),
                SleepStateStage(
                    stage=SleepStageType.DEEP,
                    start_time=_dt("2026-03-10T23:00:00Z"),
                    end_time=_dt("2026-03-11T00:30:00Z"),
                ),
                SleepStateStage(
                    stage=SleepStageType.REM,
                    start_time=_dt("2026-03-11T00:30:00Z"),
                    end_time=_dt("2026-03-11T01:15:00Z"),
                ),
                SleepStateStage(
                    stage=SleepStageType.AWAKE,
                    start_time=_dt("2026-03-11T01:15:00Z"),
                    end_time=_dt("2026-03-11T01:25:00Z"),
                ),
                SleepStateStage(
                    stage=SleepStageType.DEEP,
                    start_time=_dt("2026-03-11T01:25:00Z"),
                    end_time=_dt("2026-03-11T02:30:00Z"),
                ),
            ],
        )

        finish_sleep(db, user_id, state)

        detail = mock_event_service.create_detail.call_args[0][1]

        assert detail.sleep_deep_minutes == 155
        assert detail.sleep_light_minutes == 45
        assert detail.sleep_rem_minutes == 45
        assert detail.sleep_awake_minutes == 10
        assert detail.sleep_total_duration_minutes == 245  # light+deep+rem (no sleeping)


class TestHandleSleepDataIntegration:
    """Integration tests for handle_sleep_data with real payload structures."""

    @patch("app.services.sdk.sleep_service.celery_app")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_handle_real_payload_sleeping_stages(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        """Process a synthetic payload with in_bed + sleeping stages.

        Modeled after older Apple Watch pattern:
        - 3 sleeping segments (Watch3,3)
        - 1 in_bed segment (iPhone15,2)

        Two devices reported, so two sessions: a session belongs to the device that
        recorded it. Folding them together would stamp the whole night with whichever
        record sorted first — here the phone's in_bed, which starts five minutes
        earlier than the watch's first sleeping segment.
        """
        user_id = str(uuid4())

        mock_redis = MagicMock()
        mock_redis.get.return_value = None  # No existing state
        mock_redis_func.return_value = mock_redis

        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        request = SyncRequest.model_validate(OLD_WATCH_PAYLOAD)

        handle_sleep_data(db, request, user_id)

        # Sleep state should be saved to Redis (session not yet finalized —
        # that happens via the dispatched finalize_stale_sleeps task)
        assert mock_redis.set.called

        # The finalize task should be dispatched
        mock_finalize.send_task.assert_called_once()

        # One saved state per reporting device, addressed by a distinct Redis key.
        states = _saved_states_by_device(mock_redis)
        assert set(states) == {"Watch3,3", "iPhone15,2"}

        watch = states["Watch3,3"]
        phone = states["iPhone15,2"]

        # The watch recorded the sleep: sleeping_seconds populated, no detailed stages.
        assert watch.sleeping_seconds > 0
        assert watch.deep_seconds == 0
        assert watch.light_seconds == 0
        assert watch.rem_seconds == 0
        assert watch.device_model == "Watch3,3"

        # All three of the watch's segments are within the gap threshold of each
        # other, so they accumulate into that one session.
        sleeping_stages = [s for s in watch.stages if s.stage == SleepStageType.SLEEPING]
        assert len(sleeping_stages) == 3
        assert not [s for s in watch.stages if s.stage == SleepStageType.IN_BED]

        # The phone contributed only in_bed, and it stays on the phone's session.
        assert [s.stage for s in phone.stages] == [SleepStageType.IN_BED]
        assert phone.device_model == "iPhone15,2"

    @patch("app.services.sdk.sleep_service.celery_app")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_handle_detailed_stages_payload(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        """Process a modern payload with detailed sleep stages."""
        user_id = str(uuid4())

        mock_redis = MagicMock()
        mock_redis.get.return_value = None
        mock_redis_func.return_value = mock_redis

        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        request = SyncRequest.model_validate(DETAILED_STAGES_PAYLOAD)

        handle_sleep_data(db, request, user_id)

        # Verify saved state
        last_set_call = mock_redis.set.call_args_list[-1]
        state = SleepState.model_validate_json(last_set_call[0][1])

        assert state.sleeping_seconds == 0
        assert state.deep_seconds > 0
        assert state.light_seconds > 0
        assert state.rem_seconds > 0
        assert state.awake_seconds > 0

        # Verify stage types
        stage_types = {s.stage for s in state.stages}
        assert SleepStageType.DEEP in stage_types
        assert SleepStageType.LIGHT in stage_types
        assert SleepStageType.REM in stage_types
        assert SleepStageType.AWAKE in stage_types


class TestSDKSyncEndpointSleep:
    """Test the /sdk/users/{user_id}/sync endpoint with sleep payloads."""

    def test_sync_endpoint_accepts_sleeping_stage(
        self,
        client: MagicMock,
        db: Session,
    ) -> None:
        """Endpoint should validate payload with 'sleeping' stage (older Apple Watch)."""
        from app.utils.security import create_access_token

        user_id = str(uuid4())
        token = create_access_token(subject=user_id, scope="sdk", app_id="test_app")

        with patch("app.api.routes.v1.sdk_sync.process_sdk_upload") as mock_task:
            mock_task.delay.return_value = None

            response = client.post(
                "/api/v1/sdk/users/" + user_id + "/sync/",
                headers={"Authorization": f"Bearer {token}"},
                json=OLD_WATCH_PAYLOAD,
            )

        assert response.status_code == 202
        data = response.json()
        assert data["status_code"] == 202
        mock_task.delay.assert_called_once()

    def test_sync_endpoint_accepts_detailed_stages(
        self,
        client: MagicMock,
        db: Session,
    ) -> None:
        """Endpoint should validate payload with detailed sleep stages."""
        from app.utils.security import create_access_token

        user_id = str(uuid4())
        token = create_access_token(subject=user_id, scope="sdk", app_id="test_app")

        with patch("app.api.routes.v1.sdk_sync.process_sdk_upload") as mock_task:
            mock_task.delay.return_value = None

            response = client.post(
                "/api/v1/sdk/users/" + user_id + "/sync/",
                headers={"Authorization": f"Bearer {token}"},
                json=DETAILED_STAGES_PAYLOAD,
            )

        assert response.status_code == 202
        data = response.json()
        assert data["status_code"] == 202


class TestSessionsAreScopedPerDevice:
    """Regression tests: one open sleep session per device, never one per user.

    The state machine used to key its session on the user alone.  Apple Health
    relays every sleep-writing app on the phone through a single upload, so a user
    running a ring, a bed sensor and a watch has all three describing the same
    night.  Whichever record sorted first opened the session and stamped its own
    source on it; every other device's stages were then accumulated into that
    session and vanished under the wrong name.  A watch can record sleep perfectly,
    every night, and still own no sessions at all.
    """

    @staticmethod
    def _payload(*entries: dict) -> dict:
        return {
            "provider": "apple",
            "sdkVersion": "1.0.0",
            "syncTimestamp": "2026-03-11T13:28:04Z",
            "data": {"records": [], "workouts": [], "sleep": list(entries)},
        }

    @staticmethod
    def _stage(id_: str, stage: str, start: str, end: str, name: str, model: str) -> dict:
        return {
            "id": id_,
            "stage": stage,
            "startDate": start,
            "endDate": end,
            "source": {"name": name, "device_model": model},
        }

    @patch("app.integrations.celery.tasks.finalize_stale_sleep_task.finalize_stale_sleeps")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_an_earlier_source_does_not_swallow_the_watch(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        """A bed sensor that starts first must not absorb the watch's whole night."""
        user_id = str(uuid4())

        mock_redis = MagicMock()
        mock_redis.get.return_value = None
        mock_redis_func.return_value = mock_redis

        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        # The bed sensor sorts first; the watch's staged night sits inside its window.
        request = SyncRequest.model_validate(
            self._payload(
                self._stage(
                    "B1",
                    "asleepUnspecified",
                    "2026-03-10T22:00:00Z",
                    "2026-03-11T06:00:00Z",
                    "Eight Sleep",
                    "iPhone18,1",
                ),
                self._stage(
                    "W1",
                    "asleepCore",
                    "2026-03-10T22:30:00Z",
                    "2026-03-11T00:00:00Z",
                    "Michael's Apple Watch",
                    "Watch7,12",
                ),
                self._stage(
                    "W2",
                    "asleepDeep",
                    "2026-03-11T00:00:00Z",
                    "2026-03-11T01:30:00Z",
                    "Michael's Apple Watch",
                    "Watch7,12",
                ),
                self._stage(
                    "W3",
                    "asleepREM",
                    "2026-03-11T01:30:00Z",
                    "2026-03-11T02:30:00Z",
                    "Michael's Apple Watch",
                    "Watch7,12",
                ),
            )
        )

        result = handle_sleep_data(db, request, user_id)

        states = {s.source_name: s for s in _saved_states_by_device(mock_redis).values()}

        # The watch owns a session of its own, with its own stages on it.
        assert "Michael's Apple Watch" in states, f"the watch has no session of its own; sessions: {sorted(states)}"
        watch = states["Michael's Apple Watch"]
        assert watch.device_model == "Watch7,12"
        assert watch.light_seconds > 0
        assert watch.deep_seconds > 0
        assert watch.rem_seconds > 0

        # And the bed sensor still owns its own, unchanged.
        assert "Eight Sleep" in states
        assert states["Eight Sleep"].sleeping_seconds == 8 * 3600
        assert states["Eight Sleep"].deep_seconds == 0

        # Every record is accounted for, per source, so a loss is never silent.
        assert result["incoming_by_source"] == {"Eight Sleep": 1, "Michael's Apple Watch": 3}
        assert result["applied_by_source"] == {"Eight Sleep": 1, "Michael's Apple Watch": 3}
        assert result["applied"] == 4

    @patch("app.integrations.celery.tasks.finalize_stale_sleep_task.finalize_stale_sleeps")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_same_name_on_two_devices_stays_separate(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        """Replacing a watch reuses the name; the two devices are still distinct.

        HealthKit keeps writing under the name the user gave the watch, so an old
        and a new watch share a source label and are told apart only by model.
        """
        user_id = str(uuid4())

        mock_redis = MagicMock()
        mock_redis.get.return_value = None
        mock_redis_func.return_value = mock_redis

        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        request = SyncRequest.model_validate(
            self._payload(
                self._stage(
                    "O1",
                    "asleepCore",
                    "2026-03-10T22:30:00Z",
                    "2026-03-11T00:00:00Z",
                    "Michael's Apple Watch",
                    "Watch7,5",
                ),
                self._stage(
                    "N1",
                    "asleepDeep",
                    "2026-03-10T22:35:00Z",
                    "2026-03-11T00:05:00Z",
                    "Michael's Apple Watch",
                    "Watch7,12",
                ),
            )
        )

        handle_sleep_data(db, request, user_id)

        states = _saved_states_by_device(mock_redis)
        assert set(states) == {"Watch7,5", "Watch7,12"}
        assert states["Watch7,5"].light_seconds > 0
        assert states["Watch7,5"].deep_seconds == 0
        assert states["Watch7,12"].deep_seconds > 0
        assert states["Watch7,12"].light_seconds == 0

    @patch("app.integrations.celery.tasks.finalize_stale_sleep_task.finalize_stale_sleeps")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_each_stream_resumes_its_own_stored_session(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        """A second payload must extend the right device's session, not any session."""
        user_id = str(uuid4())

        mock_redis = MagicMock()
        mock_redis_func.return_value = mock_redis

        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        first = SyncRequest.model_validate(
            self._payload(
                self._stage(
                    "B1",
                    "asleepUnspecified",
                    "2026-03-10T22:00:00Z",
                    "2026-03-10T23:00:00Z",
                    "Eight Sleep",
                    "iPhone18,1",
                ),
                self._stage(
                    "W1",
                    "asleepCore",
                    "2026-03-10T22:30:00Z",
                    "2026-03-11T00:00:00Z",
                    "Michael's Apple Watch",
                    "Watch7,12",
                ),
            )
        )

        mock_redis.get.return_value = None
        handle_sleep_data(db, first, user_id)

        stored = {call[0][0]: call[0][1] for call in mock_redis.set.call_args_list}
        mock_redis.set.reset_mock()
        mock_redis.get.side_effect = lambda k: stored.get(k)

        second = SyncRequest.model_validate(
            self._payload(
                self._stage(
                    "W2",
                    "asleepDeep",
                    "2026-03-11T00:00:00Z",
                    "2026-03-11T01:30:00Z",
                    "Michael's Apple Watch",
                    "Watch7,12",
                ),
            )
        )
        handle_sleep_data(db, second, user_id)

        states = _saved_states_by_device(mock_redis)

        # Only the watch's stream was touched, and it kept its earlier stage.
        assert set(states) == {"Watch7,12"}
        watch = states["Watch7,12"]
        assert watch.source_name == "Michael's Apple Watch"
        assert watch.light_seconds > 0, "the earlier core segment was dropped"
        assert watch.deep_seconds > 0


class TestNoIntermediateRedisSaves:
    """Regression test: Redis state must only be saved once per stream, not per stage.

    Previously, save_sleep_state was called inside the per-stage loop, exposing
    partially-accumulated intermediate states to the concurrent finalize_stale_sleeps
    task.  That task could read a partial state, decide it was stale, and finalize it
    — producing a duplicate (subset) sleep record.  Moving the save outside the loop
    prevents this race condition.

    A batch now accumulates one session per reporting device, so the bound is one
    save per device rather than one per batch.  What must never happen is a save
    *inside* the stage loop, which is what the per-key counting below asserts.
    """

    @patch("app.services.sdk.sleep_service.celery_app")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_redis_set_called_once_per_batch(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        """Redis .set() should be called once per device, after all of its stages."""
        user_id = str(uuid4())

        mock_redis = MagicMock()
        mock_redis.get.return_value = None
        mock_redis_func.return_value = mock_redis

        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        request = SyncRequest.model_validate(DETAILED_STAGES_PAYLOAD)

        handle_sleep_data(db, request, user_id)

        # Each call = one Redis state save. The payload has two reporting devices
        # (a watch and the phone's in_bed), so two keys, each written exactly once.
        # Before the fix it was called once per stage (9 times for this payload).
        set_calls = mock_redis.set.call_args_list
        keys = [call[0][0] for call in set_calls]
        assert len(keys) == len(set(keys)), (
            f"A Redis key was written more than once per batch: {keys}. "
            "Intermediate saves expose partial state to finalize_stale_sleeps."
        )

        states = _saved_states_by_device(mock_redis)
        assert set(states) == {"Watch7,1", "iPhone15,2"}

        # The watch's single saved state carries every one of its stages, so no
        # stage was lost to an intermediate save.
        assert len(states["Watch7,1"].stages) == 8
        assert [s.stage for s in states["iPhone15,2"].stages] == [SleepStageType.IN_BED]


class TestHistoricalBulkUploadMerging:
    """Regression tests: consecutive payloads for the same night must produce
    a single merged DB record rather than one record per payload.

    Root cause: Apple sends one night's sleep as many small consecutive payloads
    (each ending where the next begins).  When uploaded hours after recording the
    synchronous stale-check fires on every payload (now - end_time >> 2 h),
    immediately finalizing each payload as its own separate session.

    The fix: finish_sleep() queries for an adjacent existing record and merges
    instead of always inserting.  Combined with the per-user Redis lock that
    serializes concurrent tasks, this guarantees one DB record per night
    regardless of how many payloads Apple sends.
    """

    @patch("app.services.sdk.sleep_service.celery_app")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_second_payload_merges_with_adjacent_db_record(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        """When payload B arrives after payload A has already been finalized to the
        DB, finish_sleep should find the adjacent record, delete it and create a
        new merged record covering both sessions.

        Payload A: 23:00–01:00 (light + deep)
        Payload B: 01:00–06:00 (rem + light), chains directly onto A
        """

        user_id = str(uuid4())

        payload_b = {
            "provider": "apple",
            "sdkVersion": "1.0.0",
            "syncTimestamp": "2026-03-23T08:00:01Z",
            "data": {
                "records": [],
                "workouts": [],
                "sleep": [
                    {
                        "id": "B003",
                        "stage": "rem",
                        "startDate": "2026-03-23T01:00:00Z",
                        "endDate": "2026-03-23T02:30:00Z",
                        "source": {"device_type": "watch", "device_model": "Watch7,9"},
                    },
                    {
                        "id": "B004",
                        "stage": "light",
                        "startDate": "2026-03-23T02:30:00Z",
                        "endDate": "2026-03-23T06:00:00Z",
                        "source": {"device_type": "watch", "device_model": "Watch7,9"},
                    },
                ],
            },
        }

        # Simulate the adjacent record that payload A already wrote to the DB
        mock_adjacent = MagicMock()
        mock_adjacent.id = uuid4()
        mock_adjacent.start_datetime = _dt("2026-03-22T23:00:00Z")
        mock_adjacent.end_datetime = _dt("2026-03-23T01:00:00Z")
        mock_adjacent.sleep_detail = MagicMock()
        mock_adjacent.sleep_detail.sleep_stages = [
            {"stage": "light", "start_time": "2026-03-22T23:00:00+00:00", "end_time": "2026-03-22T23:45:00+00:00"},
            {"stage": "deep", "start_time": "2026-03-22T23:45:00+00:00", "end_time": "2026-03-23T01:00:00+00:00"},
        ]

        mock_redis = MagicMock()
        mock_redis.get.return_value = None  # No active Redis state for this user
        mock_redis_func.return_value = mock_redis

        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_event_service.create.return_value = mock_record
        # First call to find_adjacent returns the payload-A record; second call (if any) returns None
        mock_event_service.find_adjacent_sleep_record.return_value = mock_adjacent

        handle_sleep_data(db, SyncRequest.model_validate(payload_b), user_id)

        # find_adjacent_sleep_record must have been called to look for a matching record
        mock_event_service.find_adjacent_sleep_record.assert_called_once()

        # The old record must be deleted before the merged one is created
        mock_event_service.delete.assert_called_once_with(db, mock_adjacent.id)

        # A new (merged) record must be created
        mock_event_service.create.assert_called_once()
        created_record: EventRecordCreate = mock_event_service.create.call_args[0][1]

        # Merged window covers both A and B
        assert created_record.start_datetime <= _dt("2026-03-22T23:00:00Z")
        assert created_record.end_datetime >= _dt("2026-03-23T06:00:00Z")

        # Detail must contain stages from both payloads
        mock_event_service.create_detail.assert_called_once()
        created_detail: EventRecordDetailCreate = mock_event_service.create_detail.call_args[0][1]
        assert created_detail.sleep_stages is not None
        stage_types = {s.stage for s in created_detail.sleep_stages}
        assert SleepStageType.LIGHT in stage_types
        assert SleepStageType.DEEP in stage_types
        assert SleepStageType.REM in stage_types


class TestProviderSleepScore:
    """Samsung sends SleepType.SLEEP_SCORE as a `sleepScore` value on every sleep entry."""

    # Shaped like SamsungHealthManager.convertSleep output (UnifiedSleep.toMap)
    SAMSUNG_SOURCE = {
        "appId": "com.sec.android.app.shealth",
        "deviceId": "samsung-watch-1",
        "deviceName": "Galaxy Watch7",
        "deviceManufacturer": "Samsung",
        "deviceModel": "SM-L315F",
        "deviceType": "watch",
        "recordingMethod": None,
    }
    SAMSUNG_PAYLOAD = {
        "provider": "samsung",
        "sdkVersion": "1.0.0",
        "syncTimestamp": "2026-03-23T08:00:01Z",
        "data": {
            "records": [],
            "workouts": [],
            "sleep": [
                {
                    "id": "S1-s0-0",
                    "parentId": "S1",
                    "stage": "light",
                    "startDate": "2026-03-22T23:00:00Z",
                    "endDate": "2026-03-23T01:00:00Z",
                    "zoneOffset": "+01:00",
                    "source": SAMSUNG_SOURCE,
                    "values": [{"type": "sleepScore", "value": 82, "unit": "score"}],
                    "metadata": None,
                },
                {
                    "id": "S1-s0-1",
                    "parentId": "S1",
                    "stage": "deep",
                    "startDate": "2026-03-23T01:00:00Z",
                    "endDate": "2026-03-23T06:00:00Z",
                    "zoneOffset": "+01:00",
                    "source": SAMSUNG_SOURCE,
                    "values": [{"type": "sleepScore", "value": 82, "unit": "score"}],
                    "metadata": None,
                },
            ],
        },
    }

    @staticmethod
    def _state(provider: str, sleep_score: float | None) -> SleepState:
        return SleepState(
            uuid=str(uuid4()),
            source_name="Galaxy Watch",
            provider=provider,
            zone_offset="+01:00",
            start_time=_dt("2026-03-22T23:00:00Z"),
            end_time=_dt("2026-03-23T06:00:00Z"),
            last_start_timestamp=_dt("2026-03-23T01:00:00Z"),
            last_end_timestamp=_dt("2026-03-23T06:00:00Z"),
            sleep_score=sleep_score,
            stages=[
                SleepStateStage(
                    stage=SleepStageType.LIGHT,
                    start_time=_dt("2026-03-22T23:00:00Z"),
                    end_time=_dt("2026-03-23T06:00:00Z"),
                ),
            ],
        )

    @patch("app.services.sdk.sleep_service.celery_app")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_sleep_score_value_is_kept_in_state(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        mock_redis = MagicMock()
        mock_redis.get.return_value = None
        mock_redis_func.return_value = mock_redis
        mock_event_service.find_adjacent_sleep_record.return_value = None

        with patch("app.services.sdk.sleep_service.finish_sleep") as mock_finish:
            handle_sleep_data(db, SyncRequest.model_validate(self.SAMSUNG_PAYLOAD), user_id=str(uuid4()))

        state = SleepState.model_validate_json(mock_redis.set.call_args_list[-1][0][1])
        assert state.sleep_score == 82
        finished_state: SleepState = mock_finish.call_args[0][2]
        assert finished_state.sleep_score == 82

    @patch("app.services.sdk.sleep_service.celery_app")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_sleep_score_is_not_attached_to_other_provider_state(
        self,
        mock_redis_func: MagicMock,
        mock_event_service: MagicMock,
        mock_finalize: MagicMock,
        db: Session,
    ) -> None:
        mock_redis = MagicMock()
        mock_redis.get.return_value = self._state("apple", None).model_dump_json()
        mock_redis_func.return_value = mock_redis
        mock_event_service.find_adjacent_sleep_record.return_value = None

        with patch("app.services.sdk.sleep_service.finish_sleep") as mock_finish:
            handle_sleep_data(db, SyncRequest.model_validate(self.SAMSUNG_PAYLOAD), user_id=str(uuid4()))

        finished_state: SleepState = mock_finish.call_args[0][2]
        assert finished_state.provider == "apple"
        assert finished_state.sleep_score is None

    @patch("app.services.sdk.sleep_service.health_score_service")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.delete_sleep_state")
    def test_finish_sleep_saves_provider_sleep_score(
        self,
        mock_delete_state: MagicMock,
        mock_event_service: MagicMock,
        mock_score_service: MagicMock,
        db: Session,
    ) -> None:
        user_id = str(uuid4())
        mock_record = MagicMock()
        mock_record.id = uuid4()
        mock_record.data_source_id = uuid4()
        mock_event_service.create.return_value = mock_record
        mock_event_service.find_adjacent_sleep_record.return_value = None

        finish_sleep(db, user_id, self._state("samsung", 82))

        mock_score_service.bulk_create.assert_called_once()
        [score] = mock_score_service.bulk_create.call_args[0][1]
        assert score.provider == ProviderName.SAMSUNG
        assert score.category == HealthScoreCategory.SLEEP
        assert score.value == 82
        assert score.event_record_id == mock_record.id
        assert score.data_source_id == mock_record.data_source_id
        assert score.recorded_at == _dt("2026-03-22T23:00:00Z")
        assert score.zone_offset == "+01:00"

    @patch("app.services.sdk.sleep_service.health_score_service")
    @patch("app.services.sdk.sleep_service.event_record_service")
    @patch("app.services.sdk.sleep_service.delete_sleep_state")
    def test_finish_sleep_without_score_saves_none(
        self,
        mock_delete_state: MagicMock,
        mock_event_service: MagicMock,
        mock_score_service: MagicMock,
        db: Session,
    ) -> None:
        mock_event_service.create.return_value = MagicMock(id=uuid4())
        mock_event_service.find_adjacent_sleep_record.return_value = None

        finish_sleep(db, str(uuid4()), self._state("apple", None))

        mock_score_service.bulk_create.assert_not_called()

    @patch("app.services.sdk.sleep_service.celery_app")
    def test_samsung_sleep_score_is_persisted(self, mock_finalize: MagicMock, db: Session) -> None:
        """End to end against the DB: a historical Samsung night lands as a session with its sleep score."""
        user = UserFactory()

        handle_sleep_data(db, SyncRequest.model_validate(self.SAMSUNG_PAYLOAD), str(user.id))

        scores = db.query(HealthScore).filter(HealthScore.user_id == user.id).all()
        samsung_scores = [s for s in scores if s.provider == ProviderName.SAMSUNG]
        assert len(samsung_scores) == 1
        score = samsung_scores[0]
        assert score.category == HealthScoreCategory.SLEEP
        assert score.value == 82
        assert score.zone_offset == "+01:00"
        session = db.get(EventRecord, score.event_record_id)
        assert session is not None
        assert session.category == "sleep"


class TestLiveNightKeepsItsAccount:
    """The night still in progress at upload time is finalised later, outside the upload.

    Historical nights are finalised inside the upload task, which binds the account the
    batch arrived through. The most recent night is not stale yet, so it waits in Redis
    and is finalised by the stale-sleep sweep, which runs in no account scope. It must
    still land on the data source of the account it arrived through.
    """

    def _payload(self, start: datetime, end: datetime) -> dict:
        return {
            "provider": "apple",
            "sdkVersion": "0.5.0",
            "syncTimestamp": end.isoformat(),
            "data": {
                "records": [],
                "workouts": [],
                "sleep": [
                    {
                        "id": "live-0001",
                        "stage": "asleepCore",
                        "startDate": start.isoformat(),
                        "endDate": end.isoformat(),
                        "source": {"name": "Apple Watch", "device_model": "Watch7,12"},
                    }
                ],
            },
        }

    @patch("app.services.sdk.sleep_service.celery_app")
    def test_sweep_files_the_night_under_the_upload_account(self, mock_finalize: MagicMock, db: Session) -> None:
        user = UserFactory()
        connection = UserConnectionFactory(user=user, provider="apple")
        end = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=30)
        start = end - timedelta(hours=7)

        with active_connection(connection.id):
            handle_sleep_data(db, SyncRequest.model_validate(self._payload(start, end)), str(user.id))

        # Still live: nothing written yet.
        assert db.query(EventRecord).filter(EventRecord.category == "sleep").count() == 0

        # What finalize_stale_sleeps does once the gap has passed, in no account scope.
        state = load_sleep_state(str(user.id), session_scope("apple", None, "Apple Watch", "Watch7,12", connection.id))
        assert state is not None
        finish_sleep(db, str(user.id), state)

        night = (
            db.query(EventRecord, DataSource)
            .join(DataSource, EventRecord.data_source_id == DataSource.id)
            .filter(DataSource.user_id == user.id, EventRecord.category == "sleep")
            .one()
        )
        assert night[1].user_connection_id == connection.id


def _stage(stage: SleepStageType, start: str, end: str) -> SleepStateStage:
    return SleepStateStage(stage=stage, start_time=_dt(start), end_time=_dt(end))


class TestFinishSleepUnreportedStages:
    """Phases a source did not measure are saved as None; measured zeros stay 0."""

    @staticmethod
    def _finish(db: Session, stages: list[SleepStateStage]) -> EventRecordDetailCreate:
        with (
            patch("app.services.sdk.sleep_service.event_record_service") as mock_event_service,
            patch("app.services.sdk.sleep_service.delete_sleep_state"),
        ):
            mock_event_service.create.return_value = MagicMock(id=uuid4())
            mock_event_service.find_adjacent_sleep_record.return_value = None
            state = SleepState(
                uuid=str(uuid4()),
                source_name="iPhone",
                provider="apple",
                start_time=stages[0].start_time,
                end_time=stages[-1].end_time,
                last_start_timestamp=stages[-1].start_time,
                last_end_timestamp=stages[-1].end_time,
                stages=stages,
            )
            finish_sleep(db, str(uuid4()), state)
            return mock_event_service.create_detail.call_args[0][1]

    def test_only_in_bed_leaves_all_stages_none(self, db: Session) -> None:
        detail = self._finish(db, [_stage(SleepStageType.IN_BED, "2026-03-15T23:00:00Z", "2026-03-16T07:00:00Z")])

        assert detail.sleep_total_duration_minutes == 480
        assert detail.sleep_deep_minutes is None
        assert detail.sleep_light_minutes is None
        assert detail.sleep_rem_minutes is None
        assert detail.sleep_awake_minutes is None

    def test_sleeping_and_awake_keep_awake_minutes(self, db: Session) -> None:
        detail = self._finish(
            db,
            [
                _stage(SleepStageType.SLEEPING, "2026-03-15T23:00:00Z", "2026-03-16T02:00:00Z"),
                _stage(SleepStageType.AWAKE, "2026-03-16T02:00:00Z", "2026-03-16T02:20:00Z"),
                _stage(SleepStageType.SLEEPING, "2026-03-16T02:20:00Z", "2026-03-16T06:00:00Z"),
            ],
        )

        assert detail.sleep_awake_minutes == 20
        assert detail.sleep_deep_minutes is None
        assert detail.sleep_light_minutes is None
        assert detail.sleep_rem_minutes is None

    def test_detailed_stages_without_rem_or_awake_report_zero(self, db: Session) -> None:
        detail = self._finish(
            db,
            [
                _stage(SleepStageType.LIGHT, "2026-03-15T23:00:00Z", "2026-03-16T01:00:00Z"),
                _stage(SleepStageType.DEEP, "2026-03-16T01:00:00Z", "2026-03-16T02:00:00Z"),
            ],
        )

        assert detail.sleep_light_minutes == 120
        assert detail.sleep_deep_minutes == 60
        assert detail.sleep_rem_minutes == 0
        assert detail.sleep_awake_minutes == 0


class TestReadyToFinish:
    """A session closes after the end gap, and one with Apple Watch sleep also once its writer's uploads stop."""

    NOW = _dt("2026-04-18T09:00:00Z")
    WATCH = {"appId": "com.apple.health.FA11388E", "deviceType": "watch", "deviceModel": "Watch7,1"}
    IPHONE = {"appId": "com.apple.health.81F2A6D0", "deviceType": "phone", "deviceModel": "iPhone15,2"}
    OURA = {"appId": "com.ouraring.oura", "deviceType": "phone", "deviceModel": "iPhone15,2"}

    def _state(
        self, ended_ago: int, received_ago: int | None, watch_sleep: bool = True, now: datetime = NOW
    ) -> SleepState:
        end = now - timedelta(minutes=ended_ago)
        return SleepState(
            uuid=str(uuid4()),
            source_name="Apple Watch",
            source_app_id=self.WATCH["appId"],
            provider="apple",
            start_time=end - timedelta(hours=7),
            end_time=end,
            last_start_timestamp=end - timedelta(minutes=10),
            last_end_timestamp=end,
            last_received_at=None if received_ago is None else now - timedelta(minutes=received_ago),
            has_apple_watch_sleep=watch_sleep,
        )

    def _payload(self, samples: list[tuple[str, str, str, dict]]) -> SyncRequest:
        """One upload of (stage, start, end, source) samples."""
        return SyncRequest.model_validate(
            {
                "provider": "apple",
                "sdkVersion": "0.15.0",
                "syncTimestamp": "2026-04-18T08:00:00Z",
                "data": {
                    "sleep": [
                        {"id": str(uuid4()), "stage": stage, "startDate": start, "endDate": end, "source": source}
                        for stage, start, end, source in samples
                    ]
                },
            }
        )

    def _upload(self, mock_redis_func: MagicMock, samples: list[tuple[str, str, str, dict]]) -> dict[str, SleepState]:
        """Handle one upload and return the states it saved, by Redis key (one per session scope)."""
        mock_redis_func.return_value.get.return_value = None
        with patch("app.services.sdk.sleep_service.finish_sleep"), patch("app.services.sdk.sleep_service.celery_app"):
            handle_sleep_data(MagicMock(), self._payload(samples), str(uuid4()))
        return {
            c.args[0]: SleepState.model_validate_json(c.args[1])
            for c in mock_redis_func.return_value.set.call_args_list
        }

    def test_any_session_closes_after_the_end_gap(self) -> None:
        assert is_ready_to_finish(self._state(ended_ago=120, received_ago=0, watch_sleep=False), self.NOW)

    def test_an_apple_watch_session_closes_after_a_quiet_period(self) -> None:
        assert is_ready_to_finish(self._state(ended_ago=40, received_ago=15), self.NOW)

    def test_an_apple_watch_session_stays_open_while_uploads_arrive(self) -> None:
        assert not is_ready_to_finish(self._state(ended_ago=40, received_ago=5), self.NOW)

    def test_a_session_without_apple_watch_sleep_waits_for_the_end_gap(self) -> None:
        assert not is_ready_to_finish(self._state(ended_ago=40, received_ago=30, watch_sleep=False), self.NOW)

    def test_a_state_without_an_upload_time_waits_for_the_end_gap(self) -> None:
        assert not is_ready_to_finish(self._state(ended_ago=40, received_ago=None), self.NOW)

    @patch("app.services.sdk.sleep_service.get_redis_client")
    def test_the_iphone_in_bed_joins_the_watch_night_and_other_apps_stay_apart(
        self, mock_redis_func: MagicMock
    ) -> None:
        """Fork scope, upstream grouping (#1876): Apple's own writers share one session; Oura has its own."""
        saved = self._upload(
            mock_redis_func,
            [
                ("inBed", "2026-04-17T23:00:00Z", "2026-04-18T07:00:00Z", self.IPHONE),
                ("asleepCore", "2026-04-17T23:10:00Z", "2026-04-18T03:00:00Z", self.WATCH),
                ("asleepDeep", "2026-04-18T03:00:00Z", "2026-04-18T04:00:00Z", self.WATCH),
                ("asleepCore", "2026-04-17T23:20:00Z", "2026-04-18T06:30:00Z", self.OURA),
            ],
        )

        assert len(saved) == 2
        apple = next(state for state in saved.values() if state.source_app_id != self.OURA["appId"])
        oura = next(state for state in saved.values() if state.source_app_id == self.OURA["appId"])
        assert {stage.stage for stage in apple.stages} >= {SleepStageType.IN_BED, SleepStageType.DEEP}
        assert apple.has_apple_watch_sleep
        assert apple.last_received_at is not None
        assert not oura.has_apple_watch_sleep


# ---------------------------------------------------------------------------
# Upstream #1904: a split upload that starts with awake keeps that awakening.
# Ported onto the fork's per-stream sessions (session_scope).
# ---------------------------------------------------------------------------


def _sleep_sessions(db: Session, user: User) -> list[EventRecord]:
    return (
        db.query(EventRecord)
        .join(DataSource, EventRecord.data_source_id == DataSource.id)
        .filter(DataSource.user_id == user.id, EventRecord.category == "sleep")
        .all()
    )


def _stages(*stages: tuple[str, str, str]) -> list[SleepStateStage]:
    return [
        SleepStateStage(stage=SleepStageType(stage), start_time=_dt(start), end_time=_dt(end))
        for stage, start, end in stages
    ]


def _sleep_request(*samples: tuple[str, str, str, str]) -> SyncRequest:
    source = {"name": "Apple Watch", "device_type": "watch", "device_model": "Watch7,1"}
    return SyncRequest.model_validate(
        {
            "provider": "apple",
            "sdkVersion": "1.0.0",
            "syncTimestamp": "2026-03-23T09:00:00Z",
            "data": {
                "records": [],
                "workouts": [],
                "sleep": [
                    {"id": sample_id, "stage": stage, "startDate": start, "endDate": end, "source": source}
                    for sample_id, stage, start, end in samples
                ],
            },
        }
    )


class TestDropLeadingAwake:
    def test_awake_before_first_sleep_stage_is_dropped(self) -> None:
        stages = _stages(
            ("light", "2026-03-23T03:40:00Z", "2026-03-23T05:00:00Z"),
            ("awake", "2026-03-23T03:00:00Z", "2026-03-23T03:40:00Z"),
        )
        assert [s.stage for s in _drop_leading_awake(stages)] == [SleepStageType.LIGHT]

    def test_awake_kept_when_the_stored_night_starts_at_it(self) -> None:
        stages = _stages(
            ("awake", "2026-03-22T23:00:00Z", "2026-03-22T23:30:00Z"),
            ("light", "2026-03-22T23:30:00Z", "2026-03-23T03:00:00Z"),
        )
        assert _drop_leading_awake(stages, protect_from=_dt("2026-03-22T23:00:00Z")) == stages


class TestHasSleepStage:
    @pytest.mark.parametrize(("stage", "expected"), [("light", True), ("in_bed", True), ("awake", False)])
    def test_state_saved_without_the_flag_derives_it_from_its_stages(self, stage: str, expected: bool) -> None:
        saved = {
            "uuid": "s1",
            "start_time": "2026-03-23T03:00:00Z",
            "end_time": "2026-03-23T03:40:00Z",
            "last_start_timestamp": "2026-03-23T03:00:00Z",
            "last_end_timestamp": "2026-03-23T03:40:00Z",
            "stages": [{"stage": stage, "start_time": "2026-03-23T03:00:00Z", "end_time": "2026-03-23T03:40:00Z"}],
        }
        assert SleepState.model_validate(saved).has_sleep_stage is expected

    def test_first_sleep_stage_sets_the_flag(self, db: Session) -> None:
        user_id = str(uuid4())
        state = _create_new_sleep_state(_dt("2026-03-23T03:00:00Z"), _dt("2026-03-23T03:40:00Z"), provider="apple")
        state = _apply_transition(
            db, user_id, state, SleepPhase.AWAKE, _dt("2026-03-23T03:00:00Z"), _dt("2026-03-23T03:40:00Z"), "apple"
        )
        assert state.has_sleep_stage is False
        state = _apply_transition(
            db,
            user_id,
            state,
            SleepPhase.ASLEEP_LIGHT,
            _dt("2026-03-23T03:40:00Z"),
            _dt("2026-03-23T05:00:00Z"),
            "apple",
        )
        assert state.has_sleep_stage is True


@pytest.fixture
def _no_celery() -> Generator[None]:
    with patch("app.services.sdk.sleep_service.celery_app"):
        yield


class TestSplitNightStartingWithAwake:
    NIGHT_START = (
        ("N1", "light", "2026-03-22T23:00:00Z", "2026-03-23T02:00:00Z"),
        ("N2", "deep", "2026-03-23T02:00:00Z", "2026-03-23T03:00:00Z"),
    )
    # The second upload of the night starts at 03:00 with 40 minutes of awake.
    REST_OF_NIGHT = (
        ("N3", "awake", "2026-03-23T03:00:00Z", "2026-03-23T03:40:00Z"),
        ("N4", "light", "2026-03-23T03:40:00Z", "2026-03-23T05:00:00Z"),
        ("N5", "rem", "2026-03-23T05:00:00Z", "2026-03-23T07:00:00Z"),
    )

    @pytest.mark.usefixtures("_no_celery")
    def test_split_night_stores_one_session_with_its_awakening(self, db: Session) -> None:
        """Two historical uploads of one night land as one session that keeps the awake gap."""
        user = UserFactory()

        handle_sleep_data(db, _sleep_request(*self.NIGHT_START), str(user.id))
        handle_sleep_data(db, _sleep_request(*self.REST_OF_NIGHT), str(user.id))

        [session] = _sleep_sessions(db, user)
        assert session.start_datetime == _dt("2026-03-22T23:00:00Z")
        assert session.end_datetime == _dt("2026-03-23T07:00:00Z")
        assert session.sleep_detail is not None
        assert session.sleep_detail.sleep_awake_minutes == 40
        # light 3h + deep 1h (first upload) + light 1h20 + rem 2h (second upload)
        assert session.sleep_detail.sleep_total_duration_minutes == 440

    @pytest.mark.usefixtures("_no_celery")
    def test_awake_only_upload_stores_nothing_yet(self, db: Session) -> None:
        """Awake alone opens a session but is not a night until a sleep stage follows."""
        user = UserFactory()

        handle_sleep_data(
            db, _sleep_request(("A1", "awake", "2026-03-23T03:00:00Z", "2026-03-23T03:40:00Z")), str(user.id)
        )

        assert _sleep_sessions(db, user) == []
