"""initial schema

Revision ID: 0001
Revises: 
Create Date: 2026-12-16 18:46:32.902262
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '0001'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('halls',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('cinema_name', sa.String(length=100), nullable=False),
    sa.Column('location', sa.String(length=100), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('timezone', sa.String(length=64), server_default='Asia/Jerusalem', nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_halls')),
    sa.UniqueConstraint('cinema_name', 'number', name=op.f('uq_halls_cinema_name_number'))
    )
    op.create_table('movies',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('duration_minutes', sa.Integer(), nullable=False),
    sa.CheckConstraint('duration_minutes > 0', name=op.f('ck_movies_duration_positive')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_movies'))
    )
    op.create_table('users',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('username', sa.String(length=32), nullable=False),
    sa.Column('password_hash', sa.String(length=256), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_users')),
    sa.UniqueConstraint('username', name=op.f('uq_users_username'))
    )
    op.create_table('seats',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('hall_id', sa.Integer(), nullable=False),
    sa.Column('row_label', sa.String(length=2), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('label', sa.String(length=8), nullable=False),
    sa.CheckConstraint('number > 0', name=op.f('ck_seats_number_positive')),
    sa.ForeignKeyConstraint(['hall_id'], ['halls.id'], name=op.f('fk_seats_hall_id_halls'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_seats')),
    sa.UniqueConstraint('hall_id', 'label', name=op.f('uq_seats_hall_id_label'))
    )
    op.create_table('showings',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('movie_id', sa.String(length=32), nullable=False),
    sa.Column('hall_id', sa.Integer(), nullable=False),
    sa.Column('starts_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('price_per_seat', sa.Numeric(precision=8, scale=2), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.CheckConstraint('price_per_seat >= 0', name=op.f('ck_showings_price_not_negative')),
    sa.ForeignKeyConstraint(['hall_id'], ['halls.id'], name=op.f('fk_showings_hall_id_halls')),
    sa.ForeignKeyConstraint(['movie_id'], ['movies.id'], name=op.f('fk_showings_movie_id_movies')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_showings'))
    )
    op.create_index(op.f('ix_showings_hall_id'), 'showings', ['hall_id'], unique=False)
    op.create_index(op.f('ix_showings_movie_id'), 'showings', ['movie_id'], unique=False)
    op.create_index(op.f('ix_showings_starts_at'), 'showings', ['starts_at'], unique=False)
    op.create_table('orders',
    sa.Column('id', sa.String(length=32), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('showing_id', sa.String(length=32), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('passenger_name', sa.String(length=200), nullable=True),
    sa.Column('contact_email', sa.String(length=320), nullable=True),
    sa.Column('payment_token', sa.String(length=200), nullable=True),
    sa.Column('total_price', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('hold_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('PENDING', 'CONFIRMED', 'CANCELLED', 'EXPIRED')", name=op.f('ck_orders_status')),
    sa.CheckConstraint('total_price >= 0', name=op.f('ck_orders_total_not_negative')),
    sa.ForeignKeyConstraint(['showing_id'], ['showings.id'], name=op.f('fk_orders_showing_id_showings')),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_orders_user_id_users')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_orders')),
    sa.UniqueConstraint('id', 'showing_id', name=op.f('uq_orders_id_showing_id'))
    )
    op.create_index(op.f('ix_orders_showing_id'), 'orders', ['showing_id'], unique=False)
    op.create_index(op.f('ix_orders_user_id'), 'orders', ['user_id'], unique=False)
    op.create_table('holds',
    sa.Column('showing_id', sa.String(length=32), nullable=False),
    sa.Column('seat_id', sa.Integer(), nullable=False),
    sa.Column('order_id', sa.String(length=32), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint('(order_id IS NULL) = (expires_at IS NULL)', name=op.f('ck_holds_demo_hold_is_permanent')),
    sa.ForeignKeyConstraint(['order_id'], ['orders.id'], name=op.f('fk_holds_order_id_orders'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['seat_id'], ['seats.id'], name=op.f('fk_holds_seat_id_seats')),
    sa.ForeignKeyConstraint(['showing_id'], ['showings.id'], name=op.f('fk_holds_showing_id_showings'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('showing_id', 'seat_id', name=op.f('pk_holds'))
    )
    op.create_index(op.f('ix_holds_order_id'), 'holds', ['order_id'], unique=False)
    op.create_table('order_seats',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('order_id', sa.String(length=32), nullable=False),
    sa.Column('showing_id', sa.String(length=32), nullable=False),
    sa.Column('seat_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.CheckConstraint("status IN ('HELD', 'SOLD', 'RELEASED')", name=op.f('ck_order_seats_status')),
    sa.ForeignKeyConstraint(['order_id', 'showing_id'], ['orders.id', 'orders.showing_id'], name='fk_order_seats_order', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['seat_id'], ['seats.id'], name=op.f('fk_order_seats_seat_id_seats')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_order_seats')),
    sa.UniqueConstraint('order_id', 'seat_id', name=op.f('uq_order_seats_order_id_seat_id'))
    )
    op.create_index('uq_order_seats_sold_seat', 'order_seats', ['showing_id', 'seat_id'], unique=True, postgresql_where=sa.text("status = 'SOLD'"))


def downgrade() -> None:
    op.drop_index('uq_order_seats_sold_seat', table_name='order_seats', postgresql_where=sa.text("status = 'SOLD'"))
    op.drop_table('order_seats')
    op.drop_index(op.f('ix_holds_order_id'), table_name='holds')
    op.drop_table('holds')
    op.drop_index(op.f('ix_orders_user_id'), table_name='orders')
    op.drop_index(op.f('ix_orders_showing_id'), table_name='orders')
    op.drop_table('orders')
    op.drop_index(op.f('ix_showings_starts_at'), table_name='showings')
    op.drop_index(op.f('ix_showings_movie_id'), table_name='showings')
    op.drop_index(op.f('ix_showings_hall_id'), table_name='showings')
    op.drop_table('showings')
    op.drop_table('seats')
    op.drop_table('users')
    op.drop_table('movies')
    op.drop_table('halls')
