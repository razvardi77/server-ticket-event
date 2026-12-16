"""The database itself: migrations, constraints and persistence.

The constraint tests write rows directly, bypassing the API and its locking, to
prove that double booking is impossible even if application code gets it wrong.
"""

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from openapi_server import db as db_module
from openapi_server.db import database_url, get_engine, seed, transaction
from openapi_server.db.__main__ import alembic_config
from openapi_server.db.models import Base, Hold, Order, OrderSeat, Seat, Showing

FREE_SHOWING = "shw_40202"


def _seat_id(session, showing_id: str, label: str) -> int:
    hall_id = session.scalar(select(Showing.hall_id).where(Showing.id == showing_id))
    return session.scalar(select(Seat.id).where(Seat.hall_id == hall_id, Seat.label == label))


def _order(session, order_id: str, showing_id: str = FREE_SHOWING, status: str = "CONFIRMED") -> Order:
    order = Order(
        id=order_id,
        showing_id=showing_id,
        status=status,
        total_price=0,
        currency="ILS",
        created_at=seed.DEMO_SALE_TIME,
    )
    session.add(order)
    session.flush()
    return order


# ---- Migrations ----
def test_migrations_match_models():
    with get_engine().connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == [], "models.py changed without a migration: run alembic revision --autogenerate"


def test_migrations_downgrade_and_upgrade_cleanly():
    from alembic import command

    get_engine().dispose()  # no pooled connection may hold locks on the tables
    cfg = alembic_config(database_url())
    command.downgrade(cfg, "base")
    with get_engine().connect() as conn:
        assert conn.scalar(text("SELECT to_regclass('public.orders')")) is None
    command.upgrade(cfg, "head")
    seed.reset(get_engine())


# ---- Double booking is impossible at the database level ----
def test_one_seat_cannot_be_sold_twice():
    with pytest.raises(IntegrityError, match="uq_order_seats_sold_seat"):
        with transaction() as s:
            seat = _seat_id(s, FREE_SHOWING, "A1")
            for oid in ("ord_first", "ord_second"):
                _order(s, oid)
                s.add(OrderSeat(order_id=oid, showing_id=FREE_SHOWING, seat_id=seat, status="SOLD"))
                s.flush()


def test_released_seats_do_not_block_a_new_sale():
    """The unique index only covers SOLD rows: a cancelled sale leaves history behind."""
    with transaction() as s:
        seat = _seat_id(s, FREE_SHOWING, "A1")
        _order(s, "ord_old", status="CANCELLED")
        s.add(OrderSeat(order_id="ord_old", showing_id=FREE_SHOWING, seat_id=seat, status="RELEASED"))
        _order(s, "ord_new")
        s.add(OrderSeat(order_id="ord_new", showing_id=FREE_SHOWING, seat_id=seat, status="SOLD"))


def test_one_seat_cannot_be_held_twice():
    with pytest.raises(IntegrityError, match="pk_holds"):
        with transaction() as s:
            seat = _seat_id(s, FREE_SHOWING, "A1")
            for oid in ("ord_first", "ord_second"):
                order = _order(s, oid, status="PENDING")
                s.add(Hold(showing_id=FREE_SHOWING, seat_id=seat, order_id=oid, expires_at=seed.DEMO_SALE_TIME))
                s.flush()
                assert order


def test_order_seat_must_belong_to_the_orders_showing():
    with pytest.raises(IntegrityError, match="fk_order_seats_order"):
        with transaction() as s:
            _order(s, "ord_x", showing_id=FREE_SHOWING)
            seat = _seat_id(s, "shw_10293", "C1")
            s.add(OrderSeat(order_id="ord_x", showing_id="shw_10293", seat_id=seat, status="SOLD"))


@pytest.mark.parametrize(
    "sql, constraint",
    [
        ("UPDATE orders SET status = 'PAID'", "ck_orders_status"),
        ("UPDATE order_seats SET status = 'MAYBE'", "ck_order_seats_status"),
        ("UPDATE showings SET price_per_seat = -1", "ck_showings_price_not_negative"),
        ("UPDATE holds SET expires_at = now()", "ck_holds_demo_hold_is_permanent"),
    ],
)
def test_check_constraints(sql, constraint):
    with pytest.raises(IntegrityError, match=constraint):
        with transaction() as s:
            s.execute(text(sql))


# ---- Seeding ----
def test_seed_is_idempotent():
    with transaction() as s:
        assert seed.seed_if_empty(s) is False
        assert s.scalar(text("SELECT count(*) FROM showings")) == len(seed.SHOWINGS)


def test_seeded_halls_match_their_layouts():
    with transaction() as s:
        for (cinema, _, number), layout in seed.HALLS.items():
            labels = s.scalars(
                text(
                    "SELECT s.label FROM seats s JOIN halls h ON h.id = s.hall_id "
                    "WHERE h.cinema_name = :c AND h.number = :n"
                ),
                {"c": cinema, "n": number},
            ).all()
            assert sorted(labels) == sorted(seed.seat_labels(layout))


def test_demo_showings_are_in_2027():
    assert all(starts.startswith("2027-") for _, _, _, starts, _ in seed.SHOWINGS)


# ---- Persistence ----
def test_orders_survive_a_restart(client, alice):
    order = client.post("/orders", headers=alice, json={"showingId": FREE_SHOWING, "seats": ["B5"]}).json()

    # A restart throws away every connection and every in-process object.
    get_engine().dispose()
    db_module.get_engine.cache_clear()
    db_module._session_factory.cache_clear()

    r = client.get(f"/orders/{order['id']}", headers=alice)
    assert r.status_code == 200
    assert r.json() == order
