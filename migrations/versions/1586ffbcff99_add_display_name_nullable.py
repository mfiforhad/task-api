"""add display_name nullable

Revision ID: 1586ffbcff99
Revises: 0b293180dcaf
Create Date: 2026-11-25 06:48:25.983197

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '1586ffbcff99'
down_revision: Union[str, Sequence[str], None] = '0b293180dcaf'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema - add nullable display_name column."""
    op.add_column(
        "users",
        sa.Column("display_name", sa.String(length=100), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema - remove display_name column."""
    op.drop_column("users", "display_name")
