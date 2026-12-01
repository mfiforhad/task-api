"""backfill display_name from email

Revision ID: 40fbcc91d2de
Revises: 1586ffbcff99
Create Date: 2026-11-25 06:48:55.470858

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '40fbcc91d2de'
down_revision: Union[str, Sequence[str], None] = '1586ffbcff99'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Backfill display_name from email in batches to avoid long locks."""
    conn = op.get_bind()
    batch_size = 10000
    while True:
        result = conn.execute(
            sa.text(
                """
                UPDATE users
                SET display_name = split_part(email, '@', 1)
                WHERE display_name IS NULL
                AND id IN (
                    SELECT id FROM users
                    WHERE display_name IS NULL
                    ORDER BY id
                    LIMIT :batch_size
                )
                """
            ).bindparams(batch_size=batch_size)
        )
        if result.rowcount == 0:
            break


def downgrade() -> None:
    """Downgrade - clear display_name values (cannot perfectly reverse)."""
    conn = op.get_bind()
    conn.execute(sa.text("UPDATE users SET display_name = NULL"))
