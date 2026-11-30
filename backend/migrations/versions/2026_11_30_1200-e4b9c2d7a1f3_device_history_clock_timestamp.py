"""device history clock timestamp

device_history.created_at defaulted to now(), the start of the transaction, so the
events one request writes (a detection and the link that follows it, say) shared one
timestamp and the history's "newest first" order among them was arbitrary. The default
becomes clock_timestamp(), the moment each row is written. Existing rows are unchanged.

Revision ID: e4b9c2d7a1f3
Revises: 5d2e8a1c7b90

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e4b9c2d7a1f3"
down_revision: Union[str, None] = "5d2e8a1c7b90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column("device_history", "created_at", server_default=sa.text("clock_timestamp()"))


def downgrade() -> None:
    op.alter_column("device_history", "created_at", server_default=sa.text("now()"))
