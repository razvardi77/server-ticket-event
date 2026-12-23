"""do not keep payment tokens

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-23
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("UPDATE orders SET payment_token = NULL WHERE status <> 'PENDING'")
    # Stored replies from before this change may contain a token too.
    op.execute(
        "UPDATE idempotency_keys SET response_body = jsonb_set(response_body, '{paymentToken}', 'null') "
        "WHERE jsonb_exists(response_body, 'paymentToken')"
    )
    op.create_check_constraint(
        op.f('ck_orders_token_only_while_pending'), 'orders', "payment_token IS NULL OR status = 'PENDING'"
    )
    op.drop_column('payments', 'payment_token')


def downgrade() -> None:
    # The dropped tokens are gone for good; old rows get a placeholder.
    op.add_column(
        'payments', sa.Column('payment_token', sa.String(length=200), nullable=False, server_default='removed')
    )
    op.alter_column('payments', 'payment_token', server_default=None)
    op.drop_constraint(op.f('ck_orders_token_only_while_pending'), 'orders', type_='check')
