"""Local monitoring dashboard: live seat occupancy, booking failures and orphan seats.

    GET /dashboard              the page (also reached from GET /)
    GET /dashboard/api/state    one JSON snapshot: showings, seat grids, recent events
    GET /dashboard/events       Server-Sent Events: "state" when seats change,
                                "booking" for every recorded request, as it happens

Requests are recorded by `record_requests`, an HTTP middleware that main.py installs.
It keeps every order change (POST/PATCH/DELETE under /orders) and every 4xx/5xx
response, with the error code that `errors.ApiError` put on `request.state`.

The dashboard shows usernames and every order, so it only answers clients on this
machine (127.0.0.1 / ::1). Set DASHBOARD_ALLOW_REMOTE=1 to open it up, for example
when the server runs in Docker and the browser is on the host. docker-compose.yaml does
that, and publishes the port on 127.0.0.1 only.

Seats and orders come from Postgres. The activity feed is kept in memory: it covers this
process since it started.
"""

import asyncio
import json
import os
import time
from collections import Counter, defaultdict, deque
from datetime import datetime, timedelta
from importlib import resources
from itertools import count, groupby
from typing import Deque, List, Optional, Set

import jwt
from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse

from sqlalchemy import func, select
from sqlalchemy.orm import selectinload
from starlette.concurrency import run_in_threadpool

from openapi_server import auth, clock
from openapi_server.db import transaction
from openapi_server.db.models import Hold, Order, OrderSeat, Seat, Showing
from openapi_server.errors import ApiError
from openapi_server.impl import orders_impl, showings_impl

MAX_EVENTS = 500
POLL_SECONDS = 1  # how often the event stream looks for changes
HEARTBEAT_SECONDS = 15
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}

# Ring buffer of recorded requests, newest last, and running totals since start-up.
EVENTS: Deque[dict] = deque(maxlen=MAX_EVENTS)
TOTALS: Counter = Counter()
_TOTAL_KEYS = ("requests", "failed", "conflicts", "bookings_ok", "bookings_failed")
_ids = count(1)


# ---- Recording ----
def _username(request: Request) -> Optional[str]:
    """The token's user, if the request carried a valid one (never raises)."""
    header = request.headers.get("authorization", "")
    if not header.lower().startswith("bearer "):
        return None
    try:
        return auth.decode_access_token(header[7:]).get("sub")
    except jwt.PyJWTError:
        return None


def _stored_order(order_id: str) -> Optional[dict]:
    with transaction() as session:
        order = session.scalar(
            select(Order)
            .where(Order.id == order_id)
            .options(selectinload(Order.seats).joinedload(OrderSeat.seat))
        )
        if order is None:
            return None
        return {
            "orderId": order.id,
            "showingId": order.showing_id,
            "seats": [s.seat.label for s in order.seats],
        }


async def _order_context(path: str, body: bytes) -> dict:
    """showingId and seats for an order request, from the stored order or the body.

    Only these two fields are taken from the body: it may also carry card details."""
    parts = path.strip("/").split("/")
    if len(parts) >= 2:
        return await run_in_threadpool(_stored_order, parts[1]) or {}
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    seats = data.get("seats")
    return {
        "showingId": data.get("showingId"),
        "seats": seats if isinstance(seats, list) else None,
    }


def _action(method: str, path: str) -> str:
    if path.startswith("/orders"):
        if method == "POST" and path.rstrip("/") == "/orders":
            return "book"
        if path.endswith("/confirm"):
            return "confirm"
        return {"PATCH": "change", "DELETE": "cancel", "GET": "view"}.get(
            method, method
        )
    return path.strip("/").split("/")[0] or "root"


def record(event: dict) -> dict:
    event = {"id": next(_ids), "ts": clock.now().isoformat(), **event}
    status = event["status"]
    event["ok"] = status < 400
    EVENTS.append(event)
    TOTALS["requests"] += 1
    TOTALS["failed" if status >= 400 else "succeeded"] += 1
    if status == 409:
        TOTALS["conflicts"] += 1
    if event["action"] == "book":
        TOTALS["bookings_ok" if status < 400 else "bookings_failed"] += 1
    return event


async def record_requests(request: Request, call_next):
    """HTTP middleware: record order changes and every error response."""
    path = request.url.path
    if path.startswith("/dashboard") or path in ("/", "/docs", "/openapi.json", "/favicon.ico"):
        return await call_next(request)

    is_order_change = path.startswith("/orders") and request.method != "GET"
    body = await request.body() if is_order_change else b""
    started = time.perf_counter()
    response = await call_next(request)

    if is_order_change or response.status_code >= 400:
        error = getattr(request.state, "api_error", None)
        if error is None and response.status_code == 422:
            error = ("VALIDATION_ERROR", "The request body or parameters are invalid.")
        record(
            {
                "method": request.method,
                "path": path,
                "action": _action(request.method, path),
                "status": response.status_code,
                "code": error[0] if error else None,
                "message": error[1] if error else None,
                "user": _username(request),
                "ms": round((time.perf_counter() - started) * 1000, 1),
                **(await _order_context(path, body) if path.startswith("/orders") else {}),
            }
        )
    return response


# ---- Seat analysis ----
def find_orphans(row: List[str]) -> List[int]:
    """Indexes of orphan seats in one row of statuses.

    An orphan is a single free seat that no group of two can ever take: both sides are
    a taken seat or the end of the row, and at least one side is a taken seat.
    """
    orphans = []
    for i, status in enumerate(row):
        if status != "AVAILABLE":
            continue
        left = row[i - 1] if i > 0 else None
        right = row[i + 1] if i + 1 < len(row) else None
        if left == "AVAILABLE" or right == "AVAILABLE":
            continue
        if left is not None or right is not None:  # not a one-seat row
            orphans.append(i)
    return orphans


def _lock_state(showing: Showing, now: datetime) -> str:
    if now >= showing.starts_at + timedelta(minutes=showing.movie.duration_minutes):
        return "ended"
    if now >= showing.starts_at:
        return "playing"
    if now >= showing.starts_at - timedelta(hours=orders_impl.CANCEL_CUTOFF_HOURS):
        return "locked"
    return "open"


def showing_snapshot(
    showing: Showing, seats: List[Seat], sold: Set[int], held: Set[int], now: datetime
) -> dict:
    """One showing's card. `seats` are its hall's seats in display order."""
    rows, orphans = [], []
    counts = Counter()
    for letter, row_seats in groupby(seats, key=lambda s: s.row_label):
        row_seats = list(row_seats)
        statuses = [
            "SOLD" if s.id in sold else "HELD" if s.id in held else "AVAILABLE"
            for s in row_seats
        ]
        row_orphans = find_orphans(statuses)
        orphans += [row_seats[i].label for i in row_orphans]
        counts.update(statuses)
        rows.append({"row": letter, "seats": statuses, "orphans": row_orphans})

    capacity = len(seats)
    view = showings_impl.to_model(showing)
    return {
        "id": showing.id,
        "movieTitle": view.movie_title,
        "theaterName": view.theater_name,
        "hallNumber": view.hall_number,
        "startsAt": view.starts_at.isoformat(),
        "lock": _lock_state(showing, now),
        "capacity": capacity,
        "sold": counts["SOLD"],
        "held": counts["HELD"],
        "available": counts["AVAILABLE"],
        "occupancy": round((counts["SOLD"] + counts["HELD"]) / capacity, 4) if capacity else 0,
        "rows": rows,
        "orphans": orphans,
    }


def snapshot() -> dict:
    """Every showing's seat map. REPEATABLE READ: all queries see the same moment, so a
    seat that is being bought is never missing from both the holds and the sales."""
    now = clock.now()
    with transaction() as session:
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        showings = session.scalars(
            showings_impl.showing_query().order_by(Showing.starts_at, Showing.id)
        ).all()
        hall_seats = defaultdict(list)
        for seat in session.scalars(
            select(Seat).order_by(func.length(Seat.row_label), Seat.row_label, Seat.number)
        ):
            hall_seats[seat.hall_id].append(seat)
        sold, held = defaultdict(set), defaultdict(set)
        for showing_id, seat_id in session.execute(
            select(OrderSeat.showing_id, OrderSeat.seat_id).where(OrderSeat.status == "SOLD")
        ):
            sold[showing_id].add(seat_id)
        for showing_id, seat_id in session.execute(
            select(Hold.showing_id, Hold.seat_id).where(showings_impl.active_hold_filter(now))
        ):
            held[showing_id].add(seat_id)
        shows = [
            showing_snapshot(s, hall_seats[s.hall_id], sold[s.id], held[s.id], now)
            for s in showings
        ]
        orders = dict(
            session.execute(
                select(Order.status, func.count())
                .where(Order.user_id.is_not(None))  # not the demo box-office sales
                .group_by(Order.status)
            ).all()
        )
    return {
        "showings": shows,
        "summary": {
            "capacity": sum(s["capacity"] for s in shows),
            "sold": sum(s["sold"] for s in shows),
            "held": sum(s["held"] for s in shows),
            "orphans": sum(len(s["orphans"]) for s in shows),
            "orders": orders,
            **{k: TOTALS[k] for k in _TOTAL_KEYS},
        },
    }


# ---- Routes ----
def local_only(request: Request) -> None:
    if os.environ.get("DASHBOARD_ALLOW_REMOTE") == "1":
        return
    host = request.client.host if request.client else None
    if host not in LOCAL_HOSTS:
        raise ApiError(
            403, "DASHBOARD_LOCAL_ONLY", "The dashboard is only served to 127.0.0.1."
        )


router = APIRouter(include_in_schema=False, dependencies=[Depends(local_only)])


@router.get("/")
async def root() -> RedirectResponse:
    return RedirectResponse("/dashboard")


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page() -> HTMLResponse:
    page = resources.files("openapi_server").joinpath("dashboard.html").read_text("utf-8")
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@router.get("/dashboard/api/state")
async def dashboard_state() -> dict:
    return {**await run_in_threadpool(snapshot), "events": list(EVENTS)[-100:]}


def _sse(event: str, data, event_id: Optional[int] = None) -> str:
    head = f"id: {event_id}\n" if event_id is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


async def event_stream(request: Request, last_event_id: int = 0):
    """Send the full state first, then only what changed, until the browser leaves."""
    sent_state = None
    last_id = last_event_id
    last_beat = time.monotonic()
    yield "retry: 2000\n\n"
    while True:
        if await request.is_disconnected():
            return
        for event in [e for e in EVENTS if e["id"] > last_id]:
            last_id = event["id"]
            yield _sse("booking", event, event_id=last_id)
        state = await run_in_threadpool(snapshot)
        encoded = json.dumps(state, sort_keys=True)
        if encoded != sent_state:
            sent_state = encoded
            yield _sse("state", state)
        if time.monotonic() - last_beat > HEARTBEAT_SECONDS:
            last_beat = time.monotonic()
            yield ": keep-alive\n\n"
        await asyncio.sleep(POLL_SECONDS)


@router.get("/dashboard/events")
async def dashboard_events(request: Request) -> StreamingResponse:
    # On reconnect the browser sends Last-Event-ID, so no booking event is shown twice.
    try:
        last_id = int(request.headers.get("last-event-id", "0"))
    except ValueError:
        last_id = 0
    return StreamingResponse(
        event_stream(request, last_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


def reset() -> None:
    """Forget recorded events and totals (used by the tests)."""
    EVENTS.clear()
    TOTALS.clear()
