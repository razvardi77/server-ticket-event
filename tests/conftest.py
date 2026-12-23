"""Shared fixtures. The tests run against a REAL Postgres database.

TEST_DATABASE_URL picks the database (default: tickets_test on localhost, the
docker compose credentials). Its name must end in "_test", because the session
fixture drops and recreates it, then builds the schema with the real Alembic
migrations. Every test starts from freshly seeded demo data.

Time is frozen (with tick=True, so it still moves forward in real time) at
FROZEN_NOW, a few days before the February 2027 demo showings. Use the `frozen`
fixture to move the clock, e.g. `frozen.tick(timedelta(minutes=11))`.
"""

import os
from datetime import datetime, timezone

import freezegun
import pytest
from freezegun import freeze_time
from sqlalchemy import create_engine, delete, func, select, text, update
from sqlalchemy.engine import make_url

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://tickets:tickets@localhost:5432/tickets_test"
)
# Must happen before the app is imported: the engine reads DATABASE_URL, and the
# tests expect the default hold time whatever the developer's shell has set.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ.pop("ORDER_HOLD_MINUTES", None)
os.environ.pop("DOOR_API_KEY", None)
os.environ.pop("CANCEL_CUTOFF_HOURS", None)
os.environ.pop("DASHBOARD_ALLOW_REMOTE", None)
os.environ["DEMO_ANCHOR_DATE"] = "2027-01-29"  # puts the demo showings in February 2027

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from openapi_server import auth, monitor  # noqa: E402
from openapi_server.db import get_engine, transaction  # noqa: E402
from openapi_server.db import seed  # noqa: E402
from openapi_server.db.__main__ import upgrade  # noqa: E402
from openapi_server.db.models import Order, Showing, User  # noqa: E402
from openapi_server.main import app as application  # noqa: E402

FROZEN_NOW = datetime(2027, 1, 25, 9, 0, tzinfo=timezone.utc)
freezegun.configure(extend_ignore_list=["_pytest"])  # keep pytest's own timings real


def _recreate_test_database(url: str) -> None:
    name = make_url(url).database
    if not name or not name.endswith("_test"):
        pytest.exit(f"Refusing to drop database '{name}': TEST_DATABASE_URL must end in _test.")
    admin = create_engine(make_url(url).set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    except Exception as exc:  # pragma: no cover - only when Postgres is down
        pytest.exit(
            f"Cannot reach Postgres at {make_url(url).render_as_string()}: {exc}\n"
            "Start it with `docker compose up -d postgres` or set TEST_DATABASE_URL."
        )
    finally:
        admin.dispose()


@pytest.fixture(scope="session", autouse=True)
def database():
    _recreate_test_database(TEST_DATABASE_URL)
    upgrade(TEST_DATABASE_URL)  # the real migrations, not create_all()
    yield get_engine()
    get_engine().dispose()


@pytest.fixture(autouse=True)
def reset_state(database, monkeypatch):
    """Every test starts from the original demo data, with no users or web orders."""
    seed.reset(database)
    monitor.reset()
    # The real iteration count makes each register/login take ~0.5s.
    monkeypatch.setattr(auth, "PBKDF2_ITERATIONS", 1_000)


class Clock:
    """freezegun's tick() on a ticking clock jumps to <start + delta> and drops the
    real time that already passed, which can land *before* a deadline that was
    computed from the current time. These methods always move forward from now."""

    def __init__(self, freezer):
        self._freezer = freezer

    def tick(self, delta) -> None:
        self._freezer.move_to(datetime.now(timezone.utc) + delta)

    def move_to(self, when) -> None:
        if isinstance(when, str):
            when = datetime.fromisoformat(when.replace("Z", "+00:00"))
        self._freezer.move_to(when)


@pytest.fixture(autouse=True)
def frozen():
    with freeze_time(FROZEN_NOW, tick=True) as freezer:
        yield Clock(freezer)


@pytest.fixture
def app() -> FastAPI:
    application.dependency_overrides = {}

    return application


@pytest.fixture
def client(app) -> TestClient:
    return TestClient(app)


@pytest.fixture
def login(client):
    """login("alice") registers the user and returns ready-to-use auth headers."""

    def _login(username: str = "alice", password: str = "secret123") -> dict:
        assert client.post("/register", json={"username": username, "password": password}).status_code == 201
        r = client.post("/login", json={"username": username, "password": password})
        assert r.status_code == 200
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    return _login


@pytest.fixture
def alice(login) -> dict:
    return login("alice")


@pytest.fixture
def bob(login) -> dict:
    return login("bob")


@pytest.fixture
def seat_status(client):
    """seat_status("shw_10293", "A1") -> "SOLD" / "HELD" / "AVAILABLE" from the public seat map."""

    def _seat_status(showing_id: str, seat: str) -> str:
        seats = client.get(f"/showings/{showing_id}/seats").json()
        return next(s["status"] for s in seats if s["seatNumber"] == seat)

    return _seat_status


DOOR_KEY = "test-door-key-0123456789abcdef"
DETAILS = {"passengerName": "Rami", "contactEmail": "rami@example.com"}
VISA = {"number": "4242 4242 4242 4242", "expMonth": 12, "expYear": 2030, "cvc": "987"}


@pytest.fixture
def door(monkeypatch) -> dict:
    """Configures DOOR_API_KEY and returns the scanner's headers."""
    monkeypatch.setenv("DOOR_API_KEY", DOOR_KEY)
    return {"X-Door-Key": DOOR_KEY}


@pytest.fixture
def buy(client):
    """buy(headers, ["A1"]) -> a CONFIRMED order (paid by card) on shw_40202."""

    def _buy(headers, seats=("A1",), showing_id="shw_40202") -> dict:
        r = client.post("/orders", headers=headers, json={"showingId": showing_id, "seats": list(seats)})
        assert r.status_code == 201, r.json()
        order_id = r.json()["id"]
        assert client.patch(f"/orders/{order_id}", headers=headers, json=DETAILS).status_code == 200
        r = client.post(f"/orders/{order_id}/confirm", headers=headers, json={"card": VISA})
        assert r.status_code == 200, r.json()
        return r.json()

    return _buy


@pytest.fixture
def tickets(client):
    """tickets(headers, order_id) -> the order's tickets."""

    def _tickets(headers, order_id) -> list:
        r = client.get(f"/orders/{order_id}/tickets", headers=headers)
        assert r.status_code == 200, r.json()
        return r.json()

    return _tickets


# ---- Direct database helpers (for setting up and checking state) ----
class DB:
    @staticmethod
    def password_hash(username: str):
        with transaction() as s:
            return s.scalar(select(User.password_hash).where(User.username == username))

    @staticmethod
    def user_count() -> int:
        with transaction() as s:
            return s.scalar(select(func.count()).select_from(User))

    @staticmethod
    def delete_user(username: str) -> None:
        with transaction() as s:
            s.execute(delete(User).where(User.username == username))

    @staticmethod
    def web_order_count() -> int:
        """Orders placed through the API (the seed's box-office orders have no user)."""
        with transaction() as s:
            return s.scalar(select(func.count()).select_from(Order).where(Order.user_id.is_not(None)))

    @staticmethod
    def set_starts_at(showing_id: str, starts_at: datetime) -> None:
        with transaction() as s:
            s.execute(update(Showing).where(Showing.id == showing_id).values(starts_at=starts_at))

    @staticmethod
    def set_order_starts_at(order_id: str, starts_at: datetime) -> None:
        """Change when an existing order's showing starts (orders keep their own copy)."""
        with transaction() as s:
            s.execute(update(Order).where(Order.id == order_id).values(showing_starts_at=starts_at))

    @staticmethod
    def order_status(order_id: str) -> str:
        """Straight from the table: no GET, so no lazy expiry is applied."""
        with transaction() as s:
            return s.scalar(select(Order.status).where(Order.id == order_id))

    @staticmethod
    def all_text() -> str:
        """Every row of every table as text, for "is this value stored anywhere?" checks."""
        with transaction() as s:
            tables = s.scalars(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            ).all()
            return "\n".join(
                s.scalar(text(f"SELECT coalesce(string_agg(t::text, '\n'), '') FROM {name} t"))
                for name in tables
            )

    @staticmethod
    def scalar(sql: str, **params):
        with transaction() as s:
            return s.execute(text(sql), params).scalar()


@pytest.fixture
def db() -> DB:
    return DB()
