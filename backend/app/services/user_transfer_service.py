"""Copy one user, with everything recorded for them, from one OW instance to another.

The export is every row that belongs to the user, table by table, with its own ids;
the import writes those rows into another instance under the same ids. So whatever
points into OW from outside (a hub's link to a user, a night's ``data_source_id``)
stays valid after the move, and the copy is the source's data rather than a
re-derivation of it.

What this deliberately does not carry:

- **Vendor OAuth tokens.** ``access_token``, ``refresh_token`` and
  ``token_expires_at`` are dropped, and a connection that held one arrives
  ``expired``: the participant signs in to the vendor again on the target, and the
  OAuth callback updates that same connection (matched by the vendor's account id).
  A token is a live credential bound to the source's vendor app, and two instances
  refreshing one token invalidate each other's. Token-less connections (phone SDK,
  manual) keep their status; a phone's first upload reactivates an SDK connection.
- **OW's own SDK refresh tokens and invitation codes** (``refresh_token``,
  ``user_invitation_code`` tables): issued by and for the source.
- **Who created the user** (``created_by_api_key_id``, ``created_by_developer_id``):
  ids of the source's developers and keys. ``created_by_label`` is kept.

Rows already on the target are skipped, never overwritten, so an import can be
re-run to pick up what the source wrote since. A row the target refuses because a
*different* row already holds one of its unique values (the user's personal record
under another id, say) is counted as ``displaced``; a sample has no id, so one already
there under its source, type and second is simply present; rows that hang off a displaced row are dropped
(``orphaned``) or have that reference cleared, as the foreign key's ``ON DELETE``
says. The user row itself displaced, by another user with the same
``external_user_id``, stops the import before anything else is written: that is a
different person on the target, and merging into them would misfile every row.

Both instances must have the same columns in every table carried. The export states
them and the import refuses a mismatch by name, before writing, instead of
guessing a mapping. Series types are the one exception that is mapped: their ids are
per-instance integers, so the export names each by code and the import translates.
"""

import json
import zlib
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import Column, Engine, ForeignKey, Table, literal_column, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.database import BaseDbModel
from app.integrations.redis_client import get_redis_client
from app.schemas.auth.connection_status import ConnectionStatus
from app.utils.exceptions import ConflictError, ResourceNotFoundError, UpstreamError

FORMAT = "ow-user-export"
FORMAT_VERSION = 1

# Tables that belong to a user but are not carried, with why. Every table with a
# foreign-key path to `user` is either carried or named here; a test holds that, so a
# table added later is a decision, not a silent omission.
EXCLUDED_TABLES: dict[str, str] = {
    "refresh_token": "OW's own SDK refresh tokens, issued by the source instance",
    "user_invitation_code": "invitation codes, issued by the source instance",
}

# Columns not carried, by table. They are written as NULL on the target.
DROPPED_COLUMNS: dict[str, frozenset[str]] = {
    "user": frozenset({"created_by_api_key_id", "created_by_developer_id"}),
    "user_connection": frozenset({"access_token", "refresh_token", "token_expires_at"}),
}

_SERIES_TYPE_TABLE = "series_type_definition"
_ROWS_PER_LINE = 1000
_INSERT_BATCH = 5000
_MAX_PARAMETERS = 60_000


class TransferRefusedError(ConflictError):
    """The stream does not fit this instance; the table in progress, and every later one, was not written."""


class TransferIncompleteError(UpstreamError):
    """The stream ended before its footer: what arrived was written, and a re-run completes it."""


# ---------------------------------------------------------------------------
# Which tables, in which order, selected how


def _metadata_tables() -> dict[str, Table]:
    return dict(BaseDbModel.metadata.tables)


def _user_scoped_tables() -> list[Table]:
    """Every table with a foreign-key path to `user`, `user` first, parents before children."""
    tables = _metadata_tables()
    scoped: set[str] = {"user"}
    changed = True
    while changed:
        changed = False
        for table in tables.values():
            if table.name in scoped:
                continue
            if any(fk.column.table.name in scoped for fk in table.foreign_keys):
                scoped.add(table.name)
                changed = True
    return [t for t in BaseDbModel.metadata.sorted_tables if t.name in scoped]


def carried_tables() -> list[Table]:
    """The tables an export carries, in an order that inserts parents before children."""
    return [t for t in _user_scoped_tables() if t.name not in EXCLUDED_TABLES]


def _owner_fk(table: Table, carried: set[str]) -> ForeignKey | None:
    """The foreign key that ties a row to the user: `user_id` when it has one, else its parent."""
    fks = [fk for fk in table.foreign_keys if fk.column.table.name in carried or fk.column.table.name == "user"]
    for fk in fks:
        if fk.column.table.name == "user":
            return fk
    # Prefer a NOT NULL reference: a nullable one would miss rows that leave it empty.
    fks.sort(key=lambda fk: 1 if fk.parent.nullable else 0)
    return fks[0] if fks else None


def _ids_query(table: Table, user_id: UUID, carried: dict[str, Table]) -> Any:
    """A SELECT of the rows of `table` that belong to `user_id`."""
    if table.name == "user":
        return select(table).where(table.c.id == user_id)
    fk = _owner_fk(table, set(carried))
    if fk is None:
        raise RuntimeError(f"{table.name} has no path to user")
    if fk.column.table.name == "user":
        return select(table).where(fk.parent == user_id)
    parent = carried[fk.column.table.name]
    parent_ids = _ids_query(parent, user_id, carried).with_only_columns(fk.column)
    return select(table).where(fk.parent.in_(parent_ids.scalar_subquery()))


# ---------------------------------------------------------------------------
# Values on the wire


def _encode(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str, dict, list)):
        return value
    if isinstance(value, (UUID, Decimal)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if hasattr(value, "value"):  # an enum member
        return value.value
    raise TypeError(f"cannot export a value of type {type(value).__name__}")


def _decoder(column: Column) -> Callable[[Any], Any]:
    name = type(column.type).__name__
    if name == "UUID":
        return lambda v: None if v is None else UUID(v)
    if name == "DateTime":
        return lambda v: None if v is None else datetime.fromisoformat(v)
    if name == "Date":
        return lambda v: None if v is None else date.fromisoformat(v)
    if name == "Numeric":
        return lambda v: None if v is None else Decimal(v)
    return lambda v: v


def _exported_columns(table: Table) -> list[str]:
    dropped = DROPPED_COLUMNS.get(table.name, frozenset())
    return [c.name for c in table.columns if c.name not in dropped]


# ---------------------------------------------------------------------------
# Export


def _alembic_revision(db: Session) -> str | None:
    try:
        with db.begin_nested():
            return db.execute(text("select version_num from alembic_version")).scalar()
    except Exception:
        return None


def iter_export_lines(db: Session, user_id: UUID) -> Iterator[dict[str, Any]]:
    """Every row of the user, as NDJSON objects: header, per table its columns, rows and count, footer.

    The user is looked up before this returns, so a missing one is a 404 and not a
    broken stream. Give it a session in a REPEATABLE READ transaction and the tables
    agree with each other while the source keeps syncing.
    """
    tables = carried_tables()
    by_name = {t.name: t for t in tables}
    if db.execute(_ids_query(by_name["user"], user_id, by_name)).first() is None:
        raise ResourceNotFoundError("user", user_id)
    return _iter_export_lines(db, user_id, tables, by_name)


def _iter_export_lines(
    db: Session, user_id: UUID, tables: list[Table], by_name: dict[str, Table]
) -> Iterator[dict[str, Any]]:

    series_types = {
        str(row.id): row.code
        for row in db.execute(
            select(_metadata_tables()[_SERIES_TYPE_TABLE].c.id, _metadata_tables()[_SERIES_TYPE_TABLE].c.code)
        )
    }
    connections = _metadata_tables()["user_connection"]
    tokened = [
        str(i)
        for i in db.execute(
            select(connections.c.id).where(
                connections.c.user_id == user_id,
                (connections.c.access_token.is_not(None)) | (connections.c.refresh_token.is_not(None)),
            )
        ).scalars()
    ]
    yield {
        "kind": "header",
        "format": FORMAT,
        "version": FORMAT_VERSION,
        "user_id": str(user_id),
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "alembic_revision": _alembic_revision(db),
        "series_types": series_types,
        "connections_with_vendor_tokens": tokened,
        "dropped_columns": {k: sorted(v) for k, v in DROPPED_COLUMNS.items()},
        "excluded_tables": EXCLUDED_TABLES,
    }
    counts: dict[str, int] = {}
    for table in tables:
        columns = _exported_columns(table)
        yield {"kind": "table", "table": table.name, "columns": columns}
        query = _ids_query(table, user_id, by_name).with_only_columns(*[table.c[c] for c in columns])
        count = 0
        batch: list[list[Any]] = []
        for row in db.execute(query.execution_options(yield_per=_ROWS_PER_LINE)):
            batch.append([_encode(v) for v in row])
            if len(batch) >= _ROWS_PER_LINE:
                yield {"kind": "rows", "table": table.name, "rows": batch}
                count += len(batch)
                batch = []
        if batch:
            yield {"kind": "rows", "table": table.name, "rows": batch}
            count += len(batch)
        counts[table.name] = count
        yield {"kind": "end", "table": table.name, "count": count}
    yield {"kind": "footer", "counts": counts}


def iter_export_gzip(lines: Iterable[dict[str, Any]]) -> Iterator[bytes]:
    """The NDJSON lines, gzip-compressed, in chunks a streamed response can send as they come."""
    compressor = zlib.compressobj(wbits=31)
    for line in lines:
        chunk = compressor.compress(json.dumps(line, separators=(",", ":")).encode() + b"\n")
        if chunk:
            yield chunk
    yield compressor.flush()


def iter_gunzip_lines(chunks: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    """The inverse of `iter_export_gzip`, reading as the bytes arrive."""
    decompressor = zlib.decompressobj(wbits=31)
    pending = b""
    for chunk in chunks:
        pending += decompressor.decompress(chunk)
        *complete, pending = pending.split(b"\n")
        for raw in complete:
            if raw:
                yield json.loads(raw)
    pending += decompressor.flush()
    for raw in pending.split(b"\n"):
        if raw:
            yield json.loads(raw)


# ---------------------------------------------------------------------------
# Import


@dataclass
class TableResult:
    sent: int = 0
    inserted: int = 0
    already_present: int = 0
    displaced: int = 0
    orphaned: int = 0
    reference_cleared: int = 0


@dataclass
class ImportResult:
    user_id: str
    source_exported_at: str | None = None
    source_alembic_revision: str | None = None
    complete: bool = False
    tables: dict[str, TableResult] = field(default_factory=dict)
    connections_expired: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "source_exported_at": self.source_exported_at,
            "source_alembic_revision": self.source_alembic_revision,
            "complete": self.complete,
            "connections_expired": self.connections_expired,
            "tables": {name: vars(r) for name, r in self.tables.items()},
        }


class _Importer:
    def __init__(self, db: Session, progress: Callable[[ImportResult], None] | None) -> None:
        self.db = db
        self.progress = progress
        self.tables = {t.name: t for t in carried_tables()}
        self.result: ImportResult | None = None
        self.series_type_map: dict[int, int] = {}
        self.columns: list[str] = []
        self.decoders: list[Callable[[Any], Any]] = []
        self.current: Table | None = None
        # Ids of rows the target refused because another row holds one of their unique values.
        self.displaced: dict[str, set[Any]] = {}
        # Connections the source held a vendor token for, and which of them this run wrote.
        self.tokened: set[UUID] = set()
        self.inserted_connections: set[UUID] = set()

    # -- header and table checks, before anything is written

    def header(self, line: dict[str, Any]) -> None:
        if line.get("format") != FORMAT or line.get("version") != FORMAT_VERSION:
            raise TransferRefusedError(
                f"not an {FORMAT} v{FORMAT_VERSION} stream (got {line.get('format')!r} v{line.get('version')!r})"
            )
        self.result = ImportResult(
            user_id=line["user_id"],
            source_exported_at=line.get("exported_at"),
            source_alembic_revision=line.get("alembic_revision"),
        )
        series_table = _metadata_tables()[_SERIES_TYPE_TABLE]
        target = {code: id_ for id_, code in self.db.execute(select(series_table.c.id, series_table.c.code))}
        missing = sorted({code for code in line["series_types"].values() if code not in target})
        if missing:
            raise TransferRefusedError(f"series types the target does not define: {', '.join(missing)}")
        self.series_type_map = {int(src): target[code] for src, code in line["series_types"].items()}
        self.tokened = {UUID(i) for i in line.get("connections_with_vendor_tokens", [])}

    def table(self, line: dict[str, Any]) -> None:
        name = line["table"]
        table = self.tables.get(name)
        if table is None:
            raise TransferRefusedError(f"the target carries no table {name!r}")
        expected = _exported_columns(table)
        if sorted(line["columns"]) != sorted(expected):
            extra = sorted(set(line["columns"]) - set(expected))
            missing = sorted(set(expected) - set(line["columns"]))
            raise TransferRefusedError(
                f"{name}: the instances' columns differ (only on source: {extra or 'none'}; "
                f"only on target: {missing or 'none'}). Run the same OW version on both."
            )
        self.current = table
        self.columns = line["columns"]
        self.decoders = [_decoder(table.c[c]) for c in self.columns]
        assert self.result is not None
        self.result.tables[name] = TableResult()

    # -- rows

    def _row_dict(self, values: list[Any]) -> dict[str, Any]:
        assert self.current is not None
        row = {c: decode(v) for c, decode, v in zip(self.columns, self.decoders, values, strict=True)}
        for c in DROPPED_COLUMNS.get(self.current.name, frozenset()):
            row[c] = None
        if "series_type_definition_id" in row and row["series_type_definition_id"] is not None:
            row["series_type_definition_id"] = self.series_type_map[row["series_type_definition_id"]]
        return row

    def rows(self, line: dict[str, Any]) -> None:
        table = self.current
        assert table is not None
        assert self.result is not None
        if line["table"] != table.name:
            raise TransferRefusedError(f"rows for {line['table']} inside {table.name}")
        stats = self.result.tables[table.name]
        prepared: list[dict[str, Any]] = []
        for values in line["rows"]:
            stats.sent += 1
            row = self._row_dict(values)
            if not self._attach(table, row, stats):
                continue
            prepared.append(row)
        # A statement binds at most 65,535 parameters; a wide table gets fewer rows per INSERT.
        batch = max(1, min(_INSERT_BATCH, _MAX_PARAMETERS // len(table.columns)))
        for start in range(0, len(prepared), batch):
            self._insert(table, prepared[start : start + batch], stats)

    def _attach(self, table: Table, row: dict[str, Any], stats: TableResult) -> bool:
        """Drop or detach a row whose parent the target refused. False when it is dropped."""
        for fk in table.foreign_keys:
            parent = fk.column.table.name
            value = row.get(fk.parent.name)
            if value is None or value not in self.displaced.get(parent, ()):
                continue
            if fk.ondelete and fk.ondelete.upper() == "SET NULL" and fk.parent.nullable:
                row[fk.parent.name] = None
                stats.reference_cleared += 1
                continue
            stats.orphaned += 1
            return False
        return True

    def _insert(self, table: Table, rows: list[dict[str, Any]], stats: TableResult) -> None:
        if not rows:
            return
        pk = list(table.primary_key.columns)
        statement = pg_insert(table).values(rows).on_conflict_do_nothing()
        referenced = len(pk) == 1 and any(
            fk.column.table is table for other in self.tables.values() for fk in other.foreign_keys
        )
        if not referenced:
            # Counted from RETURNING: a multi-row INSERT through the session reports no rowcount.
            # A table without a primary key (series_sample) returns a constant per row written.
            returning = pk or [literal_column("1")]
            inserted = len(self.db.execute(statement.returning(*returning)).all())
            skipped = len(rows) - inserted
            stats.inserted += inserted
            # Without a parent role, a skipped row's cause does not matter downstream; tell
            # the two apart only when it is cheap, by the primary key.
            if skipped and len(pk) == 1:
                ids = [r[pk[0].name] for r in rows]
                present = self.db.execute(select(pk[0]).where(pk[0].in_(ids))).scalars().all()
                # Present ids include the ones just inserted.
                stats.already_present += len(present) - inserted
                stats.displaced += len(rows) - len(present)
            else:
                # Without a single-column primary key the conflicting unique key is the row's
                # identity (series_sample's source, type and second): the row is already there.
                stats.already_present += skipped
            return
        key = pk[0]
        returned = set(self.db.execute(statement.returning(key)).scalars().all())
        stats.inserted += len(returned)
        if table.name == "user_connection":
            self.inserted_connections.update(returned)
        skipped = [r[key.name] for r in rows if r[key.name] not in returned]
        if not skipped:
            return
        present = set(self.db.execute(select(key).where(key.in_(skipped))).scalars().all())
        stats.already_present += len(present)
        displaced = [i for i in skipped if i not in present]
        if displaced:
            stats.displaced += len(displaced)
            self.displaced.setdefault(table.name, set()).update(displaced)
            if table.name == "user":
                raise TransferRefusedError(
                    "the target already has a different user with this user's unique values "
                    "(external_user_id); nothing was imported"
                )

    def end(self, line: dict[str, Any]) -> None:
        assert self.result is not None
        assert self.current is not None
        stats = self.result.tables[self.current.name]
        if line["count"] != stats.sent:
            raise TransferIncompleteError(
                f"{self.current.name}: the source counted {line['count']} rows and {stats.sent} arrived"
            )
        if self.current.name == "user_connection":
            # In the same commit as the rows: a connection without its token never looks live.
            _expire_token_connections(self.db, self)
        self.db.commit()
        self.current = None
        if self.progress:
            self.progress(self.result)

    def footer(self, line: dict[str, Any]) -> None:
        assert self.result is not None
        sent = {name: r.sent for name, r in self.result.tables.items()}
        if sent != line["counts"]:
            raise TransferIncompleteError(f"tables or counts differ from the source's footer: {line['counts']}")
        self.result.complete = True


def _expire_token_connections(db: Session, importer: "_Importer") -> None:
    """Mark `expired` the connections that held a vendor token on the source and were written by this run.

    One already on the target is left alone: after a re-enrolment it holds the
    target's own live token, and a re-run must not undo that.
    """
    ids = importer.tokened & importer.inserted_connections
    if not ids:
        return
    table = _metadata_tables()["user_connection"]
    expired = db.execute(
        table.update()
        .where(table.c.id.in_(ids), table.c.status == ConnectionStatus.ACTIVE)
        .values(status=ConnectionStatus.EXPIRED)
        .returning(table.c.id)
    ).all()
    assert importer.result is not None
    importer.result.connections_expired = len(expired)


def import_lines(
    db: Session,
    lines: Iterable[dict[str, Any]],
    progress: Callable[[ImportResult], None] | None = None,
) -> ImportResult:
    """Write an export's rows into this instance, skipping any already here.

    Commits table by table, so a long import that is cut off keeps what it wrote and a
    re-run continues it. Raises `TransferRefusedError` before writing anything when the
    stream does not fit this instance, and `TransferIncompleteError` when it ends early.
    """
    importer = _Importer(db, progress)
    iterator = iter(lines)
    first = next(iterator, None)
    if first is None or first.get("kind") != "header":
        raise TransferRefusedError("the stream does not start with a header")
    importer.header(first)
    handlers = {"table": importer.table, "rows": importer.rows, "end": importer.end, "footer": importer.footer}
    try:
        for line in iterator:
            handler = handlers.get(line.get("kind"))
            if handler is None:
                raise TransferRefusedError(f"unknown line kind {line.get('kind')!r}")
            handler(line)
    except BaseException:
        # The table in progress is not kept: every table either lands whole or not at all.
        db.rollback()
        raise
    assert importer.result is not None
    if not importer.result.complete:
        raise TransferIncompleteError("the stream ended before its footer; re-run the import to complete it")
    return importer.result


# ---------------------------------------------------------------------------
# Reading a snapshot, and pulling from another instance


@contextmanager
def snapshot_session(db: Session) -> Generator[Session]:
    """A session that sees one moment of the database for as long as an export reads.

    The source keeps syncing while a large export streams; read at READ COMMITTED, a
    sample written after its data source was read would arrive without that data
    source, and the import would refuse it. Where the session is bound to an engine
    this opens a REPEATABLE READ transaction of its own; where it is already a
    connection (a test's transaction) it is used as it is.
    """
    bind = db.get_bind()
    if not isinstance(bind, Engine):
        yield db
        return
    connection = bind.connect().execution_options(isolation_level="REPEATABLE READ")
    session = Session(bind=connection)
    try:
        yield session
    finally:
        session.close()
        connection.close()


def iter_export_body(db: Session, user_id: UUID) -> Iterator[bytes]:
    """The gzip body of `GET /users/{user_id}/transfer-export`, read from one snapshot.

    The user is looked up first, on the request's session, so a missing one is a 404
    rather than a stream that breaks after its headers were sent.
    """
    iter_export_lines(db, user_id)

    def body() -> Iterator[bytes]:
        with snapshot_session(db) as snapshot:
            yield from iter_export_gzip(iter_export_lines(snapshot, user_id))

    return body()


def export_url(source_url: str, user_id: UUID) -> str:
    return f"{source_url.rstrip('/')}/api/v1/users/{user_id}/transfer-export"


def pull_user(
    db: Session,
    source_url: str,
    source_api_key: str,
    user_id: UUID,
    progress: Callable[[ImportResult], None] | None = None,
) -> ImportResult:
    """Stream one user's export from another instance straight into this one."""
    headers = {"X-Open-Wearables-API-Key": source_api_key}
    timeout = httpx.Timeout(connect=30.0, read=600.0, write=60.0, pool=30.0)
    with (
        httpx.Client(timeout=timeout, follow_redirects=False) as client,
        client.stream("GET", export_url(source_url, user_id), headers=headers) as response,
    ):
        if response.status_code != 200:
            raise UpstreamError(f"the source answered {response.status_code} to the export of user {user_id}")
        return import_lines(db, iter_gunzip_lines(response.iter_bytes()), progress)


# ---------------------------------------------------------------------------
# Job state, kept in Redis: a transfer is a one-off operation, not a record


_JOB_KEY = "user_transfer:{}"
_JOB_TTL_SECONDS = 30 * 24 * 3600


def save_job(job: dict[str, Any]) -> None:
    get_redis_client().set(_JOB_KEY.format(job["job_id"]), json.dumps(job), ex=_JOB_TTL_SECONDS)


def load_job(job_id: UUID) -> dict[str, Any] | None:
    raw = get_redis_client().get(_JOB_KEY.format(job_id))
    return json.loads(raw) if raw else None
