"""keep the showing's start time on the order

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('orders', sa.Column('showing_starts_at', sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "UPDATE orders SET showing_starts_at = s.starts_at FROM showings s WHERE s.id = orders.showing_id"
    )
    op.alter_column('orders', 'showing_starts_at', nullable=False)


def downgrade() -> None:
    op.drop_column('orders', 'showing_starts_at')
