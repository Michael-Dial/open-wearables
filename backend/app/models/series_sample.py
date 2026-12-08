from datetime import datetime

from sqlalchemy import SmallInteger, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database import BaseDbModel
from app.mappings import (
    FKDataSource,
    FKSeriesTypeDefinition,
    json_object,
    numeric_unbounded,
    str_10,
    str_100,
)


class SeriesSample(BaseDbModel):
    """Unified time-series data points for device metrics (heart rate, steps, energy, etc.)."""

    __tablename__ = "series_sample"
    __table_args__ = (
        UniqueConstraint(
            "data_source_id",
            "series_type_definition_id",
            "recorded_at",
            name="uq_series_sample_source_type_time",
        ),
    )
    # No primary key in the table: the unique key identifies a row, the ORM maps it as one.
    __mapper_args__ = {"primary_key": ("data_source_id", "series_type_definition_id", "recorded_at")}

    external_id: Mapped[str_100 | None]
    data_source_id: Mapped[FKDataSource]
    recorded_at: Mapped[datetime]
    zone_offset: Mapped[str_10 | None]
    window_seconds: Mapped[int | None]
    value: Mapped[numeric_unbounded]
    series_type_definition_id: Mapped[FKSeriesTypeDefinition]
    # Per-sample metadata exactly as the platform sent it, or NULL when it sent none.
    #
    # On HealthKit this is where a heart-rate sample's provenance lives: the Bluetooth
    # peripheral that produced it and where on the body it was measured. Nothing else on
    # the row distinguishes a chest strap from a wrist sensor when both arrive through
    # one writing app on one phone.
    #
    # Raw and uninterpreted on purpose. Keys differ per platform and per writer, and the
    # iOS SDK stringifies values on the way out ("70 count/min"), so anything typed has
    # to be derived from this rather than replace it.
    provider_metadata: Mapped[json_object | None]
    # Which feed wrote this row (app/schemas/enums/sample_route.py), or NULL for a row
    # written before routes existed. One provider can have several feeds for one series
    # - a watch's workout trace and its all-day monitoring - that resolve to the same
    # data source and the same key, so the source alone cannot say which one a second
    # came from. It also ranks the feeds: a lower-ranked one never overwrites a higher.
    route_id: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
