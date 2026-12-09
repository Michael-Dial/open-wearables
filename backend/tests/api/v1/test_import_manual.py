"""Reference instruments with no provider are written into OW by hand.

A PSG export, a Kubios analysis of a chest strap, an EEG headband's file: the
validation hub scores nights against these, and OW stays the only measurement store
only if they land here, beside the devices they score, under the same attribution.
What these pin down is that attribution (a `manual` connection classified
`reference`, one data source per instrument), that the instrument's stage alphabet
is stored as it was said, and that sending the same night twice stores it once.
"""

import json
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import (
    DataSource,
    DataTypeCoverage,
    Device,
    DeviceHistory,
    DeviceLinkProposal,
    EventRecord,
    SeriesSample,
    SeriesTypeDefinition,
    User,
)
from app.schemas.enums import ProviderName, SeriesType, get_series_type_id
from app.services.provider_settings_service import listed_providers
from app.services.providers.factory import ProviderFactory
from tests.factories import DataPointSeriesFactory, DataSourceFactory, UserConnectionFactory

NIGHT = datetime(2026, 10, 5, 22, 0, tzinfo=timezone.utc)
SLEEP_WINDOW = {"start_date": "2026-10-05T00:00:00Z", "end_date": "2026-10-07T00:00:00Z"}
PSG = "PSG - Compumedics Grael"
KUBIOS = "Polar H10 via Kubios"


def _iso(minutes: int) -> str:
    return (NIGHT + timedelta(minutes=minutes)).isoformat()


def _stage(label: str, start_minute: int, end_minute: int) -> dict:
    return {"stage": label, "start_time": _iso(start_minute), "end_time": _iso(end_minute)}


# Eight hours in OW's own words: 30 awake, 240 light, 120 deep, 90 rem.
OUR_WORDS = [
    _stage("awake", 0, 30),
    _stage("light", 30, 150),
    _stage("deep", 150, 270),
    _stage("rem", 270, 360),
    _stage("light", 360, 480),
]
# The same night as a PSG scorer states it.
PSG_WORDS = [
    _stage("W", 0, 30),
    _stage("N2", 30, 150),
    _stage("N3", 150, 270),
    _stage("R", 270, 360),
    _stage("N2", 360, 480),
]


def _import_sleep(client: TestClient, user: User, headers: dict[str, str], **body: object) -> dict:
    payload = {"device_label": PSG, "stages": OUR_WORDS, **body}
    response = client.post(f"/api/v1/users/{user.id}/import/manual/sleep-stages", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _sleep_sessions(client: TestClient, user: User, headers: dict[str, str]) -> list[dict]:
    response = client.get(
        f"/api/v1/users/{user.id}/events/sleep", headers=headers, params={**SLEEP_WINDOW, "include": "stages"}
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _connections(client: TestClient, user: User, headers: dict[str, str]) -> list[dict]:
    response = client.get(f"/api/v1/users/{user.id}/connections", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


class TestSleepStages:
    def test_a_night_lands_on_a_reference_connection_and_reads_back_with_its_stages(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_sleep(client, user, api_key_header)

        [connection] = _connections(client, user, api_key_header)
        assert (connection["provider"], connection["account_type"]) == ("manual", "reference")
        assert connection["id"] == result["connection_id"]

        [session] = _sleep_sessions(client, user, api_key_header)
        assert session["id"] == result["record_id"]
        assert session["source"]["provider"] == "manual"
        assert session["source"]["device"] == PSG
        assert session["source"]["data_source_id"] == result["data_source_id"]
        assert session["source"]["user_connection_id"] == result["connection_id"]
        assert [s["stage"] for s in session["sleep_stage_intervals"]] == ["awake", "light", "deep", "rem", "light"]
        assert session["start_time"].startswith("2026-10-05T22:00:00")
        assert session["end_time"].startswith("2026-10-06T06:00:00")
        # In OW's words, so the totals are scored.
        assert result["totals_scored"] is True
        assert session["sleep_duration_seconds"] == 450 * 60
        assert session["time_in_bed_seconds"] == 480 * 60
        assert session["efficiency_percent"] == 93.75

    def test_a_foreign_alphabet_is_kept_verbatim_and_never_folded(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_sleep(client, user, api_key_header, stages=PSG_WORDS)

        [session] = _sleep_sessions(client, user, api_key_header)
        intervals = session["sleep_stage_intervals"]
        assert [s["vendor_stage"] for s in intervals] == ["W", "N2", "N3", "R", "N2"]
        # Not light/deep: the fold is the consumer's rule, and the store does not guess.
        assert {s["stage"] for s in intervals} == {"unknown"}
        # Null is not zero: no total is derived from a fold this store did not make.
        assert result["totals_scored"] is False
        assert session["sleep_duration_seconds"] is None
        assert session["efficiency_percent"] is None
        assert session["time_in_bed_seconds"] == 480 * 60

    def test_our_own_words_pass_through_untouched_in_any_case(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        _import_sleep(client, user, api_key_header, stages=[_stage("Deep", 0, 60), _stage("REM", 60, 120)])

        [session] = _sleep_sessions(client, user, api_key_header)
        assert [(s["stage"], s["vendor_stage"]) for s in session["sleep_stage_intervals"]] == [
            ("deep", "Deep"),
            ("rem", "REM"),
        ]

    def test_reimporting_the_same_night_replaces_it_rather_than_storing_it_twice(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        first = _import_sleep(client, user, api_key_header)
        rescored = [*OUR_WORDS[:4], _stage("rem", 360, 480)]
        second = _import_sleep(client, user, api_key_header, stages=rescored)

        assert (first["replaced"], second["replaced"]) == (False, True)
        assert second["record_id"] == first["record_id"]
        assert second["external_id"] == first["external_id"]
        [session] = _sleep_sessions(client, user, api_key_header)
        assert [s["stage"] for s in session["sleep_stage_intervals"]][-1] == "rem"
        assert len(_connections(client, user, api_key_header)) == 1

    def test_an_importer_may_name_its_own_id_for_the_night(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        first = _import_sleep(client, user, api_key_header, external_id="psg-night-17")
        second = _import_sleep(client, user, api_key_header, external_id="psg-night-17", sleep_end=_iso(500))

        assert second["record_id"] == first["record_id"]
        assert second["replaced"] is True
        [session] = _sleep_sessions(client, user, api_key_header)
        assert session["end_time"].startswith("2026-10-06T06:20:00")

    def test_two_instruments_scoring_one_night_are_two_records(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        psg = _import_sleep(client, user, api_key_header, device_label=PSG, stages=PSG_WORDS)
        kubios = _import_sleep(client, user, api_key_header, device_label=KUBIOS)

        assert psg["connection_id"] == kubios["connection_id"]
        assert psg["data_source_id"] != kubios["data_source_id"]
        sessions = _sleep_sessions(client, user, api_key_header)
        assert sorted(s["source"]["device"] for s in sessions) == sorted([PSG, KUBIOS])

    def test_a_record_window_may_be_wider_than_its_stages(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        _import_sleep(client, user, api_key_header, sleep_start=_iso(-15), sleep_end=_iso(495), zone_offset="-04:00")

        [session] = _sleep_sessions(client, user, api_key_header)
        assert session["start_time"].startswith("2026-10-05T21:45:00")
        assert session["time_in_bed_seconds"] == 510 * 60
        assert session["zone_offset"] == "-04:00"

    def test_an_existing_manual_connection_is_reused_and_its_classification_kept(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        existing = UserConnectionFactory(user=user, provider="manual", account_type="validation", access_token=None)
        db.commit()

        result = _import_sleep(client, user, api_key_header)

        assert result["connection_id"] == str(existing.id)
        [connection] = _connections(client, user, api_key_header)
        assert connection["account_type"] == "validation"

    def test_a_named_connection_must_be_this_users_manual_one(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        garmin = UserConnectionFactory(user=user, provider="garmin")
        stranger = UserConnectionFactory(provider="manual", access_token=None)
        db.commit()

        for connection_id in (garmin.id, stranger.id, uuid4()):
            response = client.post(
                f"/api/v1/users/{user.id}/import/manual/sleep-stages",
                headers=api_key_header,
                json={"connection_id": str(connection_id), "device_label": PSG, "stages": OUR_WORDS},
            )
            assert response.status_code == 404, response.text
        assert _sleep_sessions(client, user, api_key_header) == []

    def test_an_inconsistent_body_is_refused(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        bad = [
            {"device_label": PSG, "stages": [_stage("deep", 60, 30)]},
            {"device_label": PSG, "stages": []},
            {"device_label": PSG, "stages": OUR_WORDS, "sleep_start": _iso(100), "sleep_end": _iso(50)},
            {"device_label": "", "stages": OUR_WORDS},
            {
                "device_label": PSG,
                "stages": [{"stage": "deep", "start_time": "2026-10-05T22:00:00", "end_time": _iso(5)}],
            },
        ]
        for body in bad:
            response = client.post(
                f"/api/v1/users/{user.id}/import/manual/sleep-stages", headers=api_key_header, json=body
            )
            assert response.status_code == 422, body
        assert _sleep_sessions(client, user, api_key_header) == []

    def test_totals_an_instrument_stated_are_stored_as_stated_with_no_timeline(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_sleep(
            client,
            user,
            api_key_header,
            stages=[],
            totals={"total_sleep_minutes": 420, "deep_minutes": 90, "rem_minutes": 100},
            sleep_start=_iso(0),
            sleep_end=_iso(480),
        )

        assert (result["totals_scored"], result["totals_source"], result["stage_count"]) == (True, "stated", 0)
        [session] = _sleep_sessions(client, user, api_key_header)
        assert session["sleep_duration_seconds"] == 420 * 60
        assert session["time_in_bed_seconds"] == 480 * 60
        assert session["efficiency_percent"] == 87.5
        # A total says how much and never when: no hypnogram is made up from it.
        assert not session["sleep_stage_intervals"]
        assert session["stages"]["deep_minutes"] == 90
        assert session["stages"]["rem_minutes"] == 100
        # Not stated is not zero.
        assert session["stages"]["light_minutes"] is None
        assert session["stages"]["awake_minutes"] is None

    def test_stated_totals_are_refused_when_they_do_not_fit_the_night(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        window = {"sleep_start": _iso(0), "sleep_end": _iso(480)}
        bad = [
            # Both, or neither.
            {"device_label": PSG, "stages": OUR_WORDS, "totals": {"total_sleep_minutes": 400}, **window},
            {"device_label": PSG, **window},
            # Totals need the window they were stated over.
            {"device_label": PSG, "totals": {"total_sleep_minutes": 400}},
            {"device_label": PSG, "totals": {"total_sleep_minutes": 400}, "sleep_start": _iso(0)},
            # More sleep than night, or more stage than sleep.
            {"device_label": PSG, "totals": {"total_sleep_minutes": 481}, **window},
            {
                "device_label": PSG,
                "totals": {"total_sleep_minutes": 300, "deep_minutes": 200, "rem_minutes": 102},
                **window,
            },
            {"device_label": PSG, "totals": {"total_sleep_minutes": -1}, **window},
        ]
        for body in bad:
            response = client.post(
                f"/api/v1/users/{user.id}/import/manual/sleep-stages", headers=api_key_header, json=body
            )
            assert response.status_code == 422, body
        assert _sleep_sessions(client, user, api_key_header) == []

    def test_a_provenance_tag_is_stored_on_the_record_and_follows_a_replacement(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        first = _import_sleep(client, user, api_key_header, external_id="night-1", provenance="history-a")
        record = db.get(EventRecord, UUID(first["record_id"]))
        assert record is not None
        assert record.provider_metadata == {"provenance": "history-a"}

        again = _import_sleep(
            client,
            user,
            api_key_header,
            external_id="night-1",
            provenance="history-b",
            stages=[],
            totals={"total_sleep_minutes": 400},
            sleep_start=_iso(0),
            sleep_end=_iso(480),
        )
        assert again["record_id"] == first["record_id"]
        db.expire_all()
        record = db.get(EventRecord, UUID(first["record_id"]))
        assert record is not None
        assert record.provider_metadata == {"provenance": "history-b", "totals": "stated"}

    def test_without_a_tag_nothing_is_stored(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_sleep(client, user, api_key_header)
        record = db.get(EventRecord, UUID(result["record_id"]))
        assert record is not None
        assert record.provider_metadata is None

    def test_a_provenance_tag_is_a_slug(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        for tag in ["", "Upper", "has space", "-leading", "x" * 65]:
            response = client.post(
                f"/api/v1/users/{user.id}/import/manual/sleep-stages",
                headers=api_key_header,
                json={"device_label": PSG, "stages": OUR_WORDS, "provenance": tag},
            )
            assert response.status_code == 422, tag

    def test_an_unknown_user_is_a_404(self, client: TestClient, db: Session, api_key_header: dict[str, str]) -> None:
        response = client.post(
            f"/api/v1/users/{uuid4()}/import/manual/sleep-stages",
            headers=api_key_header,
            json={"device_label": PSG, "stages": OUR_WORDS},
        )
        assert response.status_code == 404

    def test_the_import_needs_a_credential(self, client: TestClient, db: Session, user: User) -> None:
        response = client.post(
            f"/api/v1/users/{user.id}/import/manual/sleep-stages", json={"device_label": PSG, "stages": OUR_WORDS}
        )
        assert response.status_code == 401


def _samples(count: int, step_seconds: int = 1, first: float = 60.0) -> list[dict]:
    return [
        {"recorded_at": (NIGHT + timedelta(seconds=i * step_seconds)).isoformat(), "value": first + i}
        for i in range(count)
    ]


def _import_series(client: TestClient, user: User, headers: dict[str, str], **body: object) -> dict:
    payload = {"device_label": KUBIOS, "series_type": "heart_rate", "samples": _samples(5), **body}
    response = client.post(f"/api/v1/users/{user.id}/import/manual/series", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _timeseries(client: TestClient, user: User, headers: dict[str, str], types: str) -> list[dict]:
    response = client.get(
        f"/api/v1/users/{user.id}/timeseries",
        headers=headers,
        params={
            "types": types,
            "start_time": "2026-10-05T21:00:00Z",
            "end_time": "2026-10-06T07:00:00Z",
            "resolution": "raw",
            "limit": 1000,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


class TestSeries:
    def test_rows_read_back_from_timeseries_under_the_manual_feed(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_series(client, user, api_key_header)

        assert (result["received"], result["inserted"], result["updated"]) == (5, 5, 0)
        assert result["route"] == "manual.samples"
        rows = _timeseries(client, user, api_key_header, "heart_rate")
        assert [r["value"] for r in rows] == [60, 61, 62, 63, 64]
        assert {(r["route"], r["route_kind"], r["interval_seconds"]) for r in rows} == {
            ("manual.samples", "intraday", None)
        }
        assert {r["source"]["provider"] for r in rows} == {"manual"}
        assert {r["source"]["device"] for r in rows} == {KUBIOS}
        assert {r["source"]["data_source_id"] for r in rows} == {result["data_source_id"]}
        assert {r["source"]["user_connection_id"] for r in rows} == {result["connection_id"]}
        [connection] = _connections(client, user, api_key_header)
        assert (connection["provider"], connection["account_type"]) == ("manual", "reference")

    def test_a_declared_window_is_stored_on_every_row(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_series(
            client,
            user,
            api_key_header,
            series_type="heart_rate_variability_rmssd",
            samples=_samples(3, step_seconds=300, first=48.5),
            interval_seconds=300,
        )

        assert result["route"] == "manual.windows"
        rows = _timeseries(client, user, api_key_header, "heart_rate_variability_rmssd")
        assert [(r["value"], r["interval_seconds"], r["route_kind"]) for r in rows] == [
            (48.5, 300, "window"),
            (49.5, 300, "window"),
            (50.5, 300, "window"),
        ]

    def test_a_provenance_tag_is_stored_on_every_row_beside_the_window(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        _import_series(
            client,
            user,
            api_key_header,
            series_type="heart_rate_variability_rmssd",
            samples=_samples(2, step_seconds=300, first=48.5),
            interval_seconds=300,
            provenance="history-a",
        )
        _import_series(
            client, user, api_key_header, series_type="heart_rate", samples=_samples(2), provenance="history-a"
        )

        rows = db.query(SeriesSample).all()
        assert len(rows) == 4
        metadata = sorted((r.provider_metadata for r in rows), key=lambda m: len(m))
        assert (
            metadata == [{"provenance": "history-a"}] * 2 + [{"interval_seconds": 300, "provenance": "history-a"}] * 2
        )
        rmssd = _timeseries(client, user, api_key_header, "heart_rate_variability_rmssd")
        assert [r["interval_seconds"] for r in rmssd] == [300, 300]

    def test_a_nightly_figure_sent_under_the_label_reads_back_on_the_night(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        # A reference night's own figures (Kubios's RMSSD and mean HR over the whole recording)
        # go in as one sample each, inside the night, under the instrument's label; the sleep
        # summary averages same-source samples over the record, so they read back on it.
        _import_sleep(client, user, api_key_header, device_label=KUBIOS)
        midnight = [{"recorded_at": _iso(240), "value": 61.5}]
        _import_series(
            client,
            user,
            api_key_header,
            device_label=KUBIOS,
            series_type="heart_rate_variability_rmssd",
            samples=midnight,
        )
        _import_series(
            client,
            user,
            api_key_header,
            device_label=KUBIOS,
            series_type="heart_rate",
            samples=[{"recorded_at": _iso(240), "value": 52}],
        )

        response = client.get(f"/api/v1/users/{user.id}/summaries/sleep", headers=api_key_header, params=SLEEP_WINDOW)
        assert response.status_code == 200, response.text
        [night] = response.json()["data"]
        assert night["source"]["device"] == KUBIOS
        assert night["avg_hrv_rmssd_ms"] == 61.5
        assert night["avg_heart_rate_bpm"] == 52

    def test_sending_the_same_rows_twice_stores_them_once_and_a_correction_replaces(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        _import_series(client, user, api_key_header)
        again = _import_series(client, user, api_key_header)
        corrected = _samples(5)
        corrected[2]["value"] = 99
        fixed = _import_series(client, user, api_key_header, samples=corrected)

        assert (again["inserted"], again["updated"]) == (0, 5)
        assert (fixed["inserted"], fixed["updated"]) == (0, 5)
        rows = _timeseries(client, user, api_key_header, "heart_rate")
        assert [r["value"] for r in rows] == [60, 61, 99, 63, 64]

    def test_the_rows_are_in_the_bulk_export(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        _import_series(client, user, api_key_header)

        response = client.get(
            f"/api/v1/users/{user.id}/export/series",
            headers=api_key_header,
            params={"start_time": "2026-10-05T21:00:00Z", "end_time": "2026-10-06T07:00:00Z"},
        )
        assert response.status_code == 200, response.text
        exported = [json.loads(line) for line in response.text.splitlines()]
        assert [(r["source"]["provider"], r["route"]) for r in exported] == [("manual", "manual.samples")] * 5

    def test_each_sample_keeps_its_own_offset_unless_one_is_declared(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        local = [{"recorded_at": "2026-10-05T18:00:00-04:00", "value": 70}]
        _import_series(client, user, api_key_header, samples=local)
        _import_series(client, user, api_key_header, device_label="Other", samples=_samples(1), zone_offset="+02:00")

        rows = _timeseries(client, user, api_key_header, "heart_rate")
        assert sorted(r["zone_offset"] for r in rows) == ["+02:00", "-04:00"]

    def test_an_unknown_series_type_is_refused(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        response = client.post(
            f"/api/v1/users/{user.id}/import/manual/series",
            headers=api_key_header,
            json={"device_label": KUBIOS, "series_type": "not_a_series", "samples": _samples(1)},
        )
        assert response.status_code == 422
        assert _connections(client, user, api_key_header) == []


class TestManualAccounts:
    """A device the participant wears, recorded by a study's app, is not a reference.

    Its rows filed under the `reference` account would be scored as the criterion, which
    once written looks exactly like a reference night. So it gets a manual account of its
    own classification, every write to it names that account, and a write that names none
    still lands on the reference, or is refused when there is no single reference to land on.
    """

    def _ensure(
        self, client: TestClient, user: User, headers: dict[str, str], account_type: str, **body: object
    ) -> dict:
        response = client.put(
            f"/api/v1/users/{user.id}/import/manual/accounts/{account_type}", headers=headers, json=body or None
        )
        assert response.status_code == 200, response.text
        return response.json()

    def test_a_validation_account_is_its_own_and_found_again(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        reference = _import_series(client, user, api_key_header)["connection_id"]
        first = self._ensure(client, user, api_key_header, "validation")
        again = self._ensure(client, user, api_key_header, "validation", account_label="ignored")
        assert first["created"] is True
        assert again["created"] is False
        assert first["connection_id"] == again["connection_id"] != reference
        assert first["account_type"] == "validation"
        assert first["account_label"] == "Devices under test (manual import)"
        by_id = {c["id"]: c for c in _connections(client, user, api_key_header)}
        assert by_id[reference]["account_type"] == "reference"
        assert by_id[first["connection_id"]]["account_type"] == "validation"

    def test_rows_named_to_it_land_there_and_unnamed_rows_stay_on_the_reference(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        reference = _import_series(client, user, api_key_header)["connection_id"]
        device = self._ensure(client, user, api_key_header, "validation", account_label="Whoop 4.0")
        assert device["account_label"] == "Whoop 4.0"
        named = _import_series(
            client, user, api_key_header, device_label="WHOOP 4C0123456", connection_id=device["connection_id"]
        )
        assert named["connection_id"] == device["connection_id"]
        unnamed = _import_series(client, user, api_key_header, device_label="Polar H10 253AC921")
        assert unnamed["connection_id"] == reference

    def test_a_first_device_account_never_takes_an_unnamed_write(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        device = self._ensure(client, user, api_key_header, "validation")
        types = sorted(c["account_type"] for c in _connections(client, user, api_key_header))
        assert types == ["reference", "validation"]
        unnamed = _import_series(client, user, api_key_header)
        assert unnamed["connection_id"] != device["connection_id"]

    def test_the_reference_is_found_by_its_type(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        reference = _import_series(client, user, api_key_header)["connection_id"]
        found = self._ensure(client, user, api_key_header, "reference")
        assert found == {
            "connection_id": reference,
            "account_type": "reference",
            "account_label": found["account_label"],
            "created": False,
        }

    def test_an_unnamed_write_is_refused_when_no_single_reference_answers(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        # Two manual accounts a person classified, neither of them the reference.
        UserConnectionFactory(user=user, provider="manual", account_type="validation", access_token=None)
        UserConnectionFactory(user=user, provider="manual", account_type="testing", access_token=None)
        db.commit()
        response = client.post(
            f"/api/v1/users/{user.id}/import/manual/series",
            headers=api_key_header,
            json={"device_label": KUBIOS, "series_type": "heart_rate", "samples": _samples(5)},
        )
        assert response.status_code == 409, response.text
        assert "connection_id" in response.json()["detail"]

    def test_an_unknown_classification_or_user_is_refused(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        bad = client.put(f"/api/v1/users/{user.id}/import/manual/accounts/criterion", headers=api_key_header)
        assert bad.status_code == 422, bad.text
        missing = client.put(f"/api/v1/users/{uuid4()}/import/manual/accounts/validation", headers=api_key_header)
        assert missing.status_code == 404, missing.text

    def test_it_needs_a_credential(self, client: TestClient, db: Session, user: User) -> None:
        response = client.put(f"/api/v1/users/{user.id}/import/manual/accounts/validation")
        assert response.status_code == 401, response.text


class TestManualProviderIsUnlisted:
    """A `manual` connection is an ordinary row to the code that walks every connection, and
    nothing a person connects or an admin configures."""

    def test_the_factory_knows_it_and_it_has_nothing_to_sync(self) -> None:
        strategy = ProviderFactory().get_provider("manual")
        assert strategy.oauth is None
        assert strategy.capabilities.rest_pull is False
        assert strategy.capabilities.client_sdk is False
        assert strategy.default_live_sync_mode is None

    def test_it_is_not_a_provider_an_admin_configures(self) -> None:
        assert ProviderName.MANUAL not in listed_providers()

    def test_it_is_never_inferred_from_a_source_string(self) -> None:
        assert ProviderName.from_source_string("Manual entry") is ProviderName.UNKNOWN

    def test_the_coverage_matrix_leaves_it_out(self, client: TestClient, db: Session) -> None:
        response = client.get("/api/v1/meta/coverage")
        assert response.status_code == 200, response.text
        assert "manual" not in response.json()["providers"]


STRAP_LABEL = "Polar H10 253AC921"
STRAP = {
    "manufacturer": "Polar",
    "model": "Polar H10",
    "serial": "253AC921",
    "firmware": "5.0.0",
    "device_type": "chest_strap",
}
HUB_APP = "edu.osu.hpc.validationhub"
OVERNIGHT = "overnight reference: ECG strap RR, recorded by the study app"


def _beats(count: int, first_rr: float = 812.0, start: datetime = NIGHT) -> list[dict]:
    """Consecutive beats, each stamped at the R wave that closes it, microseconds kept."""
    out, at = [], start
    for i in range(count):
        rr = first_rr + (i % 7) * 13.5
        at = at + timedelta(microseconds=int(rr * 1000))
        out.append({"recorded_at": at.isoformat(), "value": rr})
    return out


def _import_strap(client: TestClient, user: User, headers: dict[str, str], **body: object) -> dict:
    payload = {
        "device_label": STRAP_LABEL,
        "series_type": "rr_interval",
        "samples": _beats(6),
        "device": STRAP,
        "writing_app": HUB_APP,
        "collection": OVERNIGHT,
        "provenance": "hub-strap-rec-1",
        **body,
    }
    response = client.post(f"/api/v1/users/{user.id}/import/manual/series", headers=headers, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def _withdraw(client: TestClient, user: User, headers: dict[str, str], tag: str, **params: str) -> dict:
    response = client.delete(f"/api/v1/users/{user.id}/import/manual/provenance/{tag}", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


class TestAUnitThatNamesItself:
    """A reference strap read over Bluetooth by a study's app states its maker, model, serial and firmware.

    The defect this guards against is a strap's beats filed under the wrong unit: a label is a
    person's words, a serial is the unit's own. So the serial keys the data source and is a strong
    identity on the registry device, and a second strap of the same model is a second of each.
    """

    def test_it_is_one_source_keyed_by_its_serial_with_what_it_stated(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_strap(client, user, api_key_header)

        source = db.get(DataSource, UUID(result["data_source_id"]))
        assert source is not None
        assert (source.provider_device_id, source.device_manufacturer, source.device_model, source.source) == (
            "253AC921",
            "Polar",
            "Polar H10",
            STRAP_LABEL,
        )
        assert (source.software_version, source.device_type, source.source_app_id) == ("5.0.0", "chest_strap", HUB_APP)
        assert str(source.user_connection_id) == result["connection_id"]

    def test_reads_say_which_unit_which_app_and_what_it_was_collected_as(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_strap(client, user, api_key_header)

        rows = _timeseries(client, user, api_key_header, "rr_interval")
        assert len(rows) == 6
        assert {(r["source"]["provider_device_id"], r["source"]["device"]) for r in rows} == {("253AC921", "Polar H10")}
        assert {r["source"]["data_source_id"] for r in rows} == {result["data_source_id"]}
        assert {json.dumps(r["provenance"], sort_keys=True) for r in rows} == {
            json.dumps(
                {
                    "platform": None,
                    "recording_method": None,
                    "writing_app": HUB_APP,
                    "import_batch": "hub-strap-rec-1",
                    "collection": OVERNIGHT,
                },
                sort_keys=True,
            )
        }
        [connection] = _connections(client, user, api_key_header)
        assert connection["account_type"] == "reference"

    def test_the_registry_holds_it_as_a_device_with_its_serial_and_firmware(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_strap(client, user, api_key_header)

        source = db.get(DataSource, UUID(result["data_source_id"]))
        assert source is not None
        assert source.device_id is not None
        device = db.get(Device, source.device_id)
        assert device is not None
        assert (device.serial, device.firmware_version, device.device_type) == ("253AC921", "5.0.0", "chest_strap")
        claims = {(i.route, i.id_kind, i.id_value, i.confidence) for i in device.identities}
        assert ("manual", "serial", "253AC921", "strong") in claims

    def test_another_write_from_the_same_unit_lands_on_the_same_source(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        first = _import_strap(client, user, api_key_header)
        later = _beats(4, start=NIGHT + timedelta(hours=1))
        second = _import_strap(client, user, api_key_header, samples=later, provenance="hub-strap-rec-2")
        again = _import_strap(client, user, api_key_header)

        assert second["data_source_id"] == first["data_source_id"] == again["data_source_id"]
        assert (again["inserted"], again["updated"]) == (0, 6)
        assert db.query(DataSource).filter(DataSource.user_id == user.id).count() == 1
        assert db.query(Device).filter(Device.user_id == user.id).count() == 1

    def test_a_second_unit_of_the_same_model_is_a_second_source_and_a_second_device(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        # A participant's replacement strap: same maker, same model, another serial.
        first = _import_strap(client, user, api_key_header)
        second = _import_strap(
            client,
            user,
            api_key_header,
            device_label="Polar H10 3F00B1C2",
            device={**STRAP, "serial": "3F00B1C2"},
            samples=_beats(3, start=NIGHT + timedelta(days=1)),
            provenance="hub-strap-rec-2",
        )

        assert first["data_source_id"] != second["data_source_id"]
        a = db.get(DataSource, UUID(first["data_source_id"]))
        b = db.get(DataSource, UUID(second["data_source_id"]))
        assert a is not None
        assert b is not None
        assert a.device_id is not None
        assert b.device_id is not None
        assert a.device_id != b.device_id
        assert {db.get(Device, a.device_id).serial, db.get(Device, b.device_id).serial} == {"253AC921", "3F00B1C2"}  # type: ignore[union-attr]
        # Sharing a model string is what identical units do; it is not a question for a person.
        assert db.query(DeviceLinkProposal).filter(DeviceLinkProposal.user_id == user.id).count() == 0

    def test_firmware_follows_the_unit_and_the_history_keeps_the_old(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        first = _import_strap(client, user, api_key_header)
        _import_strap(client, user, api_key_header, device={**STRAP, "firmware": "5.1.0"}, provenance="hub-strap-rec-2")

        source = db.get(DataSource, UUID(first["data_source_id"]))
        assert source is not None
        assert source.device_id is not None
        db.refresh(source)
        assert source.software_version == "5.1.0"
        device = db.get(Device, source.device_id)
        assert device is not None
        db.refresh(device)
        assert device.firmware_version == "5.1.0"
        changes = [
            (h.old_value, h.new_value, h.actor)
            for h in db.query(DeviceHistory)
            .filter(DeviceHistory.device_id == device.id, DeviceHistory.field == "firmware_version")
            .order_by(DeviceHistory.created_at)
        ]
        assert changes == [(None, "5.0.0", "manual-import"), ("5.0.0", "5.1.0", "manual-import")]

    def test_a_serial_a_person_entered_on_the_device_is_kept(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        result = _import_strap(client, user, api_key_header)
        source = db.get(DataSource, UUID(result["data_source_id"]))
        assert source is not None
        assert source.device_id is not None
        device = db.get(Device, source.device_id)
        assert device is not None
        device.serial = "C8-12345 (box label)"
        db.commit()

        _import_strap(client, user, api_key_header, provenance="hub-strap-rec-2")

        db.refresh(device)
        assert device.serial == "C8-12345 (box label)"

    def test_rows_sent_under_the_label_alone_are_not_adopted_by_the_unit(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        # The label does not say which unit wrote those rows; filing them under this serial would be a guess.
        unnamed = _import_series(client, user, api_key_header, device_label=STRAP_LABEL, series_type="rr_interval")
        named = _import_strap(client, user, api_key_header)

        assert unnamed["data_source_id"] != named["data_source_id"]
        old = db.get(DataSource, UUID(unnamed["data_source_id"]))
        assert old is not None
        assert old.provider_device_id is None

    def test_a_unit_must_state_maker_model_and_serial(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        for broken in ({**STRAP, "serial": ""}, {**STRAP, "serial": " 253AC921"}, {"model": "Polar H10"}):
            response = client.post(
                f"/api/v1/users/{user.id}/import/manual/series",
                headers=api_key_header,
                json={
                    "device_label": STRAP_LABEL,
                    "series_type": "rr_interval",
                    "samples": _beats(1),
                    "device": broken,
                },
            )
            assert response.status_code == 422, broken
        assert db.query(SeriesSample).count() == 0

    def test_two_beats_in_one_second_are_two_rows(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        # At 120 bpm every second holds two beats; a key truncated to the second would keep one of them.
        beats = [
            {"recorded_at": "2026-10-05T22:00:00.104000+00:00", "value": 498},
            {"recorded_at": "2026-10-05T22:00:00.601000+00:00", "value": 497},
            {"recorded_at": "2026-10-05T22:00:01.100500+00:00", "value": 499.5},
        ]
        result = _import_strap(client, user, api_key_header, samples=beats)

        assert (result["inserted"], result["updated"]) == (3, 0)
        rows = _timeseries(client, user, api_key_header, "rr_interval")
        assert [(r["timestamp"][17:26], r["value"]) for r in rows] == [
            ("00.104000", 498),
            ("00.601000", 497),
            ("01.100500", 499.5),
        ]


class TestWithdraw:
    """A manual write leaves by its tag: a night filed under the wrong participant, or one about to be re-placed."""

    def test_the_tagged_rows_and_records_go_and_nothing_else(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        kept = _import_strap(client, user, api_key_header, provenance="hub-strap-rec-2")
        _import_strap(client, user, api_key_header, samples=_beats(5, start=NIGHT + timedelta(hours=2)))
        _import_sleep(client, user, api_key_header, provenance="hub-strap-rec-1")
        _import_sleep(client, user, api_key_header, device_label="Muse S", provenance="history-a")

        result = _withdraw(client, user, api_key_header, "hub-strap-rec-1")

        assert (result["series_rows_deleted"], result["records_deleted"]) == (5, 1)
        rows = _timeseries(client, user, api_key_header, "rr_interval")
        assert {r["provenance"]["import_batch"] for r in rows} == {"hub-strap-rec-2"}
        assert len(rows) == 6
        assert [s["source"]["device"] for s in _sleep_sessions(client, user, api_key_header)] == ["Muse S"]
        # The sources stay: they are the record of which unit was seen.
        assert kept["data_source_id"] in result["data_source_ids"]
        assert db.get(DataSource, UUID(kept["data_source_id"])) is not None

    def test_withdrawing_again_deletes_nothing_and_says_so(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        _import_strap(client, user, api_key_header)
        _withdraw(client, user, api_key_header, "hub-strap-rec-1")

        again = _withdraw(client, user, api_key_header, "hub-strap-rec-1")

        assert (again["series_rows_deleted"], again["records_deleted"], again["data_source_ids"]) == (0, 0, [])

    def test_a_providers_own_rows_never_match_even_with_the_same_key(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        garmin = DataSourceFactory(user=user, provider=ProviderName.GARMIN, device_model="fenix 8")
        definition = db.get(SeriesTypeDefinition, get_series_type_id(SeriesType.heart_rate))
        DataPointSeriesFactory(
            data_source=garmin,
            series_type=definition,
            recorded_at=NIGHT,
            value=55,
            provider_metadata={"provenance": "hub-strap-rec-1"},
        )
        db.commit()
        _import_strap(client, user, api_key_header)

        result = _withdraw(client, user, api_key_header, "hub-strap-rec-1")

        assert result["series_rows_deleted"] == 6
        assert db.query(SeriesSample).filter(SeriesSample.data_source_id == garmin.id).count() == 1

    def test_a_named_account_narrows_it_and_must_be_this_users_manual_one(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        reference = _import_strap(client, user, api_key_header)
        validation = client.put(f"/api/v1/users/{user.id}/import/manual/accounts/validation", headers=api_key_header)
        assert validation.status_code == 200, validation.text
        worn_account = validation.json()["connection_id"]
        _import_series(
            client,
            user,
            api_key_header,
            device_label="Whoop BLE-1",
            connection_id=worn_account,
            provenance="hub-strap-rec-1",
        )

        result = _withdraw(client, user, api_key_header, "hub-strap-rec-1", connection_id=worn_account)

        assert result["series_rows_deleted"] == 5
        assert (
            db.query(SeriesSample).filter(SeriesSample.data_source_id == UUID(reference["data_source_id"])).count() == 6
        )
        garmin = UserConnectionFactory(user=user, provider="garmin")
        db.commit()
        for foreign in (str(garmin.id), str(uuid4())):
            response = client.delete(
                f"/api/v1/users/{user.id}/import/manual/provenance/hub-strap-rec-1",
                headers=api_key_header,
                params={"connection_id": foreign},
            )
            assert response.status_code == 404, foreign

    def test_coverage_goes_when_nothing_manual_is_left(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        _import_strap(client, user, api_key_header)
        assert db.query(DataTypeCoverage).filter(DataTypeCoverage.user_id == user.id).count() > 0

        _withdraw(client, user, api_key_header, "hub-strap-rec-1")

        db.expire_all()
        assert db.query(DataTypeCoverage).filter(DataTypeCoverage.user_id == user.id).count() == 0

    def test_a_tag_is_a_slug_the_user_must_exist_and_it_needs_a_credential(
        self, client: TestClient, db: Session, user: User, api_key_header: dict[str, str]
    ) -> None:
        bad = client.delete(f"/api/v1/users/{user.id}/import/manual/provenance/Not%20A%20Tag", headers=api_key_header)
        assert bad.status_code == 422
        unknown = client.delete(f"/api/v1/users/{uuid4()}/import/manual/provenance/x", headers=api_key_header)
        assert unknown.status_code == 404
        anonymous = client.delete(f"/api/v1/users/{user.id}/import/manual/provenance/x")
        assert anonymous.status_code == 401
