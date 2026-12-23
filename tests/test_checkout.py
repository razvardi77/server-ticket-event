"""Checkout: the mock card payment, declines, the 7-minute hold, and card data handling."""

import logging
from datetime import datetime, timedelta

import pytest

from openapi_server import payments
from openapi_server.impl import orders_impl
from conftest import DETAILS, VISA

SHOWING = "shw_40202"
PRICE = 38.5


@pytest.fixture
def pending(client, alice):
    """pending(["A1"], details=True) -> a PENDING order of alice's, name + email filled in."""

    def _pending(seats=("A1",), details=True) -> dict:
        r = client.post("/orders", headers=alice, json={"showingId": SHOWING, "seats": list(seats)})
        assert r.status_code == 201
        if details:
            client.patch(f"/orders/{r.json()['id']}", headers=alice, json=DETAILS)
        return r.json()

    return _pending


@pytest.fixture
def gateway_calls(monkeypatch):
    """Counts calls into the mock gateway."""
    calls = []
    for name in ("charge_card", "charge_token"):
        real = getattr(payments.GATEWAY, name)
        monkeypatch.setattr(
            payments.GATEWAY, name, lambda *a, _real=real, _n=name, **k: calls.append(_n) or _real(*a, **k)
        )
    return calls


def _confirm(client, headers, order_id, card=None):
    body = {"card": card} if card else None
    return client.post(f"/orders/{order_id}/confirm", headers=headers, json=body)


# ---- Paying by card ----
@pytest.mark.parametrize(
    "number, brand, last4",
    [
        ("4242424242424242", "visa", "4242"),
        ("4242 4242 4242 4242", "visa", "4242"),
        ("5555-5555-5555-4444", "mastercard", "4444"),
        ("4012888888881881", "visa", "1881"),  # any other valid number is approved
    ],
)
def test_card_payment_confirms_and_records_only_last4(client, alice, pending, seat_status, db, number, brand, last4):
    order = pending(seats=["A1", "A2"])
    r = _confirm(client, alice, order["id"], {**VISA, "number": number})

    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "CONFIRMED"
    assert body["paymentToken"] is None
    assert seat_status(SHOWING, "A1") == seat_status(SHOWING, "A2") == "SOLD"
    row = db.scalar(
        "SELECT row(status, amount, card_brand, card_last4)::text FROM payments WHERE order_id = :o",
        o=order["id"],
    )
    assert row == f"(APPROVED,{2 * PRICE:.2f},{brand},{last4})"


def test_amex_needs_a_four_digit_cvc(client, alice, pending):
    order = pending()
    amex = {**VISA, "number": "378282246310005"}

    assert _confirm(client, alice, order["id"], {**amex, "cvc": "123"}).json()["code"] == "INVALID_CARD"
    assert _confirm(client, alice, order["id"], {**amex, "cvc": "1234"}).status_code == 200


def test_card_works_without_patched_token(client, alice, pending):
    order = pending()
    assert order["paymentToken"] is None
    assert _confirm(client, alice, order["id"], VISA).status_code == 200


def test_missing_details_with_card_keeps_order_pending(client, alice, pending, seat_status, gateway_calls):
    order = pending(details=False)
    r = _confirm(client, alice, order["id"], VISA)

    assert r.status_code == 409
    assert r.json()["code"] == "ORDER_INCOMPLETE"
    assert "passengerName" in r.json()["message"]
    assert client.get(f"/orders/{order['id']}", headers=alice).json()["status"] == "PENDING"
    assert seat_status(SHOWING, "A1") == "HELD"
    assert gateway_calls == []


# ---- Declines: the order is cancelled and the seats are free at once ----
@pytest.mark.parametrize(
    "card, decline_code",
    [
        ({**VISA, "number": "4000000000000002"}, "card_declined"),
        ({**VISA, "number": "4000000000009995"}, "insufficient_funds"),
        ({**VISA, "expMonth": 12, "expYear": 2026}, "expired_card"),  # clock is Jan 2027
    ],
)
def test_declined_card_cancels_and_releases_immediately(
    client, alice, bob, pending, seat_status, db, card, decline_code
):
    order = pending(seats=["A1", "A2"])
    r = _confirm(client, alice, order["id"], card)

    assert r.status_code == 402
    assert r.json()["code"] == "PAYMENT_DECLINED"
    assert decline_code in r.json()["message"]
    assert db.order_status(order["id"]) == "CANCELLED"
    assert seat_status(SHOWING, "A1") == seat_status(SHOWING, "A2") == "AVAILABLE"
    assert db.scalar("SELECT count(*) FROM holds WHERE order_id = :o", o=order["id"]) == 0
    assert db.scalar("SELECT decline_code FROM payments WHERE order_id = :o", o=order["id"]) == decline_code
    assert db.scalar("SELECT count(*) FROM tickets") == 0

    other = client.post("/orders", headers=bob, json={"showingId": SHOWING, "seats": ["A1", "A2"]})
    assert other.status_code == 201


def test_declined_order_cannot_be_retried(client, alice, pending, gateway_calls):
    order = pending()
    _confirm(client, alice, order["id"], {**VISA, "number": "4000000000000002"})
    r = _confirm(client, alice, order["id"], VISA)

    assert r.status_code == 409
    assert r.json()["code"] == "ORDER_NOT_PENDING"
    assert gateway_calls == ["charge_card"]  # the retry never reached the gateway


# ---- Malformed card: a 400 the user can fix, not a decline ----
@pytest.mark.parametrize(
    "change",
    [
        {"number": "4242424242424241"},  # checksum wrong
        {"number": "4242-abcd-4242-4242"},
        {"number": "4242"},
        {"cvc": "12"},
        {"cvc": "abc"},
    ],
)
def test_malformed_card_keeps_order_pending(client, alice, pending, seat_status, db, change):
    order = pending()
    r = _confirm(client, alice, order["id"], {**VISA, **change})

    assert r.status_code == 400
    assert r.json()["code"] == "INVALID_CARD"
    assert db.order_status(order["id"]) == "PENDING"
    assert seat_status(SHOWING, "A1") == "HELD"
    assert db.scalar("SELECT count(*) FROM payments") == 0
    assert _confirm(client, alice, order["id"], VISA).status_code == 200  # fix it and pay


@pytest.mark.parametrize("change", [{"expMonth": 13}, {"expYear": 99999}, {"cvc": None}])
def test_card_validation_errors_do_not_echo_the_card(client, alice, pending, change):
    order = pending()
    card = {k: v for k, v in {**VISA, **change}.items() if v is not None}
    r = _confirm(client, alice, order["id"], card)

    assert r.status_code == 422
    assert "4242" not in r.text
    assert "987" not in r.text


# ---- The card number and CVC are never stored or logged ----
def test_card_number_and_cvc_are_never_stored_or_logged(client, alice, pending, db, caplog):
    caplog.set_level(logging.DEBUG)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.INFO)  # logs every SQL parameter
    try:
        order = pending()
        number = "5105105105105100"
        r = client.post(
            f"/orders/{order['id']}/confirm",
            headers={**alice, "Idempotency-Key": "pay-1"},
            json={"card": {**VISA, "number": number, "cvc": "731"}},
        )
    finally:
        logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)

    assert r.status_code == 200
    assert "INSERT INTO payments" in caplog.text  # the SQL log really was on
    assert number not in caplog.text and "'731'" not in caplog.text
    stored = db.all_text()
    assert number not in stored
    assert db.scalar("SELECT card_last4 FROM payments") == "5100"
    assert db.scalar("SELECT count(*) FROM payments WHERE row(payments.*)::text LIKE '%731%'") == 0


def test_card_details_are_hidden_in_reprs():
    card = payments.CardDetails(number="4242424242424242", expMonth=1, expYear=2030, cvc="987")
    assert "4242424242424242" not in repr(card) and "987" not in repr(card)
    assert "4242424242424242" not in str(card.model_dump())


# ---- The 7-minute hold ----
def test_hold_is_seven_minutes(client, alice, pending):
    order = pending()
    assert orders_impl.HOLD_MINUTES == 7
    assert order["holdExpiresAt"] != order["createdAt"]


def _at(ts: str, delta: timedelta) -> str:
    return (datetime.fromisoformat(ts.replace("Z", "+00:00")) + delta).isoformat()


def test_seat_is_held_until_the_last_second(client, alice, pending, seat_status, frozen):
    order = pending()
    frozen.move_to(_at(order["createdAt"], timedelta(minutes=6, seconds=59)))

    assert seat_status(SHOWING, "A1") == "HELD"
    assert _confirm(client, alice, order["id"], VISA).status_code == 200


def test_at_seven_minutes_the_seat_is_free_for_anyone(client, alice, bob, pending, seat_status, frozen):
    order = pending()
    frozen.move_to(order["holdExpiresAt"])  # exactly createdAt + 7:00

    assert seat_status(SHOWING, "A1") == "AVAILABLE"
    r = client.post("/orders", headers=bob, json={"showingId": SHOWING, "seats": ["A1"]})
    assert r.status_code == 201


def test_late_confirm_is_rejected_without_charging(client, alice, pending, frozen, db, gateway_calls):
    order = pending()
    frozen.tick(timedelta(minutes=7, seconds=1))
    r = _confirm(client, alice, order["id"], VISA)

    assert r.status_code == 409
    assert r.json()["code"] == "ORDER_NOT_PENDING"
    assert gateway_calls == []
    assert db.scalar("SELECT count(*) FROM payments") == 0
    assert db.order_status(order["id"]) == "EXPIRED"  # the expiry was committed, not rolled back


def test_late_confirm_with_patched_token_is_rejected_without_charging(client, alice, pending, frozen, gateway_calls):
    order = pending()
    client.patch(f"/orders/{order['id']}", headers=alice, json={"paymentToken": "tok_visa"})
    frozen.tick(timedelta(minutes=8))

    assert _confirm(client, alice, order["id"]).status_code == 409
    assert gateway_calls == []


# ---- The payment token is short-lived ----
@pytest.mark.parametrize("ending", ["confirm", "decline", "cancel", "expire", "abandon"])
def test_payment_token_is_never_returned_and_not_kept(client, alice, bob, pending, db, frozen, ending):
    token = "tok_chargeDeclined" if ending == "decline" else "tok_only_for_this_test"
    order = pending()
    url = f"/orders/{order['id']}"
    r = client.patch(url, headers=alice, json={"paymentToken": token})
    assert r.json()["paymentToken"] is None
    assert token in db.all_text()  # needed until the order is confirmed

    if ending in ("confirm", "decline"):
        r = client.post(f"{url}/confirm", headers={**alice, "Idempotency-Key": "k1"})
        assert r.status_code == (200 if ending == "confirm" else 402)
    elif ending == "cancel":
        assert client.delete(url, headers=alice).status_code == 204
    else:
        frozen.tick(timedelta(minutes=7, seconds=1))
        if ending == "expire":
            assert client.get(url, headers=alice).json()["status"] == "EXPIRED"
        else:  # nobody looks at it again: the next order, by anyone, sweeps it
            client.post("/orders", headers=bob, json={"showingId": "shw_10310", "seats": ["A1"]})
            assert db.order_status(order["id"]) == "EXPIRED"

    assert token not in db.all_text()
