"""make display_name not null

Revision ID: 2f4c78e13aeb
Revises: 40fbcc91d2de
Create Date: 2026-11-25 06:49:27.956847

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2f4c78e13aeb'
down_revision: Union[str, Sequence[str], None] = '40fbcc91d2de'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Make display_name NOT NULL after backfill is complete."""
    conn = op.get_bind()
    # First verify all rows have display_name
    result = conn.execute(
        sa.text("SELECT COUNT(*) FROM users WHERE display_name IS NULL")
    )
    null_count = result.scalar()
    if null_count > 0:
        raise RuntimeError(f"Cannot make NOT NULL: {null_count} rows still have NULL display_name")

    op.alter_column("users", "display_name", nullable=False)


def downgrade() -> None:
    """Downgrade - make display_name nullable again."""
    op.alter_column("users", "display_name", nullable=True)
