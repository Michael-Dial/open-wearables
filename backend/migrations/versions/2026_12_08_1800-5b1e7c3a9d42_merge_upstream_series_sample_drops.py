"""merge upstream series_sample drops into fork

Joins the fork's device_history clock_timestamp default (e4b9c2d7a1f3) with upstream's
series_sample id and is_daily_total drops (bad2e0ed50a3, 020b44b2a5a2). No schema change.

Revision ID: 5b1e7c3a9d42
Revises: e4b9c2d7a1f3, 020b44b2a5a2

"""

from typing import Sequence, Union

# revision identifiers, used by Alembic.
revision: str = "5b1e7c3a9d42"
down_revision: Union[str, tuple[str, ...], None] = ("e4b9c2d7a1f3", "020b44b2a5a2")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
