from datetime import timedelta

import pytest

from openapi_server.db import seed
from openapi_server.impl import orders_impl

SHOWING_FIELDS = {
    "id", "movieId", "movieTitle", "theaterName", "location", "hallNumber", "startsAt", "pricePerSeat", "currency",
}


def _ids(response):
    return {s["id"] for s in response.json()}


# ---- GET /showings ----
def test_list_all_showings(client):
    r = client.get("/showings")

    assert r.status_code == 200
    assert _ids(r) == {s[0] for s in seed.SHOWINGS}
    for showing in r.json():
        assert set(showing) == SHOWING_FIELDS


def test_movie_id_from_a_showing_works_as_a_filter(client):
    movie_id = client.get("/showings/shw_30101").json()["movieId"]
    assert _ids(client.get("/showings", params={"movieId": movie_id})) == {"shw_30101", "shw_30102"}


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"city": "jerusalem"}, {"shw_20511", "shw_50301", "shw_40201"}),
        ({"city": "JERUSALEM"}, {"shw_20511", "shw_50301", "shw_40201"}),
        ({"city": "rishon"}, {"shw_10310", "shw_40202", "shw_20530", "shw_60401"}),
        ({"date": "2027-02-04"}, {"shw_10293", "shw_20511", "shw_30102"}),
        ({"movieId": "mov_dune2"}, {"shw_30101", "shw_30102"}),
        ({"movieId": "mov_interstellar", "city": "rishon"}, {"shw_20530"}),
        ({"date": "2027-02-04", "city": "beer sheva"}, {"shw_30102"}),
    ],
)
def test_list_showings_filters(client, params, expected):
    r = client.get("/showings", params=params)

    assert r.status_code == 200
    assert _ids(r) == expected


def test_list_showings_no_match_is_empty_list(client):
    r = client.get("/showings", params={"city": "Eilat"})

    assert r.status_code == 200
    assert r.json() == []


def test_list_showings_invalid_date(client):
    assert client.get("/showings", params={"date": "02-10-2026"}).status_code == 422


# ---- GET /showings/{showingId} ----
def test_get_showing(client):
    r = client.get("/showings/shw_10293")

    assert r.status_code == 200
    assert r.json() == {
        "id": "shw_10293",
        "movieId": "mov_lotr1",
        "movieTitle": "The Fellowship of the Ring",
        "theaterName": "Cinema City Glilot",
        "location": "Glilot, Tel Aviv",
        "hallNumber": 7,
        "startsAt": "2027-02-04T20:30:00+02:00",
        "pricePerSeat": 49.9,
        "currency": "ILS",
    }


def test_get_unknown_showing(client):
    r = client.get("/showings/shw_nope")

    assert r.status_code == 404
    assert r.json() == {"code": "SHOWING_NOT_FOUND", "message": "No showing with id 'shw_nope'."}


# ---- GET /showings/{showingId}/seats ----
@pytest.mark.parametrize("showing_id", sorted(s[0] for s in seed.SHOWINGS))
def test_seat_map_matches_layout_and_demo_state(client, showing_id):
    r = client.get(f"/showings/{showing_id}/seats")

    assert r.status_code == 200
    statuses = {s["seatNumber"]: s["status"] for s in r.json()}
    assert [s["seatNumber"] for s in r.json()] == seed.seat_labels(seed.layout_of(showing_id))  # row order
    assert {s for s, st in statuses.items() if st == "SOLD"} == set(seed.DEMO_SOLD.get(showing_id, []))
    assert {s for s, st in statuses.items() if st == "HELD"} == set(seed.DEMO_HELD.get(showing_id, []))


def test_sold_out_showing(client):
    seats = client.get("/showings/shw_30101/seats").json()

    assert seats and all(s["status"] == "SOLD" for s in seats)


def test_expired_hold_shows_as_available(client, alice, bob, seat_status, frozen, db):
    client.post("/orders", headers=alice, json={"showingId": "shw_40202", "seats": ["A1"]})
    assert seat_status("shw_40202", "A1") == "HELD"
    frozen.tick(timedelta(minutes=orders_impl.HOLD_MINUTES, seconds=1))

    assert seat_status("shw_40202", "A1") == "AVAILABLE"
    # The stale hold row is cleared lazily, when someone else claims the seat.
    r = client.post("/orders", headers=bob, json={"showingId": "shw_40202", "seats": ["A1"]})
    assert r.status_code == 201
    assert db.scalar("SELECT count(*) FROM holds WHERE showing_id = 'shw_40202'") == 1


def test_seat_map_unknown_showing(client):
    r = client.get("/showings/shw_nope/seats")

    assert r.status_code == 404
    assert r.json()["code"] == "SHOWING_NOT_FOUND"
