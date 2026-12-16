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
# Must happen before the app is imported: the engine reads DATABASE_URL.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from openapi_server import auth  # noqa: E402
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
    # The real iteration count makes each register/login take ~0.5s.
    monkeypatch.setattr(auth, "PBKDF2_ITERATIONS", 1_000)


@pytest.fixture(autouse=True)
def frozen():
    with freeze_time(FROZEN_NOW, tick=True) as frozen_time:
        yield frozen_time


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
    def scalar(sql: str, **params):
        with transaction() as s:
            return s.execute(text(sql), params).scalar()


@pytest.fixture
def db() -> DB:
    return DB()
