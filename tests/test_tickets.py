"""Tickets, QR codes, and validation at the door."""

import io
import threading
from concurrent.futures import ThreadPoolExecutor

import png
import pytest
import qrcode
from fastapi.testclient import TestClient

from openapi_server.tickets import qr_png

SHOWING = "shw_40202"
BASE32 = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")


def _scan(client, door, code, showing_id=None):
    body = {"code": code} if showing_id is None else {"code": code, "showingId": showing_id}
    r = client.post("/door/validate", headers=door, json=body)
    assert r.status_code == 200, r.json()
    return r.json()


# ---- Issuing ----
def test_one_ticket_per_seat_with_unguessable_codes(client, alice, buy, tickets):
    order = buy(alice, seats=["B1", "B2", "B3"])
    issued = tickets(alice, order["id"])

    assert sorted(t["seat"] for t in issued) == ["B1", "B2", "B3"]
    assert all(t["status"] == "VALID" and t["usedAt"] is None for t in issued)
    codes = [t["code"] for t in issued]
    assert len(set(codes)) == 3
    assert all(len(c) == 32 and set(c) <= BASE32 for c in codes)  # 160 random bits
    t = issued[0]
    assert t["showingId"] == SHOWING and t["movieTitle"] == "Spirited Away"
    assert t["startsAt"] == "2027-02-12T16:30:00+02:00"
    assert t["qrUrl"] == f"/orders/{order['id']}/tickets/{t['id']}/qr"
    assert t["code"] not in t["qrUrl"]  # the secret never goes into a URL


def test_pending_order_has_no_tickets(client, alice):
    order = client.post("/orders", headers=alice, json={"showingId": SHOWING, "seats": ["A1"]}).json()
    assert client.get(f"/orders/{order['id']}/tickets", headers=alice).json() == []


def test_get_single_ticket(client, alice, buy, tickets):
    order = buy(alice)
    t = tickets(alice, order["id"])[0]
    r = client.get(f"/orders/{order['id']}/tickets/{t['id']}", headers=alice)

    assert r.status_code == 200
    assert r.json() == t


def test_unknown_ticket_is_404(client, alice, buy):
    order = buy(alice)
    r = client.get(f"/orders/{order['id']}/tickets/tkt_nope", headers=alice)
    assert r.status_code == 404
    assert r.json()["code"] == "TICKET_NOT_FOUND"


# ---- QR ----
def _png_modules(data: bytes, box: int = 8, border: int = 4):
    """Read the PNG back into the QR module grid (True = dark)."""
    width, height, rows, _ = png.Reader(file=io.BytesIO(data)).read()
    rows = [list(r) for r in rows]
    n = width // box - 2 * border
    return [[rows[(border + y) * box][(border + x) * box] == 0 for x in range(n)] for y in range(n)]


def test_qr_is_a_png_encoding_the_ticket_code(client, alice, buy, tickets):
    order = buy(alice)
    t = tickets(alice, order["id"])[0]
    r = client.get(t["qrUrl"], headers=alice)

    assert r.status_code == 200
    assert r.headers["content-type"] == "image/png"
    assert r.headers["cache-control"] == "no-store"
    assert r.content == qr_png(t["code"])
    expected = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=0)
    expected.add_data(t["code"])
    expected.make(fit=True)
    assert _png_modules(r.content) == expected.get_matrix()


# ---- Door validation ----
def test_first_scan_is_valid_second_is_already_used(client, alice, buy, tickets, door):
    order = buy(alice)
    code = tickets(alice, order["id"])[0]["code"]

    first = _scan(client, door, code, SHOWING)
    second = _scan(client, door, code, SHOWING)

    assert first["result"] == "valid"
    assert first["ticket"]["seat"] == "A1" and first["ticket"]["usedAt"]
    assert second["result"] == "already_used"
    assert second["ticket"]["usedAt"] == first["ticket"]["usedAt"]
    assert tickets(alice, order["id"])[0]["status"] == "USED"


def test_scan_tolerates_case_and_whitespace(client, alice, buy, tickets, door):
    order = buy(alice)
    code = tickets(alice, order["id"])[0]["code"]
    assert _scan(client, door, f"  {code.lower()}\n")["result"] == "valid"


@pytest.mark.parametrize("code", ["A" * 32, "", "not a code", "x" * 128])
def test_unknown_code_is_invalid(client, door, code):
    assert _scan(client, door, code) == {"result": "invalid", "reason": "UNKNOWN_CODE"}


def test_cancelled_order_tickets_are_invalid(client, alice, buy, tickets, door):
    order = buy(alice)
    code = tickets(alice, order["id"])[0]["code"]
    assert client.delete(f"/orders/{order['id']}", headers=alice).status_code == 204

    result = _scan(client, door, code)
    assert result["result"] == "invalid" and result["reason"] == "ORDER_CANCELLED"
    assert tickets(alice, order["id"])[0]["status"] == "VOID"


def test_ticket_for_another_showing_is_invalid_and_not_used_up(client, alice, buy, tickets, door):
    order = buy(alice)
    code = tickets(alice, order["id"])[0]["code"]

    wrong = _scan(client, door, code, "shw_10293")
    assert wrong["result"] == "invalid" and wrong["reason"] == "WRONG_SHOWING"
    assert _scan(client, door, code, SHOWING)["result"] == "valid"


def test_order_with_a_scanned_ticket_cannot_be_cancelled(client, alice, buy, tickets, door, seat_status):
    order = buy(alice, seats=["A1", "A2"])
    _scan(client, door, tickets(alice, order["id"])[0]["code"])
    r = client.delete(f"/orders/{order['id']}", headers=alice)

    assert r.status_code == 409
    assert r.json()["code"] == "ORDER_NOT_CANCELLABLE"
    assert seat_status(SHOWING, "A2") == "SOLD"


def test_simultaneous_scans_admit_exactly_once(app, alice, buy, tickets, door):
    order = buy(alice)
    code = tickets(alice, order["id"])[0]["code"]
    scanners = 10
    barrier = threading.Barrier(scanners)

    def scan(_):
        client = TestClient(app)
        barrier.wait()
        return client.post("/door/validate", headers=door, json={"code": code}).json()["result"]

    with ThreadPoolExecutor(max_workers=scanners) as pool:
        results = list(pool.map(scan, range(scanners)))

    assert sorted(results) == ["already_used"] * (scanners - 1) + ["valid"]
