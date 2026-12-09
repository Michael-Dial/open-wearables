from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Path, Query, status

from app.database import DbSession
from app.schemas.enums import AccountType
from app.schemas.manual_import import (
    ManualAccount,
    ManualAccountEnsure,
    ManualSeriesImport,
    ManualSeriesImportResult,
    ManualSleepImportResult,
    ManualSleepStagesImport,
    ManualWithdrawResult,
)
from app.services import ApiKeyDep
from app.services.manual_import_service import (
    ManualConnectionAmbiguousError,
    ManualConnectionNotFoundError,
    manual_import_service,
)

router = APIRouter()


@router.post("/users/{user_id}/import/manual/sleep-stages")
def import_manual_sleep_stages(
    user_id: UUID,
    payload: ManualSleepStagesImport,
    db: DbSession,
    _api_key: ApiKeyDep,
) -> ManualSleepImportResult:
    """Import one scored night from a reference instrument that has no provider.

    For PSG exports, Kubios outputs and EEG headband files: the stages land as one
    sleep record with `sleep_stage_intervals`, exactly as a night relayed through
    Apple Health is stored, on the user's `manual` connection (created with
    `account_type` `reference` if there is none) and under a data source named by
    `device_label`. Read it back with `/users/{user_id}/events/sleep?include=stages`.

    The instrument's stage labels are kept verbatim (`vendor_stage`); a label that is
    not one of OW's words is filed with `stage` = `unknown` and no totals, because
    folding N1/N2/N3 to light/deep is the consumer's rule. Re-importing the same
    night (same `external_id`, or the same label and start when none is given)
    replaces the record. Two instruments scoring one night are two records.

    400 when the body is inconsistent; 404 when `connection_id` is not a manual
    connection of this user; 409 when none is named and the user holds several
    manual accounts but not exactly one classified `reference`.
    """
    try:
        return manual_import_service.import_sleep_stages(db, user_id, payload)
    except ManualConnectionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ManualConnectionAmbiguousError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/users/{user_id}/import/manual/series")
def import_manual_series(
    user_id: UUID,
    payload: ManualSeriesImport,
    db: DbSession,
    _api_key: ApiKeyDep,
) -> ManualSeriesImportResult:
    """Import time-series samples from a reference instrument that has no provider.

    Rows go through the same upsert every provider uses, keyed on (data source,
    series type, instant to the microsecond), so sending a file twice changes nothing,
    a corrected value replaces the old one, and two beats in one second are two rows.

    A write that names its `device` (an instrument read over Bluetooth that stated its
    maker, model, serial and firmware) is filed by the serial: one unit is one data
    source and one registry device, and a second unit of the same model is another.
    `writing_app` and `collection` are stored on every row and read back as
    `provenance.writing_app` and `provenance.collection`; the `provenance` tag reads back
    as `provenance.import_batch` and withdraws the whole write
    (`DELETE /users/{user_id}/import/manual/provenance/{tag}`). They read back from `/users/{user_id}/timeseries`
    and the bulk export with `route` `manual.samples`, or `manual.windows` when
    `interval_seconds` was given, which is also stored on each row.

    404 when `connection_id` is not a manual connection of this user; 409 when
    none is named and the user holds several manual accounts but not exactly one
    classified `reference`.
    """
    try:
        return manual_import_service.import_series(db, user_id, payload)
    except ManualConnectionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ManualConnectionAmbiguousError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.put("/users/{user_id}/import/manual/accounts/{account_type}")
def ensure_manual_account(
    user_id: UUID,
    account_type: AccountType,
    db: DbSession,
    _api_key: ApiKeyDep,
    payload: ManualAccountEnsure | None = None,
) -> ManualAccount:
    """The user's `manual` account of one classification, created if there is none.

    For records with no provider that are not a reference: a device the participant
    wears, recorded live by a study's own app, is a device under test (`validation`),
    and filing it under the `reference` account would score it as the criterion. Ensure
    its account here, then name it as `connection_id` on every import. Idempotent: one
    account per classification, found again on every call. A caller that needs this
    account checks for the route first; an instance without it answers 404 or 405, and
    writes nothing.
    """
    connection, created = manual_import_service.ensure_account(
        db, user_id, account_type, payload.account_label if payload else None
    )
    return ManualAccount(
        connection_id=connection.id,
        account_type=connection.account_type,
        account_label=connection.account_label,
        created=created,
    )


@router.delete("/users/{user_id}/import/manual/provenance/{provenance}")
def withdraw_manual_import(
    user_id: UUID,
    provenance: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9._:-]{0,63}$")],
    db: DbSession,
    _api_key: ApiKeyDep,
    connection_id: Annotated[UUID | None, Query(description="Only this manual account.")] = None,
) -> ManualWithdrawResult:
    """Withdraw a manual import: delete every row and record this user's manual accounts hold under the tag.

    The tag is the `provenance` the import was sent with (reads show it as `provenance.import_batch`). Only
    the user's `manual` data sources are searched, so a provider's own data never matches; `connection_id`
    narrows the search to one manual account. The data sources themselves are kept. Withdrawing a tag that
    matches nothing deletes nothing and answers with zero counts, so a caller may repeat it.

    404 when the user is unknown, or `connection_id` is not a manual connection of this user.
    """
    try:
        return manual_import_service.withdraw(db, user_id, provenance, connection_id)
    except ManualConnectionNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
