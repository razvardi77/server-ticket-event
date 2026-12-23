"""Many requests for the same seat at the same moment: exactly one may win.

Each request runs on its own thread with its own TestClient (so its own event
loop), and a barrier releases them together, so they really do hit Postgres
concurrently. The protection being tested is the database's (row lock + unique
constraints), which is what also holds across several uvicorn workers.
"""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from conftest import DETAILS
from openapi_server.db import database_url

SHOWING = "shw_40202"
RACERS = 12


def _race(app, jobs):
    """Run every job(client) at the same instant; return their responses."""
    barrier = threading.Barrier(len(jobs))

    def run(job):
        client = TestClient(app)
        barrier.wait()
        return job(client)

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(run, jobs))


def _users(login, count):
    return [login(f"racer{i}") for i in range(count)]


def test_concurrent_orders_for_same_seat_only_one_wins(app, login, seat_status, db):
    headers = _users(login, RACERS)
    jobs = [
        lambda c, h=h: c.post("/orders", headers=h, json={"showingId": SHOWING, "seats": ["D7"]})
        for h in headers
    ]

    responses = _race(app, jobs)

    codes = sorted(r.status_code for r in responses)
    assert codes == [201] + [409] * (RACERS - 1)
    assert all(r.json()["code"] == "SEATS_UNAVAILABLE" for r in responses if r.status_code == 409)
    assert seat_status(SHOWING, "D7") == "HELD"
    assert db.web_order_count() == 1
    assert db.scalar(
        "SELECT count(*) FROM holds h JOIN seats s ON s.id = h.seat_id "
        "WHERE h.showing_id = :sid AND s.label = 'D7'",
        sid=SHOWING,
    ) == 1


def test_concurrent_overlapping_orders_never_share_a_seat(app, login, db):
    """Each racer wants two seats, and neighbours overlap by one seat."""
    headers = _users(login, 6)
    wanted = [[f"E{i}", f"E{i + 1}"] for i in range(1, 7)]  # E1E2, E2E3, ...
    jobs = [
        lambda c, h=h, s=s: c.post("/orders", headers=h, json={"showingId": SHOWING, "seats": s})
        for h, s in zip(headers, wanted)
    ]

    responses = _race(app, jobs)

    won = [r.json()["seats"] for r in responses if r.status_code == 201]
    held = [seat for seats in won for seat in seats]
    assert len(held) == len(set(held))  # no seat in two orders
    assert won  # someone got through
    assert all(r.status_code in (201, 409) for r in responses)
    assert db.scalar("SELECT count(*) FROM holds WHERE showing_id = :sid", sid=SHOWING) == len(held)


def test_concurrent_patches_onto_same_seat_only_one_wins(app, login, client):
    headers = _users(login, RACERS)
    order_ids = []
    for i, h in enumerate(headers):
        r = client.post("/orders", headers=h, json={"showingId": SHOWING, "seats": [f"H{i + 1}"]})
        order_ids.append(r.json()["id"])
    jobs = [
        lambda c, h=h, o=o: c.patch(f"/orders/{o}", headers=h, json={"seats": ["A6"]})
        for h, o in zip(headers, order_ids)
    ]

    responses = _race(app, jobs)

    assert sorted(r.status_code for r in responses) == [200] + [409] * (RACERS - 1)


def test_concurrent_orders_for_different_seats_all_succeed(app, login, db):
    """The per-showing lock serialises requests; it must not turn into false conflicts."""
    headers = _users(login, RACERS)
    jobs = [
        lambda c, h=h, i=i: c.post("/orders", headers=h, json={"showingId": SHOWING, "seats": [f"C{i + 1}"]})
        for i, h in enumerate(headers)
    ]

    responses = _race(app, jobs)

    assert [r.status_code for r in responses] == [201] * RACERS
    assert db.web_order_count() == RACERS


def test_seat_writes_wait_for_the_showing_lock(client, alice):
    """The lock lives in Postgres, so it also serialises separate processes:
    while another connection holds the showing row, an order request waits."""
    other = create_engine(database_url())
    conn = other.connect()
    tx = conn.begin()
    conn.execute(text("SELECT 1 FROM showings WHERE id = :sid FOR NO KEY UPDATE"), {"sid": SHOWING})

    result = {}
    worker = threading.Thread(
        target=lambda: result.setdefault(
            "r", client.post("/orders", headers=alice, json={"showingId": SHOWING, "seats": ["B2"]})
        )
    )
    worker.start()
    worker.join(timeout=1.0)
    still_waiting = worker.is_alive()

    tx.rollback()
    conn.close()
    other.dispose()
    worker.join(timeout=10)

    assert still_waiting
    assert result["r"].status_code == 201


def test_hold_that_expires_while_confirm_waits_is_not_charged(client, alice, bob, frozen, db):
    """The confirm is sent in time but gets the showing's lock after the hold ran out."""
    order = client.post("/orders", headers=alice, json={"showingId": SHOWING, "seats": ["B3"]}).json()
    client.patch(f"/orders/{order['id']}", headers=alice, json={**DETAILS, "paymentToken": "tok_visa"})
    other = create_engine(database_url())
    conn = other.connect()
    tx = conn.begin()
    conn.execute(text("SELECT 1 FROM showings WHERE id = :sid FOR NO KEY UPDATE"), {"sid": SHOWING})

    result = {}
    worker = threading.Thread(
        target=lambda: result.setdefault("r", client.post(f"/orders/{order['id']}/confirm", headers=alice))
    )
    worker.start()
    worker.join(timeout=1.0)
    still_waiting = worker.is_alive()
    frozen.tick(timedelta(minutes=8))
    tx.rollback()
    conn.close()
    other.dispose()
    worker.join(timeout=10)

    assert still_waiting
    assert result["r"].status_code == 409
    assert db.order_status(order["id"]) == "EXPIRED"
    assert db.scalar("SELECT count(*) FROM payments") == 0
    r = client.post("/orders", headers=bob, json={"showingId": SHOWING, "seats": ["B3"]})
    assert r.status_code == 201
