"""The manual reference import: records that have no provider.

A validation study scores nights against instruments no wearable platform serves -
a PSG export, a Kubios analysis of a Polar H10, an EEG headband's file. For Open
Wearables to stay the only measurement store, those records need a way in that
lands them beside the devices they score, with the same attribution contract: a
`user_connection` (provider `manual`, classified `reference`), one `data_source`
per instrument, and the ordinary sleep and time-series tables.

What this module does not do is interpret. A stage label the instrument used is
stored verbatim (`vendor_stage`); only a label that is already one of OW's words is
also filed as `stage`, and totals are computed only when every label was. A foreign
alphabet gets null totals, never figures derived from a fold the consumer owns.
"""

from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import delete, exists, select

from app.config import settings
from app.constants.sleep import SleepStageType
from app.database import DbSession
from app.models import DataSource, EventRecord, SeriesSample, UserConnection
from app.repositories.data_source_repository import DataSourceIdentity, DataSourceRepository
from app.repositories.data_type_coverage_repository import data_type_coverage_repository
from app.repositories.device_repository import DeviceRepository
from app.schemas.auth import ConnectionStatus
from app.schemas.enums import AccountType, EventCategory, ProviderName, SampleRoute
from app.schemas.enums.device_registry import DeviceIdentityKind, IdentityConfidence
from app.schemas.manual_import import (
    ManualDevice,
    ManualSeriesImport,
    ManualSeriesImportResult,
    ManualSleepImportResult,
    ManualSleepStagesImport,
    ManualWithdrawResult,
)
from app.schemas.model_crud.activities import (
    EventRecordCreate,
    EventRecordDetailCreate,
    SleepStage,
    TimeSeriesSampleCreate,
)
from app.services.devices.identity import IdentityClaim
from app.services.event_record_service import event_record_service
from app.services.outgoing_webhooks.events import on_connection_created
from app.services.timeseries_service import timeseries_service
from app.services.user_connection_service import user_connection_service
from app.services.user_service import user_service
from app.utils.dates import offset_to_iso
from app.utils.structured_logging import StructuredLogger, get_logger

MANUAL_PROVIDER = ProviderName.MANUAL.value
REFERENCE_ACCOUNT_LABEL = "Reference instruments (manual import)"
# Who the device registry's history names for what a manual write stated about a unit.
MANUAL_IMPORT_ACTOR = "manual-import"

# The sleep stages that count toward total sleep, as the SDK path counts them.
_ASLEEP = (SleepStageType.SLEEPING, SleepStageType.LIGHT, SleepStageType.DEEP, SleepStageType.REM)


class ManualConnectionNotFoundError(LookupError):
    """The named connection is not a `manual` connection of this user (the route maps it to 404)."""


class ManualConnectionAmbiguousError(LookupError):
    """No connection was named and the user's manual accounts give no single answer (the route maps it to 409)."""


# The label a manual account is born with when the caller names none.
ACCOUNT_LABELS: dict[str, str] = {
    AccountType.REFERENCE.value: REFERENCE_ACCOUNT_LABEL,
    AccountType.VALIDATION.value: "Devices under test (manual import)",
}


def _canonical_stage(label: str) -> SleepStageType:
    """OW's word for the label if it already is one; otherwise `unknown`, with the label kept beside it."""
    try:
        return SleepStageType(label.strip().lower())
    except ValueError:
        return SleepStageType.UNKNOWN


def _offset_of(moment: datetime) -> str | None:
    offset = moment.utcoffset()
    return offset_to_iso(int(offset.total_seconds())) if offset is not None else None


def _metadata(provenance: str | None, **stated: object) -> dict[str, object] | None:
    """`provider_metadata` for a manual write: the importer's batch tag and what it stated, or NULL."""
    metadata = {key: value for key, value in stated.items() if value is not None}
    if provenance is not None:
        metadata["provenance"] = provenance
    return metadata or None


def _clipped_seconds(stages: list[SleepStage]) -> dict[SleepStageType, float]:
    """Seconds per stage over a sorted timeline, overlaps clipped to the earlier interval."""
    seconds: dict[SleepStageType, float] = {}
    last_end: datetime | None = None
    for stage in stages:
        start = max(stage.start_time, last_end) if last_end is not None else stage.start_time
        if start >= stage.end_time:
            continue
        seconds[stage.stage] = seconds.get(stage.stage, 0.0) + (stage.end_time - start).total_seconds()
        last_end = stage.end_time
    return seconds


class ManualImportService:
    def __init__(self, log: StructuredLogger) -> None:
        self.logger = log
        self.data_source_repo = DataSourceRepository(DataSource)

    def resolve_connection(self, db_session: DbSession, user_id: UUID, connection_id: UUID | None) -> UserConnection:
        """The `manual` connection to file under: the one named, or the user's own, created if absent.

        A fresh connection is classified `reference` because that is what a record with no
        provider is in a validation study; a person can reclassify it afterwards and the
        import will not put it back. An id that names another user's connection, or a
        connection of another provider, is refused rather than resolved to something else.
        """
        user_service.get(db_session, user_id, raise_404=True)
        if connection_id is None:
            accounts = user_connection_service.get_accounts_for_provider(db_session, user_id, MANUAL_PROVIDER)
            if len(accounts) > 1:
                # A second manual account (a device under test, `ensure_account`) means "the user's manual
                # connection" no longer names one; the reference is the one an unnamed write always meant.
                references = [a for a in accounts if a.account_type == AccountType.REFERENCE.value]
                if len(references) != 1:
                    raise ManualConnectionAmbiguousError(
                        f"This user holds {len(accounts)} manual accounts and {len(references)} classified "
                        "reference; name the one to file under with connection_id"
                    )
                return references[0]
            return user_connection_service.ensure_sdk_connection(
                db_session,
                user_id,
                MANUAL_PROVIDER,
                account_type=AccountType.REFERENCE.value,
                account_label=REFERENCE_ACCOUNT_LABEL,
            )
        connection = user_connection_service.get_account(db_session, user_id, connection_id)
        if connection is None or connection.provider != MANUAL_PROVIDER:
            raise ManualConnectionNotFoundError(f"No manual connection {connection_id} for this user")
        return connection

    def ensure_account(
        self, db_session: DbSession, user_id: UUID, account_type: AccountType, account_label: str | None = None
    ) -> tuple[UserConnection, bool]:
        """The user's manual account classified `account_type`, created if there is none: one per type.

        A device the participant wears, recorded live by a study's app (a watch or band broadcasting
        its heart rate), has no provider either, but it is not a reference: its rows filed under the
        `reference` account would be scored as the criterion. So it gets its own manual account,
        classified for what it is (`validation`), and every write names that account by
        `connection_id`. Returns the account and whether it was created now. An account a person
        reclassified is found under its new type; the oldest wins when two share a type. The first
        non-reference account comes with the reference account, so a write that names no account
        never lands on a device under test.
        """
        user_service.get(db_session, user_id, raise_404=True)
        accounts = user_connection_service.get_accounts_for_provider(db_session, user_id, MANUAL_PROVIDER)
        for account in accounts:
            if account.account_type == account_type.value:
                return account, False
        if account_type == AccountType.REFERENCE and len(accounts) == 1 and accounts[0].account_type is None:
            # An unclassified first account is the one unnamed reference writes have been filing under.
            return accounts[0], False
        if account_type != AccountType.REFERENCE and not accounts:
            # A write that names no account takes the user's only manual account, whatever it is classified.
            # Were this the first, an unnamed reference write would land on a device under test; the
            # reference account is made first, so an unnamed write always has the reference to land on.
            self.resolve_connection(db_session, user_id, None)
        now = datetime.now(timezone.utc)
        connection = UserConnection(
            id=uuid4(),
            user_id=user_id,
            provider=MANUAL_PROVIDER,
            account_email=None,
            account_label=account_label
            or ACCOUNT_LABELS.get(account_type.value, f"{account_type.value} (manual import)"),
            account_type=account_type.value,
            access_token=None,
            refresh_token=None,
            token_expires_at=None,
            status=ConnectionStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        db_session.add(connection)
        db_session.commit()
        db_session.refresh(connection)
        self.logger.info(
            "Manual account created",
            action="manual_account_created",
            user_id=str(user_id),
            connection_id=str(connection.id),
            account_type=account_type.value,
        )
        on_connection_created(
            user_id=user_id,
            provider=MANUAL_PROVIDER,
            connection_id=connection.id,
            connected_at=connection.created_at.isoformat(),
        )
        return connection, True

    def _data_source_of(self, db_session: DbSession, user_id: UUID, connection: UserConnection, label: str) -> UUID:
        source = self.data_source_repo.get_by_connection_identity(
            db_session, user_id, ProviderName.MANUAL, device_model=label, source=label, user_connection_id=connection.id
        )
        assert source is not None, "the write that just happened created this data source"
        return source.id

    def _series_source_of(
        self,
        db_session: DbSession,
        user_id: UUID,
        connection: UserConnection,
        label: str,
        model: str,
        serial: str | None,
        writing_app: str | None,
    ) -> UUID:
        """The data source a series write just filed under, found the way ingest matched it."""
        if serial is None and writing_app is None:
            return self._data_source_of(db_session, user_id, connection, label)
        identity = DataSourceIdentity(user_id, model, label, serial, writing_app)
        source = self.data_source_repo.find_for_identity(db_session, ProviderName.MANUAL, identity, connection.id)
        assert source is not None, "the write that just happened created this data source"
        return source.id

    def _ensure_unit_source(
        self,
        db_session: DbSession,
        user_id: UUID,
        connection: UserConnection,
        label: str,
        device: ManualDevice,
        writing_app: str | None,
    ) -> DataSource:
        """The data source of a unit that named itself, keyed by its serial, with the registry told who it is.

        Through the single-record path rather than the bulk one, because only it carries what the unit
        stated beyond its identity: firmware (newest wins on the source) and the serial as a STRONG
        identity claim, which is what keeps a participant's replacement strap of the same model a second
        device instead of pooling it into the first (detection: a model string never joins two serials).
        The registry device's serial and firmware are filled from the unit's own report, each change a
        history row: a serial a person entered is never replaced; firmware follows the unit, because a run
        spanning a firmware update compares two things and the history is where that shows.

        A source written earlier under the label alone is not adopted when the unit's model differs from
        that label: the label does not say which unit it was, and guessing would file one unit's rows under
        another's serial. (When model and label are the same string, OW's ordinary rule for a source that
        gains its id applies and the source is stamped with the serial.)
        """
        source = self.data_source_repo.ensure_data_source(
            db_session,
            user_id,
            ProviderName.MANUAL,
            user_connection_id=connection.id,
            device_model=device.model.strip(),
            software_version=device.firmware,
            source=label,
            identity_claims=[
                IdentityClaim(
                    route=MANUAL_PROVIDER,
                    kind=DeviceIdentityKind.SERIAL,
                    value=device.serial[:255],
                    confidence=IdentityConfidence.STRONG,
                )
            ],
            reported_type=device.device_type,
            provider_device_id=device.serial,
            source_app_id=writing_app,
            device_manufacturer=device.manufacturer.strip(),
        )
        if source.device_id is not None:
            devices = DeviceRepository()
            unit = devices.get(db_session, source.device_id)
            if unit is not None:
                changes: dict[str, str | None] = {}
                if unit.serial is None:
                    changes["serial"] = device.serial
                if device.firmware and unit.firmware_version != device.firmware:
                    changes["firmware_version"] = device.firmware
                if changes:
                    devices.update_fields(
                        db_session,
                        unit,
                        changes,
                        actor=MANUAL_IMPORT_ACTOR,
                        reason="Stated by the unit in a manual import",
                    )
        db_session.flush()
        return source

    def import_sleep_stages(
        self, db_session: DbSession, user_id: UUID, payload: ManualSleepStagesImport
    ) -> ManualSleepImportResult:
        """One sleep record with its stage intervals, stored as the Apple Health relay stores them.

        Written through ``create_or_merge_sleep`` like every provider's night, so a
        re-import with the same ``external_id`` replaces the record in place and two
        fragments of one night on one instrument join. The instrument's label is the
        data source's ``source``, which the adjacency lookup scopes on, so the same
        night from a second instrument stays a second record.
        """
        connection = self.resolve_connection(db_session, user_id, payload.connection_id)
        label = payload.device_label.strip()
        stages = sorted(payload.stages, key=lambda s: (s.start_time, s.end_time))
        start = payload.sleep_start or stages[0].start_time
        end = payload.sleep_end or max(s.end_time for s in stages)
        if end <= start:
            raise ValueError("the record ends before it starts")
        in_bed_minutes = int((end - start).total_seconds() // 60)

        stored = [
            SleepStage(
                stage=_canonical_stage(s.stage), start_time=s.start_time, end_time=s.end_time, vendor_stage=s.stage
            )
            for s in stages
        ]
        stated = payload.totals
        if stated is not None:
            # As the instrument stated them; a stage it did not state stays null, never zero.
            totals_scored = True
            asleep_minutes: int | None = stated.total_sleep_minutes
            deep, light, rem, awake = (
                stated.deep_minutes,
                stated.light_minutes,
                stated.rem_minutes,
                stated.awake_minutes,
            )
            efficiency = (
                Decimal(str(round(stated.total_sleep_minutes / in_bed_minutes * 100, 2))) if in_bed_minutes else None
            )
        else:
            # Totals only from a timeline that is entirely in OW's words. A foreign label
            # leaves every total null: a figure summed over a fold this store did not make
            # would be a synthesised measurement, and null is not zero.
            totals_scored = all(s.stage is not SleepStageType.UNKNOWN for s in stored)
            seconds = _clipped_seconds(stored) if totals_scored else None

            def minutes(stage: SleepStageType) -> int | None:
                return int(seconds.get(stage, 0.0) // 60) if seconds is not None else None

            asleep_seconds = sum(seconds.get(stage, 0.0) for stage in _ASLEEP) if seconds is not None else None
            asleep_minutes = int(asleep_seconds // 60) if asleep_seconds is not None else None
            deep, light, rem, awake = (
                minutes(SleepStageType.DEEP),
                minutes(SleepStageType.LIGHT),
                minutes(SleepStageType.REM),
                minutes(SleepStageType.AWAKE),
            )
            efficiency = (
                Decimal(str(round(asleep_seconds / (in_bed_minutes * 60) * 100, 2)))
                if asleep_seconds is not None and in_bed_minutes
                else None
            )

        metadata = _metadata(payload.provenance, totals="stated" if stated is not None else None)
        external_id = payload.external_id or f"manual:{label}:{start.isoformat()}"
        record = EventRecordCreate(
            id=uuid4(),
            external_id=external_id,
            user_id=user_id,
            provider=MANUAL_PROVIDER,
            user_connection_id=connection.id,
            category=EventCategory.SLEEP,
            type="sleep_session",
            source_name=label,
            source=label,
            device_model=label,
            start_datetime=start,
            end_datetime=end,
            duration_seconds=int((end - start).total_seconds()),
            zone_offset=payload.zone_offset or _offset_of(start),
            provider_metadata=metadata,
        )
        detail = EventRecordDetailCreate(
            record_id=record.id,
            sleep_time_in_bed_minutes=in_bed_minutes,
            sleep_total_duration_minutes=asleep_minutes,
            sleep_deep_minutes=deep,
            sleep_rem_minutes=rem,
            sleep_light_minutes=light,
            sleep_awake_minutes=awake,
            sleep_efficiency_score=efficiency,
            is_nap=False,
            sleep_stages=stored or None,
        )
        result = event_record_service.create_or_merge_sleep(
            db_session, user_id, record, detail, settings.sleep_end_gap_minutes
        )
        # A replaced or merged record keeps the row it already had, metadata included;
        # this write's tags go on it so the record says what last wrote it.
        if metadata is not None and result.provider_metadata != {**(result.provider_metadata or {}), **metadata}:
            result.provider_metadata = {**(result.provider_metadata or {}), **metadata}
            db_session.commit()
        self.logger.info(
            "Imported manual sleep record",
            provider=MANUAL_PROVIDER,
            action="manual_sleep_import",
            user_id=str(user_id),
            connection_id=str(connection.id),
            record_id=str(result.id),
            stage_count=len(stored),
            totals_scored=totals_scored,
            totals_source="stated" if stated is not None else "stages",
            provenance=payload.provenance,
            replaced=result.id != record.id,
        )
        return ManualSleepImportResult(
            record_id=result.id,
            connection_id=connection.id,
            data_source_id=result.data_source_id,
            external_id=external_id,
            start_time=result.start_datetime,
            end_time=result.end_datetime,
            stage_count=len(stored),
            replaced=result.id != record.id,
            totals_scored=totals_scored,
            totals_source="stated" if stated is not None else "stages",
        )

    def import_series(
        self, db_session: DbSession, user_id: UUID, payload: ManualSeriesImport
    ) -> ManualSeriesImportResult:
        """Time-series rows through the ordinary bulk upsert, so a re-import is a no-op.

        Rows are keyed on (data source, series type, instant to the microsecond, as sent),
        so two beats in one second are two rows, the same file sent twice changes nothing
        and a corrected value replaces the old one. The data source is the importer's
        instrument label, or the unit's serial when the write names its `device`. A declared window goes on every row
        (`interval_seconds`) and files the rows under the window-kind feed, which is
        what ranks them against a point sample on the same second.
        """
        connection = self.resolve_connection(db_session, user_id, payload.connection_id)
        label = payload.device_label.strip()
        device = payload.device
        model = device.model.strip() if device else label
        serial = device.serial if device else None
        route = SampleRoute.MANUAL_WINDOWS if payload.interval_seconds else SampleRoute.MANUAL_SAMPLES
        metadata = _metadata(
            payload.provenance,
            interval_seconds=payload.interval_seconds,
            # Under the key reads already show as `provenance.writing_app` (SourceProvenance).
            application=payload.writing_app,
            collection=payload.collection,
        )
        if device is not None:
            self._ensure_unit_source(db_session, user_id, connection, label, device, payload.writing_app)
        creators = [
            TimeSeriesSampleCreate(
                route=route,
                user_id=user_id,
                provider=MANUAL_PROVIDER,
                user_connection_id=connection.id,
                source=label,
                device_model=model,
                provider_device_id=serial,
                source_app_id=payload.writing_app,
                device_manufacturer=device.manufacturer if device else None,
                device_type=device.device_type if device else None,
                recorded_at=sample.recorded_at,
                zone_offset=payload.zone_offset or _offset_of(sample.recorded_at),
                value=sample.value,
                series_type=payload.series_type,
                provider_metadata=metadata,
            )
            for sample in payload.samples
        ]
        counts = timeseries_service.bulk_create_samples(db_session, creators)
        db_session.commit()
        self.logger.info(
            "Imported manual series",
            provider=MANUAL_PROVIDER,
            action="manual_series_import",
            user_id=str(user_id),
            connection_id=str(connection.id),
            series=payload.series_type.value,
            received=len(creators),
            inserted=counts.inserted,
            updated=counts.updated,
            provenance=payload.provenance,
        )
        return ManualSeriesImportResult(
            connection_id=connection.id,
            data_source_id=self._series_source_of(
                db_session, user_id, connection, label, model, serial, payload.writing_app
            ),
            series_type=payload.series_type,
            route=route.value,
            received=len(creators),
            inserted=counts.inserted,
            updated=counts.updated,
        )

    def withdraw(
        self, db_session: DbSession, user_id: UUID, provenance: str, connection_id: UUID | None = None
    ) -> ManualWithdrawResult:
        """Delete every row and record a manual import tagged ``provenance`` for this user, and nothing else.

        The way a write that should not be there leaves: a recording filed under the wrong participant,
        or one about to be placed again under a new method, whose new rows would otherwise sit beside the
        old ones (the upsert key is the instant, and a re-placed beat lands on another). Only the user's
        `manual` sources are searched, so a provider's live data can never match; ``connection_id``
        narrows it to one manual account. The data sources stay, empty or not: they are the record of
        which unit was seen, and the device registry points at them.

        Idempotent: withdrawing a tag that matches nothing deletes nothing and says so. Event coverage is
        recomputed from what is left; series coverage is a widen-only span, cleared when the user's manual
        account holds no series row at all and otherwise left as it was (it may overstate, as after
        ``delete_connection_data``).
        """
        user_service.get(db_session, user_id, raise_404=True)
        if connection_id is not None:
            connection = user_connection_service.get_account(db_session, user_id, connection_id)
            if connection is None or connection.provider != MANUAL_PROVIDER:
                raise ManualConnectionNotFoundError(f"No manual connection {connection_id} for this user")
        sources = select(DataSource.id).where(DataSource.user_id == user_id, DataSource.provider == ProviderName.MANUAL)
        if connection_id is not None:
            sources = sources.where(DataSource.user_connection_id == connection_id)

        series_sources = (
            db_session.execute(
                delete(SeriesSample)
                .where(
                    SeriesSample.data_source_id.in_(sources),
                    SeriesSample.provider_metadata["provenance"].astext == provenance,
                )
                .returning(SeriesSample.data_source_id)
            )
            .scalars()
            .all()
        )
        records = db_session.execute(
            delete(EventRecord)
            .where(
                EventRecord.data_source_id.in_(sources),
                EventRecord.provider_metadata["provenance"].astext == provenance,
            )
            .returning(EventRecord.data_source_id, EventRecord.category)
        ).all()

        if records:
            data_type_coverage_repository.refresh_events(
                db_session, {(user_id, MANUAL_PROVIDER, category) for _, category in records}
            )
        if series_sources:
            manual_series_left = db_session.scalar(
                select(
                    exists().where(
                        SeriesSample.data_source_id.in_(
                            select(DataSource.id).where(
                                DataSource.user_id == user_id, DataSource.provider == ProviderName.MANUAL
                            )
                        )
                    )
                )
            )
            manual_records_left = db_session.scalar(
                select(
                    exists().where(
                        EventRecord.data_source_id.in_(
                            select(DataSource.id).where(
                                DataSource.user_id == user_id, DataSource.provider == ProviderName.MANUAL
                            )
                        )
                    )
                )
            )
            if not manual_series_left and not manual_records_left:
                data_type_coverage_repository.delete_for_provider(db_session, user_id, MANUAL_PROVIDER)
        db_session.commit()

        touched = sorted({*series_sources, *(source for source, _ in records)}, key=str)
        self.logger.info(
            "Withdrew a manual import",
            provider=MANUAL_PROVIDER,
            action="manual_withdraw",
            user_id=str(user_id),
            provenance=provenance,
            connection_id=str(connection_id) if connection_id else None,
            series_rows_deleted=len(series_sources),
            records_deleted=len(records),
            data_source_ids=[str(t) for t in touched],
        )
        return ManualWithdrawResult(
            provenance=provenance,
            series_rows_deleted=len(series_sources),
            records_deleted=len(records),
            data_source_ids=touched,
        )


manual_import_service = ManualImportService(log=get_logger(__name__))
