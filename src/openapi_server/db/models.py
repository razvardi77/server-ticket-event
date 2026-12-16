"""SQLAlchemy models. The schema itself is owned by the Alembic migrations in
openapi_server/migrations; tests/test_db.py checks the two never drift apart.

How double booking is prevented
-------------------------------
* holds:       primary key (showing_id, seat_id) -> at most ONE hold row per seat.
* order_seats: partial unique index on (showing_id, seat_id) WHERE status = 'SOLD'
               -> at most ONE sale per seat, whatever the application code does.
* Every write that changes seat state first locks the showing row
  (SELECT ... FOR NO KEY UPDATE), so the "is this seat free?" check and the
  write that follows can't interleave with another request, even across
  uvicorn workers. The constraints above are the backstop if that ever fails.
"""

from datetime import datetime
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Deterministic constraint names, so migrations can refer to them.
NAMING = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

ORDER_STATUSES = ("PENDING", "CONFIRMED", "CANCELLED", "EXPIRED")
# HELD: in a PENDING order (the lock itself lives in `holds`)
# SOLD: paid for; RELEASED: the order was cancelled or expired
ORDER_SEAT_STATUSES = ("HELD", "SOLD", "RELEASED")

TZ = DateTime(timezone=True)


def _in(column: str, values) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(TZ)


class Movie(Base):
    __tablename__ = "movies"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    duration_minutes: Mapped[int] = mapped_column(Integer)

    __table_args__ = (CheckConstraint("duration_minutes > 0", name="duration_positive"),)


class Hall(Base):
    """One auditorium in one cinema branch."""

    __tablename__ = "halls"

    id: Mapped[int] = mapped_column(primary_key=True)
    cinema_name: Mapped[str] = mapped_column(String(100))
    location: Mapped[str] = mapped_column(String(100))
    number: Mapped[int] = mapped_column(Integer)
    # IANA zone the cinema is in; showing times are rendered in it.
    timezone: Mapped[str] = mapped_column(String(64), server_default="Asia/Jerusalem")

    seats: Mapped[List["Seat"]] = relationship(back_populates="hall")

    __table_args__ = (UniqueConstraint("cinema_name", "number"),)


class Seat(Base):
    __tablename__ = "seats"

    id: Mapped[int] = mapped_column(primary_key=True)
    hall_id: Mapped[int] = mapped_column(ForeignKey("halls.id", ondelete="CASCADE"))
    row_label: Mapped[str] = mapped_column(String(2))
    number: Mapped[int] = mapped_column(Integer)
    label: Mapped[str] = mapped_column(String(8))  # "F12", what the API uses

    hall: Mapped[Hall] = relationship(back_populates="seats")

    __table_args__ = (
        UniqueConstraint("hall_id", "label"),
        CheckConstraint("number > 0", name="number_positive"),
    )


class Showing(Base):
    __tablename__ = "showings"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    movie_id: Mapped[str] = mapped_column(ForeignKey("movies.id"), index=True)
    hall_id: Mapped[int] = mapped_column(ForeignKey("halls.id"), index=True)
    starts_at: Mapped[datetime] = mapped_column(TZ, index=True)
    price_per_seat: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    currency: Mapped[str] = mapped_column(String(3))

    movie: Mapped[Movie] = relationship()
    hall: Mapped[Hall] = relationship()

    __table_args__ = (CheckConstraint("price_per_seat >= 0", name="price_not_negative"),)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # NULL = a box-office (walk-in) sale; the seed uses these for the demo sold seats.
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"), index=True)
    showing_id: Mapped[str] = mapped_column(ForeignKey("showings.id"), index=True)
    status: Mapped[str] = mapped_column(String(16))
    passenger_name: Mapped[Optional[str]] = mapped_column(String(200))
    contact_email: Mapped[Optional[str]] = mapped_column(String(320))
    payment_token: Mapped[Optional[str]] = mapped_column(String(200))
    total_price: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    currency: Mapped[str] = mapped_column(String(3))
    created_at: Mapped[datetime] = mapped_column(TZ)
    hold_expires_at: Mapped[Optional[datetime]] = mapped_column(TZ)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(TZ)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(TZ)

    showing: Mapped[Showing] = relationship()
    seats: Mapped[List["OrderSeat"]] = relationship(
        back_populates="order", order_by="OrderSeat.id", cascade="all, delete-orphan"
    )

    __table_args__ = (
        CheckConstraint(_in("status", ORDER_STATUSES), name="status"),
        CheckConstraint("total_price >= 0", name="total_not_negative"),
        # Target for order_seats' composite FK (keeps order_seats.showing_id honest).
        UniqueConstraint("id", "showing_id"),
    )


class OrderSeat(Base):
    """The seats an order contains. showing_id is copied from the order (and
    forced to match by the composite FK) so the partial unique index can see it."""

    __tablename__ = "order_seats"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[str] = mapped_column(String(32))
    showing_id: Mapped[str] = mapped_column(String(32))
    seat_id: Mapped[int] = mapped_column(ForeignKey("seats.id"))
    status: Mapped[str] = mapped_column(String(16))

    order: Mapped[Order] = relationship(back_populates="seats")
    seat: Mapped[Seat] = relationship()

    __table_args__ = (
        ForeignKeyConstraint(
            ["order_id", "showing_id"],
            ["orders.id", "orders.showing_id"],
            ondelete="CASCADE",
            name="fk_order_seats_order",
        ),
        UniqueConstraint("order_id", "seat_id"),
        CheckConstraint(_in("status", ORDER_SEAT_STATUSES), name="status"),
        # THE double-booking guard: one SOLD row per seat per showing.
        Index(
            "uq_order_seats_sold_seat",
            "showing_id",
            "seat_id",
            unique=True,
            postgresql_where=text("status = 'SOLD'"),
        ),
    )


class Hold(Base):
    """A temporary claim on a seat while its order is PENDING.

    Expiry is lazy: a row whose expires_at has passed counts as free, and is
    deleted the next time someone claims that seat. order_id/expires_at both
    NULL = a permanent demo hold (seat blocked by the cinema).
    """

    __tablename__ = "holds"

    showing_id: Mapped[str] = mapped_column(
        ForeignKey("showings.id", ondelete="CASCADE"), primary_key=True
    )
    seat_id: Mapped[int] = mapped_column(ForeignKey("seats.id"), primary_key=True)
    order_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(TZ)

    __table_args__ = (
        CheckConstraint(
            "(order_id IS NULL) = (expires_at IS NULL)", name="demo_hold_is_permanent"
        ),
    )
