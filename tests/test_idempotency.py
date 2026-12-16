"""Idempotency-Key on POST /orders and POST /orders/{id}/confirm."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from conftest import DETAILS, VISA
from openapi_server import payments

SHOWING = "shw_40202"
CLICKS = 8


def _key(headers, key):
    return {**headers, "Idempotency-Key": key}


def _create(client, headers, seats=("A1",), key=None):
    h = _key(headers, key) if key else headers
    return client.post("/orders", headers=h, json={"showingId": SHOWING, "seats": list(seats)})


def _confirm(client, headers, order_id, key=None, card=VISA):
    h = _key(headers, key) if key else headers
    return client.post(f"/orders/{order_id}/confirm", headers=h, json={"card": card})


@pytest.fixture
def pending(client, alice):
    order = _create(client, alice).json()
    client.patch(f"/orders/{order['id']}", headers=alice, json=DETAILS)
    return order


def _double_click(app, request, clicks=CLICKS):
    """Fire the same request `clicks` times at the same instant."""
    barrier = threading.Barrier(clicks)

    def click(_):
        client = TestClient(app)
        barrier.wait()
        return request(client)

    with ThreadPoolExecutor(max_workers=clicks) as pool:
        return list(pool.map(click, range(clicks)))


# ---- Order creation ----
def test_same_key_same_request_returns_original_order(client, alice, db):
    first = _create(client, alice, key="create-1")
    second = _create(client, alice, key="create-1")

    assert first.status_code == second.status_code == 201
    assert second.json() == first.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert db.web_order_count() == 1


def test_replay_returns_the_original_response_not_current_state(client, alice):
    first = _create(client, alice, key="create-1").json()
    client.patch(f"/orders/{first['id']}", headers=alice, json={"passengerName": "Changed"})

    assert _create(client, alice, key="create-1").json() == first


def test_same_key_different_body_is_409(client, alice, db):
    _create(client, alice, seats=["A1"], key="create-1")
    r = _create(client, alice, seats=["A2"], key="create-1")

    assert r.status_code == 409
    assert r.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert db.web_order_count() == 1


def test_same_key_on_another_endpoint_is_409(client, alice, pending):
    _create(client, alice, seats=["B1"], key="k-1")
    r = _confirm(client, alice, pending["id"], key="k-1")

    assert r.status_code == 409
    assert r.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_keys_are_per_user(client, alice, bob, db):
    a = _create(client, alice, seats=["A1"], key="same-key")
    b = _create(client, bob, seats=["A2"], key="same-key")

    assert a.status_code == b.status_code == 201
    assert a.json()["id"] != b.json()["id"]
    assert db.web_order_count() == 2


def test_requests_without_a_key_are_not_deduplicated(client, alice, db):
    _create(client, alice, seats=["A1"])
    _create(client, alice, seats=["A2"])
    assert db.web_order_count() == 2


def test_a_failure_that_changed_nothing_frees_the_key(client, alice, bob):
    held = _create(client, alice, seats=["C1"]).json()
    assert _create(client, bob, seats=["C1"], key="retry-me").status_code == 409

    client.delete(f"/orders/{held['id']}", headers=alice)
    r = _create(client, bob, seats=["C1"], key="retry-me")
    assert r.status_code == 201
    assert "Idempotent-Replayed" not in r.headers


@pytest.mark.parametrize("key, status", [("has space", 400), ("ключ", 400), ("x" * 256, 422)])
def test_malformed_keys_are_rejected(client, alice, db, key, status):
    r = client.post(
        "/orders",
        headers={**alice, "Idempotency-Key": key.encode()},  # raw UTF-8 bytes on the wire
        json={"showingId": SHOWING, "seats": ["A1"]},
    )
    assert r.status_code == status
    assert db.web_order_count() == 0


# ---- Confirm ----
def test_confirm_same_key_charges_once(client, alice, pending, db):
    first = _confirm(client, alice, pending["id"], key="pay-1")
    second = _confirm(client, alice, pending["id"], key="pay-1")

    assert first.status_code == second.status_code == 200
    assert second.json() == first.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert db.scalar("SELECT count(*) FROM payments") == 1
    assert db.scalar("SELECT count(*) FROM tickets") == 1


def test_confirm_replays_the_original_402(client, alice, pending, db, monkeypatch):
    declined = {**VISA, "number": "4000000000000002"}
    first = _confirm(client, alice, pending["id"], key="pay-1", card=declined)
    calls = []
    monkeypatch.setattr(payments.GATEWAY, "charge_card", lambda *a, **k: calls.append(1))
    second = _confirm(client, alice, pending["id"], key="pay-1", card=declined)

    assert first.status_code == second.status_code == 402
    assert second.json() == first.json()
    assert second.headers["Idempotent-Replayed"] == "true"
    assert calls == []
    assert db.scalar("SELECT count(*) FROM payments") == 1


def test_confirm_with_other_card_and_same_key_is_409(client, alice, pending):
    _confirm(client, alice, pending["id"], key="pay-1", card={**VISA, "number": "4000000000000002"})
    r = _confirm(client, alice, pending["id"], key="pay-1", card=VISA)

    assert r.status_code == 409
    assert r.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_stored_key_holds_no_card_data(client, alice, pending, db):
    _confirm(client, alice, pending["id"], key="pay-1")
    row = db.scalar("SELECT row(idempotency_keys.*)::text FROM idempotency_keys")

    assert "4242424242424242" not in row and "987" not in row.split(",")[3]  # request_hash is an HMAC
    assert len(db.scalar("SELECT request_hash FROM idempotency_keys")) == 64


# ---- Double-click: the same request at the same instant ----
def test_double_click_create_makes_one_order(app, alice, db):
    responses = _double_click(app, lambda c: _create(c, alice, seats=["D4", "D5"], key="click"))

    assert [r.status_code for r in responses] == [201] * CLICKS
    assert len({r.json()["id"] for r in responses}) == 1
    assert sum(r.headers.get("Idempotent-Replayed") == "true" for r in responses) == CLICKS - 1
    assert db.web_order_count() == 1


def test_double_click_confirm_charges_once(app, alice, pending, db, seat_status):
    responses = _double_click(app, lambda c: _confirm(c, alice, pending["id"], key="click"))

    assert [r.status_code for r in responses] == [200] * CLICKS
    assert all(r.json() == responses[0].json() for r in responses)
    assert db.scalar("SELECT count(*) FROM payments") == 1
    assert db.scalar("SELECT count(*) FROM tickets") == 1
    assert seat_status(SHOWING, "A1") == "SOLD"


def test_double_click_confirm_without_key_still_charges_once(app, alice, pending, db):
    """No key: the showing lock still serialises them; the rest see CONFIRMED."""
    responses = _double_click(app, lambda c: _confirm(c, alice, pending["id"]))

    assert sorted(r.status_code for r in responses) == [200] + [409] * (CLICKS - 1)
    assert db.scalar("SELECT count(*) FROM payments") == 1
