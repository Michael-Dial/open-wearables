"""Bodies and results of the manual reference import (`/users/{id}/import/manual/*`)."""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from app.schemas.enums import DeviceType, SeriesType
from app.utils.dates import ZoneOffset

DeviceLabel = Annotated[
    str,
    Field(
        min_length=1,
        max_length=100,
        description=(
            'The instrument, as a person names it ("PSG - Compumedics Grael", "Polar H10 via Kubios", '
            '"Muse S"). Becomes the data source\'s device_model and source, so two instruments are two '
            "sources and a night from one never merges with the same night from the other. A series write that "
            "names its `device` keeps the label as the source only; the device's model is the device_model."
        ),
    ),
]
Provenance = Annotated[
    str | None,
    Field(
        pattern=r"^[a-z0-9][a-z0-9._:-]{0,63}$",
        description=(
            "The batch this write belongs to (`sleep-hub-history-2026-11`), stored on every record or row it "
            "writes as `provider_metadata.provenance`. It names where a backfilled measurement came from, and "
            "lets a whole import be found and withdrawn later without touching what the instrument sent live."
        ),
    ),
]
ConnectionId = Annotated[
    UUID | None,
    Field(
        description=(
            "The user's `manual` connection to file under. Omitted: the user's existing manual "
            "connection, created with account_type `reference` if there is none yet."
        ),
    ),
]


class ManualDevice(BaseModel):
    """The physical unit that measured a manual write, as the unit states itself.

    For an instrument read over Bluetooth by a study's own app (a reference chest strap): its
    maker, model, serial and firmware come from the unit (its advertised name and Device
    Information service), not from a person. With it the data source is keyed by the serial
    rather than by the label, so one unit stays one source whatever it is called, and the
    device registry holds it as a device with that serial.
    """

    manufacturer: str = Field(min_length=1, max_length=100, description="The maker (`Polar`).")
    model: str = Field(
        min_length=1,
        max_length=100,
        description="The model as the unit names it (`Polar H10`). Stored as the data source's device_model.",
    )
    serial: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^\S(.*\S)?$",
        description=(
            "The unit's own identifier (an H10's sensor id, `253AC921`). Stored as the data source's "
            "provider_device_id and as a strong `serial` identity on the registry device, so two units of one "
            "model are two sources and two devices."
        ),
    )
    firmware: str | None = Field(
        None,
        min_length=1,
        max_length=50,
        description="Firmware as the unit reports it. Kept as the data source's software_version (newest wins).",
    )
    device_type: DeviceType | None = Field(None, description="What kind of device it is (`chest_strap`).")


WritingApp = Annotated[
    str | None,
    Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$",
        description=(
            "The bundle or package id of the app that recorded the rows (`edu.osu.hpc.validationhub`). Stored as "
            "the data source's source_app_id and on every row, where reads show it as `provenance.writing_app`."
        ),
    ),
]
Collection = Annotated[
    str | None,
    Field(
        min_length=1,
        max_length=200,
        description=(
            "How and for what these rows were collected, in the importer's words "
            "(`overnight reference: ECG strap RR, recorded by the study app`). Stored on every row and shown on "
            "reads as `provenance.collection`, so a reader of OW alone can tell a study's criterion recording "
            "from a device under test."
        ),
    ),
]


class ManualSleepStageIn(BaseModel):
    stage: str = Field(
        min_length=1,
        max_length=32,
        description=(
            "The instrument's own label, kept verbatim as `vendor_stage`. One of OW's words (in_bed, awake, "
            "sleeping, light, deep, rem, unknown; case-insensitive) is also stored as `stage`; any other "
            "label (N1, N2, N3, W, R, ...) is stored with `stage` = unknown and is folded by the consumer, "
            "never here."
        ),
    )
    start_time: AwareDatetime
    end_time: AwareDatetime

    @model_validator(mode="after")
    def _ends_after_it_starts(self) -> "ManualSleepStageIn":
        if self.end_time <= self.start_time:
            raise ValueError("a stage must end after it starts")
        return self


class ManualSleepTotals(BaseModel):
    """A night's totals as the instrument stated them, for an instrument that published no stage timeline."""

    total_sleep_minutes: int = Field(ge=0, description="Total sleep time as the instrument stated it.")
    deep_minutes: int | None = Field(None, ge=0)
    light_minutes: int | None = Field(None, ge=0)
    rem_minutes: int | None = Field(None, ge=0)
    awake_minutes: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def _stages_fit_in_total(self) -> "ManualSleepTotals":
        stated = [m for m in (self.deep_minutes, self.light_minutes, self.rem_minutes) if m is not None]
        # One minute of slack: instruments round each stage separately.
        if sum(stated) > self.total_sleep_minutes + 1:
            raise ValueError("deep + light + rem minutes exceed total_sleep_minutes")
        return self


class ManualSleepStagesImport(BaseModel):
    connection_id: ConnectionId = None
    device_label: DeviceLabel
    stages: list[ManualSleepStageIn] = Field(
        default_factory=list,
        description="The scored intervals, in any order. Exactly one of `stages` and `totals` is given.",
    )
    totals: ManualSleepTotals | None = Field(
        None,
        description=(
            "The night's totals as the instrument stated them, when it published no timeline. Requires "
            "`sleep_start` and `sleep_end`. Stored as stated, with no stages: OW never synthesises a "
            "hypnogram from totals."
        ),
    )
    sleep_start: AwareDatetime | None = Field(
        None, description="Start of the record (lights off). Default: the first stage's start."
    )
    sleep_end: AwareDatetime | None = Field(
        None, description="End of the record (lights on). Default: the last stage's end."
    )
    zone_offset: ZoneOffset = Field(
        None, description="The local offset of the night, `+HH:MM`. Default: the offset of `sleep_start`."
    )
    external_id: str | None = Field(
        None,
        max_length=100,
        description=(
            "The importer's own id for this night. Re-importing with the same id replaces the record. "
            "Default: derived from the device label and the record's start."
        ),
    )
    provenance: Provenance = None

    @model_validator(mode="after")
    def _window_is_ordered(self) -> "ManualSleepStagesImport":
        if bool(self.stages) == (self.totals is not None):
            raise ValueError("give exactly one of stages and totals")
        if self.sleep_start is not None and self.sleep_end is not None and self.sleep_end <= self.sleep_start:
            raise ValueError("sleep_end must be after sleep_start")
        if self.totals is not None:
            if self.sleep_start is None or self.sleep_end is None:
                raise ValueError("totals need sleep_start and sleep_end")
            in_bed_minutes = (self.sleep_end - self.sleep_start).total_seconds() / 60
            if self.totals.total_sleep_minutes > in_bed_minutes:
                raise ValueError("total_sleep_minutes exceeds the time between sleep_start and sleep_end")
        return self


class ManualSleepImportResult(BaseModel):
    record_id: UUID = Field(description="The sleep record, as `/users/{user_id}/events/sleep` lists it.")
    connection_id: UUID
    data_source_id: UUID
    external_id: str
    start_time: datetime
    end_time: datetime
    stage_count: int
    replaced: bool = Field(description="True when a record with this external_id already existed and was replaced.")
    totals_scored: bool = Field(
        description=(
            "True when the record's stage minutes, total sleep and efficiency are filled: every stage label "
            "was one of OW's words, or the totals were stated. False when any label was foreign (N1/N2/N3): "
            "the totals are then null rather than figures derived from a fold this store refuses to make."
        ),
    )
    totals_source: Literal["stages", "stated"] = Field(
        "stages", description="Whether the totals were computed from the stages or stated in `totals`."
    )


class ManualSampleIn(BaseModel):
    recorded_at: AwareDatetime
    value: Decimal | float | int


class ManualSeriesImport(BaseModel):
    connection_id: ConnectionId = None
    device_label: DeviceLabel
    series_type: SeriesType
    samples: list[ManualSampleIn] = Field(min_length=1, max_length=200_000)
    interval_seconds: int | None = Field(
        None,
        gt=0,
        description=(
            "Seconds of signal each value summarises, when the instrument states it (a 5-minute RMSSD is 300). "
            "Stored on every row and exposed as `interval_seconds`; the rows are then filed under the "
            "`manual.windows` feed rather than `manual.samples`."
        ),
    )
    zone_offset: ZoneOffset = Field(
        None, description="The local offset to stamp on every row, `+HH:MM`. Default: each sample's own offset."
    )
    provenance: Provenance = None
    device: ManualDevice | None = Field(
        None,
        description=(
            "The unit that measured the rows, when it identified itself. Omitted: the data source is keyed by "
            "`device_label` alone, as before."
        ),
    )
    writing_app: WritingApp = None
    collection: Collection = None


class ManualSeriesImportResult(BaseModel):
    connection_id: UUID
    data_source_id: UUID
    series_type: SeriesType
    route: str
    received: int
    inserted: int = Field(description="Rows that did not exist at that (source, type, second).")
    updated: int = Field(description="Rows that already existed; refreshed where the value differed, kept otherwise.")


class ManualAccountEnsure(BaseModel):
    account_label: str | None = Field(
        None,
        min_length=1,
        max_length=255,
        description="The label a new account is given; an existing account keeps its own.",
    )


class ManualAccount(BaseModel):
    connection_id: UUID
    account_type: str | None
    account_label: str | None
    created: bool = Field(description="Whether this call created the account.")


class ManualWithdrawResult(BaseModel):
    provenance: str
    series_rows_deleted: int = Field(description="Time-series rows that carried the tag and are gone.")
    records_deleted: int = Field(description="Event records (manual sleep nights) that carried the tag and are gone.")
    data_source_ids: list[UUID] = Field(
        description="The data sources the deleted rows and records were filed under. The sources themselves are kept."
    )
