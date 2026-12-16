"""A client trying to cheat: setting fields it doesn't own, stretching holds,
forging tokens, and smuggling wildcards into filters."""

import base64
import json
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from openapi_server import auth
from openapi_server.impl import orders_impl

SHOWING = "shw_40202"


def _order(client, headers, seats=("A1",)):
    r = client.post("/orders", headers=headers, json={"showingId": SHOWING, "seats": list(seats)})
    assert r.status_code == 201
    return r.json()


# ---- PATCH can only change what the spec allows ----
@pytest.mark.parametrize(
    "field, value",
    [
        ("status", "CONFIRMED"),
        ("totalPrice", 0),
        ("holdExpiresAt", "2099-01-01T00:00:00Z"),
        ("showingId", "shw_10293"),
        ("id", "ord_mine_now"),
    ],
)
def test_patch_cannot_set_server_owned_fields(client, alice, seat_status, field, value):
    order = _order(client, alice)
    r = client.patch(f"/orders/{order['id']}", headers=alice, json={field: value})

    assert r.status_code == 200
    assert r.json() == order  # silently ignored, nothing changed
    assert client.get(f"/orders/{order['id']}", headers=alice).json() == order
    assert seat_status(SHOWING, "A1") == "HELD"  # not SOLD


def test_patch_seats_does_not_extend_the_hold(client, alice, seat_status, frozen):
    order = _order(client, alice, seats=["A1"])
    frozen.tick(timedelta(minutes=orders_impl.HOLD_MINUTES - 2))

    r = client.patch(f"/orders/{order['id']}", headers=alice, json={"seats": ["A1", "A2"]})
    assert r.status_code == 200
    assert r.json()["holdExpiresAt"] == order["holdExpiresAt"]

    frozen.tick(timedelta(minutes=2, seconds=1))  # past the ORIGINAL expiry
    assert client.get(f"/orders/{order['id']}", headers=alice).json()["status"] == "EXPIRED"
    assert seat_status(SHOWING, "A1") == seat_status(SHOWING, "A2") == "AVAILABLE"


def test_repeated_patches_cannot_keep_seats_forever(client, alice, frozen):
    order = _order(client, alice, seats=["B1"])
    for seats in (["B2"], ["B1"], ["B2"]):
        frozen.tick(timedelta(minutes=3))
        client.patch(f"/orders/{order['id']}", headers=alice, json={"seats": seats})

    frozen.tick(timedelta(minutes=2))  # 11 minutes in total
    r = client.post(f"/orders/{order['id']}/confirm", headers=alice)
    assert r.status_code == 409
    assert r.json()["code"] == "ORDER_NOT_PENDING"


# ---- Forged tokens ----
def _b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def test_alg_none_token_is_rejected(client, alice):
    exp = int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp())
    unsigned = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64({'sub': 'alice', 'exp': exp})}."
    r = client.get("/orders/ord_missing", headers={"Authorization": f"Bearer {unsigned}"})

    assert r.status_code == 401
    assert r.json()["code"] == "INVALID_TOKEN"


def test_token_with_other_hmac_algorithm_is_rejected(client, alice):
    """Right secret, but HS512 is not on the allow-list."""
    exp = datetime.now(timezone.utc) + timedelta(minutes=5)
    token = jwt.encode({"sub": "alice", "exp": exp}, auth.JWT_SECRET, algorithm="HS512")
    r = client.get("/orders/ord_missing", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 401
    assert r.json()["code"] == "INVALID_TOKEN"


def test_token_without_expiry_is_rejected(client, alice):
    token = jwt.encode({"sub": "alice"}, auth.JWT_SECRET, algorithm="HS256")
    r = client.get("/orders/ord_missing", headers={"Authorization": f"Bearer {token}"})

    assert r.status_code == 401


def test_cannot_use_another_users_order_with_own_token(client, alice, bob):
    order = _order(client, alice)
    r = client.patch(f"/orders/{order['id']}", headers=bob, json={"seats": ["H12"]})

    assert r.status_code == 404
    assert client.get(f"/orders/{order['id']}", headers=alice).json()["seats"] == ["A1"]


# ---- Filters are matched literally ----
@pytest.mark.parametrize("city", ["%", "_", "%%", "' OR '1'='1"])
def test_city_filter_wildcards_and_quotes_match_literally(client, city):
    r = client.get("/showings", params={"city": city})

    assert r.status_code == 200
    assert r.json() == []


def test_showing_id_injection_is_just_an_unknown_id(client, alice, db):
    r = client.post("/orders", headers=alice, json={"showingId": "x' OR '1'='1", "seats": ["A1"]})

    assert r.status_code == 400
    assert r.json()["code"] == "INVALID_SHOWING"
    assert db.web_order_count() == 0


# ---- Tickets belong to the order's owner ----
@pytest.mark.parametrize("suffix", ["", "/{tid}", "/{tid}/qr"])
def test_other_users_cannot_see_tickets_or_qr(client, alice, bob, buy, tickets, suffix):
    order = buy(alice)
    tid = tickets(alice, order["id"])[0]["id"]
    url = f"/orders/{order['id']}/tickets" + suffix.format(tid=tid)

    r = client.get(url, headers=bob)
    assert r.status_code == 404
    assert r.json()["code"] == "ORDER_NOT_FOUND"
    assert client.get(url).status_code == 401


def test_ticket_id_from_another_order_is_404(client, alice, buy, tickets):
    first, second = buy(alice, seats=["A1"]), buy(alice, seats=["A2"])
    other_tid = tickets(alice, second["id"])[0]["id"]

    r = client.get(f"/orders/{first['id']}/tickets/{other_tid}/qr", headers=alice)
    assert r.status_code == 404


# ---- Only scanners with DOOR_API_KEY can validate tickets ----
@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Door-Key": "wrong-key"},
        {"X-Door-Key": ""},
    ],
)
def test_door_rejects_missing_or_wrong_key(client, alice, buy, tickets, door, headers):
    order = buy(alice)
    code = tickets(alice, order["id"])[0]["code"]
    r = client.post("/door/validate", headers=headers, json={"code": code})

    assert r.status_code == 401
    assert r.json()["code"] == "INVALID_DOOR_KEY"
    assert tickets(alice, order["id"])[0]["status"] == "VALID"  # nothing was used up


def test_regular_user_token_cannot_validate_tickets(client, alice, buy, tickets, door):
    order = buy(alice)
    code = tickets(alice, order["id"])[0]["code"]
    r = client.post("/door/validate", headers=alice, json={"code": code})

    assert r.status_code == 401
    assert tickets(alice, order["id"])[0]["status"] == "VALID"


def test_door_is_disabled_without_a_configured_key(client, monkeypatch):
    monkeypatch.delenv("DOOR_API_KEY", raising=False)
    r = client.post("/door/validate", headers={"X-Door-Key": ""}, json={"code": "X"})

    assert r.status_code == 503
    assert r.json()["code"] == "DOOR_SCANNING_DISABLED"


def test_another_users_idempotency_key_never_replays_their_order(client, alice, bob):
    mine = client.post(
        "/orders", headers={**alice, "Idempotency-Key": "k"}, json={"showingId": SHOWING, "seats": ["A1"]}
    ).json()
    theirs = client.post(
        "/orders", headers={**bob, "Idempotency-Key": "k"}, json={"showingId": SHOWING, "seats": ["A1"]}
    )

    assert theirs.status_code == 409  # a fresh request for a seat that's held - not alice's order
    assert theirs.json()["code"] == "SEATS_UNAVAILABLE"
    assert mine["id"] not in theirs.text
