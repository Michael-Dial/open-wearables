#!/usr/bin/env python3
"""Delete events stored twice: once under a source with no account, again under the account's source.

Fork only. Before data sources carried their account (user_connection_id), a provider's events were
stored under a source without one. A later historical sync through the account stored the same
events again under the account's source, so a night or workout from that time exists twice: in
"all sources" views it counts twice, and the two copies can carry different device labels.

A copy is deleted only when it has an exact twin: the same user, provider, category and
external_id, where the copy's source has no account and the twin's source has one. Provider ids
are scoped to the provider account that issued them, so the twin is the same record, not a
look-alike. The account's copy is kept (the newest, should there be several); scores, details and
session aggregates the keeper lacks move onto it from the copy first, the rest cascade with it.
Coverage is refreshed and the days of the deleted copies are queued for the rollup.

Records without an external_id, and the samples of the source without an account, are not
touched: neither can be matched to a twin exactly.

Not run at startup. Dry run by default; pass --apply to delete.

Usage (inside the app container):
    uv run python scripts/data_migrations/dedupe_connectionless_twins.py           # dry run
    uv run python scripts/data_migrations/dedupe_connectionless_twins.py --apply
"""

import argparse
from collections.abc import Sequence

from sqlalchemy import Row, TextClause, text
from sqlalchemy.orm import Session

from app.database import engine
from app.integrations.rollup_queue import mark_dirty_days
from app.repositories.data_type_coverage_repository import data_type_coverage_repository
from app.repositories.event_record_repository import local_days

_BATCH_SIZE = 1_000

_TWINS = text("""
    WITH keepers AS (
        SELECT DISTINCT ON (ds.user_id, ds.provider, e.category, e.external_id)
               e.id, ds.user_id, ds.provider, e.category, e.external_id
        FROM event_record e
        JOIN data_source ds ON ds.id = e.data_source_id
        WHERE e.external_id IS NOT NULL AND ds.user_connection_id IS NOT NULL
        ORDER BY ds.user_id, ds.provider, e.category, e.external_id, e.created_at DESC, e.id DESC
    )
    SELECT e.id, k.id AS keeper_id, e.data_source_id, e.category, e.external_id,
           e.start_datetime, e.end_datetime, e.zone_offset, ds.user_id, ds.provider
    FROM event_record e
    JOIN data_source ds ON ds.id = e.data_source_id AND ds.user_connection_id IS NULL
    JOIN keepers k ON k.user_id = ds.user_id AND k.provider = ds.provider
                  AND k.category = e.category AND k.external_id = e.external_id
    WHERE e.external_id IS NOT NULL
    ORDER BY ds.provider, e.category, e.start_datetime
""")

_PAIRS = "unnest(CAST(:ids AS uuid[]), CAST(:keepers AS uuid[])) WITH ORDINALITY AS p(id, keeper_id, rank)"

_MOVE_SCORES = text(f"""
    UPDATE health_score h SET event_record_id = c.keeper_id
    FROM (
        SELECT DISTINCT ON (p.keeper_id, x.provider, x.category) x.id, p.keeper_id
        FROM {_PAIRS} JOIN health_score x ON x.event_record_id = p.id
        WHERE NOT EXISTS (
            SELECT 1 FROM health_score k
            WHERE k.event_record_id = p.keeper_id AND k.provider = x.provider AND k.category = x.category
        )
        ORDER BY p.keeper_id, x.provider, x.category, p.rank
    ) c
    WHERE h.id = c.id
""")

_MOVE_AGGREGATES = text(f"""
    UPDATE event_record_aggregate a SET record_id = c.keeper_id
    FROM (
        SELECT DISTINCT ON (p.keeper_id, x.series_type_definition_id, x.computed_by) x.id, p.keeper_id
        FROM {_PAIRS} JOIN event_record_aggregate x ON x.record_id = p.id
        WHERE NOT EXISTS (
            SELECT 1 FROM event_record_aggregate k
            WHERE k.record_id = p.keeper_id AND k.series_type_definition_id = x.series_type_definition_id
              AND k.computed_by = x.computed_by
        )
        ORDER BY p.keeper_id, x.series_type_definition_id, x.computed_by, p.rank
    ) c
    WHERE a.id = c.id
""")


def _move_details(table: str) -> TextClause:
    return text(f"""
        UPDATE {table} d SET record_id = c.keeper_id
        FROM (
            SELECT DISTINCT ON (p.keeper_id) p.id, p.keeper_id
            FROM {_PAIRS} JOIN {table} x ON x.record_id = p.id
            WHERE NOT EXISTS (SELECT 1 FROM {table} k WHERE k.record_id = p.keeper_id)
            ORDER BY p.keeper_id, p.rank
        ) c
        WHERE d.record_id = c.id
    """)


_MOVE_DETAILS = (_move_details("workout_details"), _move_details("sleep_details"))

_DELETE = text("DELETE FROM event_record WHERE id = ANY(CAST(:ids AS uuid[])) RETURNING id")


def _remove(db: Session, rows: Sequence[Row]) -> int:
    params = {"ids": [row.id for row in rows], "keepers": [row.keeper_id for row in rows]}
    for statement in (_MOVE_SCORES, _MOVE_AGGREGATES, *_MOVE_DETAILS):
        db.execute(statement, params)
    deleted = len(db.execute(_DELETE, params).fetchall())
    data_type_coverage_repository.refresh_events(db, {(row.user_id, row.provider, row.category) for row in rows})
    mark_dirty_days(
        db,
        [
            day
            for row in rows
            for day in local_days(row.data_source_id, row.start_datetime, row.end_datetime, row.zone_offset)
        ],
    )
    db.commit()
    return deleted


def dedupe_twins(db: Session, *, apply: bool) -> int:
    """Commits after each batch when applying. Returns the number of copies found."""
    rows = db.execute(_TWINS).fetchall()
    if not rows:
        print("No events stored twice across a source without an account - nothing to do.")
        return 0

    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        key = (str(row.provider), str(row.category))
        counts[key] = counts.get(key, 0) + 1
    print(f"Copies under a source without an account, with a twin under the account: {len(rows)}")
    for (provider, category), count in sorted(counts.items()):
        print(f"  {provider:<16} {category:<10} {count}")

    if not apply:
        print("\nDry run - no changes made. Pass --apply to delete them.")
        return len(rows)

    deleted = sum(_remove(db, rows[i : i + _BATCH_SIZE]) for i in range(0, len(rows), _BATCH_SIZE))
    print(f"\nDeleted {deleted} event(s).")
    return len(rows)


def main(apply: bool) -> None:
    with engine.connect() as connection, Session(bind=connection) as db:
        dedupe_twins(db, apply=apply)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Delete the copies (default: dry run)")
    main(apply=parser.parse_args().apply)
