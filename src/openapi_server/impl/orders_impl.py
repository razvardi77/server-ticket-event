# server/src/openapi_server/impl/orders_impl.py
#
# The real logic for the /orders endpoints, backed by Postgres.
# orders_api.py automatically finds this class because it lives in the impl folder.
#
# Lifecycle: PENDING (seats held) -> CONFIRMED (seats sold)
#                                 -> CANCELLED (DELETE, seats released)
#                                 -> EXPIRED (hold ran out, seats released - no request needed)
# An order can be cancelled (a CONFIRMED one is refunded) only until
# CANCEL_CUTOFF_HOURS before the showing starts.
#
# Concurrency: every request that changes seat state runs in ONE transaction that
# starts by locking the showing row (SELECT ... FOR NO KEY UPDATE). Requests for
# the same showing therefore queue up, in this process or any other worker, and the
# "are these seats free?" check can't go stale before the write. The unique
# constraints on holds and on sold order_seats back this up at the database level.

import base64
import os
import re
import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, List, Optional, Tuple
from zoneinfo import ZoneInfo

from fastapi import Response
from pydantic import validate_email
from pydantic_core import PydanticCustomError
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload
from starlette.concurrency import run_in_threadpool

from openapi_server import clock, idempotency
from openapi_server.apis.orders_api_base import BaseOrdersApi
from openapi_server.db import transaction
from openapi_server.db.models import Hold, Order, OrderSeat, Payment, Seat, Showing, Ticket, User
from openapi_server.errors import ApiError
from openapi_server.payments import GATEWAY, TOKEN_PATTERN, ConfirmRequest
from openapi_server.impl.showings_impl import (
    held_seats,
    showing_query,
    sold_seat_ids,
    to_model,
)
from openapi_server.models.order import Order as OrderModel
from openapi_server.models.order_create_request import OrderCreateRequest
from openapi_server.models.order_patch_request import OrderPatchRequest

HOLD_MINUTES = int(os.environ.get("ORDER_HOLD_MINUTES", "7"))
# Cancelling (and refunding) closes this long before the showing starts.
CANCEL_CUTOFF_HOURS = float(os.environ.get("CANCEL_CUTOFF_HOURS", "3"))

_ORDER_LOAD = (
    selectinload(Order.seats).joinedload(OrderSeat.seat),
    joinedload(Order.showing).joinedload(Showing.movie),
    joinedload(Order.showing).joinedload(Showing.hall),
)


# ---- Loading and locking ----
def _not_found() -> ApiError:
    return ApiError(404, "ORDER_NOT_FOUND", "The requested order does not exist.")


def _lock_showing(session: Session, showing_id: str) -> Optional[Showing]:
    """Take the per-showing write lock, then load the showing. None if it doesn't exist.

    NO KEY UPDATE (not plain UPDATE) so inserts that merely reference the showing
    through a foreign key are not blocked by it."""
    locked = session.scalar(
        select(Showing.id).where(Showing.id == showing_id).with_for_update(key_share=True)  # FOR NO KEY UPDATE
    )
    if locked is None:
        return None
    return session.scalar(showing_query().where(Showing.id == showing_id))


def _owned_order_query(order_id: str, username: str):
    return (
        select(Order)
        .join(User, Order.user_id == User.id)
        .where(Order.id == order_id, User.username == username)
        .options(*_ORDER_LOAD)
    )


def _is_overdue(order: Order, now: datetime) -> bool:
    return order.status == "PENDING" and order.hold_expires_at <= now


def _expire(session: Session, order: Order) -> None:
    """Hold ran out: mark the order EXPIRED and drop the holds it still owns.
    Only this order's holds - the seat may already be held by someone else."""
    order.status = "EXPIRED"
    order.payment_token = None
    for order_seat in order.seats:
        order_seat.status = "RELEASED"
    session.execute(delete(Hold).where(Hold.order_id == order.id))


def _locked_order(session: Session, order_id: str, username: str) -> Tuple[Order, datetime]:
    """The caller's order, loaded fresh after taking its showing's lock, with the
    hold expiry applied. Other users' orders are 404. Also returns the current time,
    read after the lock, so waiting for it never makes an expired hold look valid."""
    showing_id = session.scalar(
        select(Order.showing_id)
        .join(User, Order.user_id == User.id)
        .where(Order.id == order_id, User.username == username)
    )
    if showing_id is None:
        raise _not_found()
    _lock_showing(session, showing_id)
    order = session.scalar(
        _owned_order_query(order_id, username).execution_options(populate_existing=True)
    )
    now = clock.now()
    if _is_overdue(order, now):
        _expire(session, order)
    return order, now


def sweep_expired(limit: int = 100) -> int:
    """Expire abandoned PENDING orders, so their payment tokens don't stay in the
    database. Runs before each new order, in its own transaction. Showings that another
    request has locked are skipped, so this never waits."""
    with transaction() as session:
        now = clock.now()
        overdue = select(Order.showing_id).where(Order.status == "PENDING", Order.hold_expires_at <= now)
        showing_ids = session.scalars(
            select(Showing.id)
            .where(Showing.id.in_(overdue))
            .order_by(Showing.id)
            .with_for_update(key_share=True, skip_locked=True)
        ).all()
        orders = session.scalars(
            select(Order)
            .where(
                Order.showing_id.in_(showing_ids), Order.status == "PENDING", Order.hold_expires_at <= now
            )
            .options(selectinload(Order.seats))
            .order_by(Order.id)
            .limit(limit)
        ).all()
        for order in orders:
            _expire(session, order)
        return len(orders)


def _require_pending(order: Order) -> None:
    # commit_first: if _locked_order just expired the order, that sticks.
    if order.status != "PENDING":
        raise ApiError(
            409, "ORDER_NOT_PENDING", f"Order is {order.status}, not PENDING.", commit_first=True
        )


def _flush_or_conflict(session: Session) -> None:
    """Flush; a unique-constraint hit means another request got the seat first."""
    try:
        session.flush()
    except IntegrityError:
        raise ApiError(409, "SEATS_UNAVAILABLE", "One or more seats were just taken by another order.")


# ---- Seats ----
def _resolve_seats(session: Session, showing: Showing, labels: List[str]) -> List[Seat]:
    """The requested seats in request order. 400 if the list is malformed."""
    if not labels:
        raise ApiError(400, "INVALID_SEATS", "At least one seat is required.")
    if len(set(labels)) != len(labels):
        raise ApiError(400, "INVALID_SEATS", "The same seat appears more than once.")
    found = {
        seat.label: seat
        for seat in session.scalars(
            select(Seat).where(Seat.hall_id == showing.hall_id, Seat.label.in_(labels))
        )
    }
    bad = [label for label in labels if label not in found]
    if bad:
        raise ApiError(400, "INVALID_SEATS", f"No such seat(s): {', '.join(bad)}.")
    return [found[label] for label in labels]


def _ensure_free(
    session: Session, showing_id: str, seats: List[Seat], now: datetime, order_id: str = None
) -> None:
    """409 if any seat is sold, or held by anything other than this order."""
    sold = sold_seat_ids(session, showing_id)
    held = held_seats(session, showing_id, now)
    taken = [
        seat.label
        for seat in seats
        if seat.id in sold or (seat.id in held and (held[seat.id] is None or held[seat.id] != order_id))
    ]
    if taken:
        raise ApiError(409, "SEATS_UNAVAILABLE", f"Seat(s) no longer available: {', '.join(taken)}.")


def _hold(session: Session, order: Order, seats: List[Seat], now: datetime) -> None:
    """Hold the seats for the order until the order's own hold_expires_at.
    Changing seats never extends the original hold."""
    seat_ids = [seat.id for seat in seats]
    # Expired holds left behind by other orders are cleared here, lazily.
    session.execute(
        delete(Hold).where(
            Hold.showing_id == order.showing_id,
            Hold.seat_id.in_(seat_ids),
            Hold.expires_at <= now,
        )
    )
    mine = set(
        session.scalars(
            select(Hold.seat_id).where(Hold.order_id == order.id, Hold.seat_id.in_(seat_ids))
        )
    )
    session.add_all(
        Hold(showing_id=order.showing_id, seat_id=sid, order_id=order.id, expires_at=order.hold_expires_at)
        for sid in seat_ids
        if sid not in mine
    )
    _flush_or_conflict(session)


def _total(showing: Showing, seat_count: int) -> Decimal:
    return showing.price_per_seat * seat_count


def to_api(order: Order) -> OrderModel:
    """The API view of an order. The payment token is never sent back."""
    return OrderModel(
        id=order.id,
        status=order.status,
        showing_id=order.showing_id,
        showing=to_model(order.showing, order.showing_starts_at),
        seats=[order_seat.seat.label for order_seat in order.seats],
        passenger_name=order.passenger_name,
        contact_email=order.contact_email,
        payment_token=None,
        total_price=float(order.total_price),
        currency=order.currency,
        created_at=order.created_at,
        hold_expires_at=order.hold_expires_at,
    )


def _user_id(session: Session, username: str) -> int:
    return session.scalar(select(User.id).where(User.username == username))


def _new_ticket_code() -> str:
    """160 random bits as 32 base32 characters (A-Z, 2-7): unguessable, and in
    QR alphanumeric mode, so the code stays small and scans easily."""
    return base64.b32encode(secrets.token_bytes(20)).decode()


def _issue_tickets(session: Session, order: Order, now: datetime) -> None:
    session.add_all(
        Ticket(
            id=f"tkt_{secrets.token_hex(8)}",
            code=_new_ticket_code(),
            order_id=order.id,
            order_seat_id=order_seat.id,
            showing_id=order.showing_id,
            seat_id=order_seat.seat_id,
            issued_at=now,
        )
        for order_seat in order.seats
    )


# ---- Sync implementations (run in the thread pool) ----
def create_order(req: OrderCreateRequest, username: str, idem_key: Optional[str] = None) -> Tuple[Any, bool]:
    sweep_expired()
    with transaction() as session:
        user_id = _user_id(session, username)
        fingerprint = idempotency.request_hash("POST", "/orders", req)

        def work() -> OrderModel:
            showing = _lock_showing(session, req.showing_id)
            if showing is None:
                raise ApiError(400, "INVALID_SHOWING", f"No showing with id '{req.showing_id}'.")
            now = clock.now()  # after the lock
            if showing.starts_at <= now:
                raise ApiError(400, "SHOWING_STARTED", "This showing has already started.")
            seats = _resolve_seats(session, showing, req.seats)
            _ensure_free(session, showing.id, seats, now)

            order = Order(
                id=f"ord_{secrets.token_hex(6)}",
                user_id=user_id,
                showing=showing,
                status="PENDING",
                total_price=_total(showing, len(seats)),
                currency=showing.currency,
                showing_starts_at=showing.starts_at,
                created_at=now,
                hold_expires_at=now + timedelta(minutes=HOLD_MINUTES),
                seats=[OrderSeat(seat=seat, status="HELD") for seat in seats],
            )
            session.add(order)
            _flush_or_conflict(session)
            _hold(session, order, seats, now)
            return to_api(order)

        return idempotency.run(session, user_id, idem_key, fingerprint, 201, work)


def get_order(order_id: str, username: str) -> OrderModel:
    now = clock.now()
    with transaction() as session:
        order = session.scalar(_owned_order_query(order_id, username))
        if order is None:
            raise _not_found()
        if _is_overdue(order, now):  # writing is needed: redo it under the lock
            order, _ = _locked_order(session, order_id, username)
        return to_api(order)


def patch_order(order_id: str, req: OrderPatchRequest, username: str) -> OrderModel:
    """Change only the fields that were sent; validate everything before changing anything."""
    with transaction() as session:
        order, now = _locked_order(session, order_id, username)
        _require_pending(order)

        seats = None
        if req.seats is not None:
            seats = _resolve_seats(session, order.showing, req.seats)
            _ensure_free(session, order.showing_id, seats, now, order_id=order.id)
        if req.contact_email is not None:
            try:
                validate_email(req.contact_email)
            except PydanticCustomError:
                raise ApiError(400, "INVALID_EMAIL", f"'{req.contact_email}' is not a valid email address.")
        if req.payment_token is not None and not re.fullmatch(TOKEN_PATTERN, req.payment_token):
            # Never echo the value back: it may be a pasted card number.
            raise ApiError(
                400,
                "INVALID_PAYMENT_TOKEN",
                "paymentToken must be a gateway token (tok_...). Never send a card number here; "
                "send card details to POST /orders/{orderId}/confirm instead.",
            )

        if seats is not None:
            new_ids = {seat.id for seat in seats}
            session.execute(
                delete(Hold).where(Hold.order_id == order.id, Hold.seat_id.not_in(new_ids))
            )
            order.seats.clear()  # rebuilt in request order
            session.flush()
            order.seats.extend(OrderSeat(seat=seat, status="HELD") for seat in seats)
            order.total_price = _total(order.showing, len(seats))
            _hold(session, order, seats, now)
        if req.passenger_name is not None:
            order.passenger_name = req.passenger_name
        if req.contact_email is not None:
            order.contact_email = req.contact_email
        if req.payment_token is not None:
            order.payment_token = req.payment_token
        session.flush()
        return to_api(order)


def confirm_order(
    order_id: str, username: str, req: Optional[ConfirmRequest] = None, idem_key: Optional[str] = None
) -> Tuple[Any, bool]:
    """Checkout: charge the card (or the PATCHed token) and turn the hold into a sale.

    Declined -> the order is CANCELLED and its seats released, committed BEFORE
    the 402 goes out, so the seats are back on sale immediately. Retrying needs
    a new order. Missing details (409) and malformed cards (400) change nothing."""
    card = req.card if req else None
    with transaction() as session:
        user_id = _user_id(session, username)
        fingerprint = idempotency.request_hash("POST", f"/orders/{order_id}/confirm", req)

        def work() -> OrderModel:
            order, now = _locked_order(session, order_id, username)
            _require_pending(order)  # an expired hold is rejected here, before any charge

            missing = [
                name
                for name, value in [
                    ("passengerName", order.passenger_name),
                    ("contactEmail", order.contact_email),
                    ("paymentToken", order.payment_token or card),
                ]
                if not value
            ]
            if missing:
                raise ApiError(
                    409,
                    "ORDER_INCOMPLETE",
                    f"Set {', '.join(missing)} with PATCH (or send card details) before confirming.",
                )

            # The holds must still be ours (they are, unless something bypassed the lock).
            seat_ids = [order_seat.seat_id for order_seat in order.seats]
            still_held = session.scalars(
                select(Hold.seat_id).where(Hold.order_id == order.id, Hold.seat_id.in_(seat_ids))
            ).all()
            if len(still_held) != len(seat_ids):
                raise ApiError(409, "SEATS_UNAVAILABLE", "The hold on one or more seats was lost.")

            if card is not None:
                result = GATEWAY.charge_card(card, order.total_price, order.currency, now)
            else:
                result = GATEWAY.charge_token(order.payment_token, order.total_price, order.currency)
            order.payment_token = None  # charged or declined: not needed any more
            session.add(
                Payment(
                    id=f"pay_{secrets.token_hex(8)}",
                    order_id=order.id,
                    status="APPROVED" if result.approved else "DECLINED",
                    amount=order.total_price,
                    currency=order.currency,
                    charge_id=result.charge_id,
                    decline_code=result.decline_code,
                    card_brand=result.brand,
                    card_last4=result.last4,
                    created_at=now,
                )
            )
            session.execute(delete(Hold).where(Hold.order_id == order.id))

            if not result.approved:
                for order_seat in order.seats:
                    order_seat.status = "RELEASED"
                order.status = "CANCELLED"
                order.cancelled_at = now
                raise ApiError(
                    402,
                    "PAYMENT_DECLINED",
                    f"The payment gateway declined the charge ({result.decline_code}). "
                    "The order was cancelled and its seats released; create a new order to try again.",
                    commit_first=True,
                )

            for order_seat in order.seats:
                order_seat.status = "SOLD"
            order.status = "CONFIRMED"
            order.confirmed_at = now
            _flush_or_conflict(session)
            _issue_tickets(session, order, now)
            session.flush()
            return to_api(order)

        return idempotency.run(session, user_id, idem_key, fingerprint, 200, work)


def _require_cancellable_time(order: Order, now: datetime) -> None:
    """423 from CANCEL_CUTOFF_HOURS before the showing until it ends, 409 after that."""
    starts_at = order.showing_starts_at
    ends_at = starts_at + timedelta(minutes=order.showing.movie.duration_minutes)
    if now >= ends_at:
        raise ApiError(409, "ORDER_NOT_CANCELLABLE", "The showing has ended.")
    if now >= starts_at - timedelta(hours=CANCEL_CUTOFF_HOURS):
        local_end = ends_at.astimezone(ZoneInfo(order.showing.hall.timezone))
        raise ApiError(
            423,
            "ORDER_LOCKED",
            f"Orders for this showing are locked from {CANCEL_CUTOFF_HOURS:g} hours before it "
            f"starts until it ends at {local_end.isoformat()}.",
        )


def cancel_order(order_id: str, username: str) -> None:
    """Cancel; refunds a CONFIRMED order. Closed near the showing's start."""
    with transaction() as session:
        order, now = _locked_order(session, order_id, username)

        if order.status not in ("PENDING", "CONFIRMED"):
            raise ApiError(
                409, "ORDER_NOT_CANCELLABLE", f"Order is already {order.status}.", commit_first=True
            )
        _require_cancellable_time(order, now)

        if order.status == "PENDING":
            session.execute(delete(Hold).where(Hold.order_id == order.id))
        else:
            used = session.scalar(
                select(Ticket.id).where(Ticket.order_id == order.id, Ticket.used_at.is_not(None)).limit(1)
            )
            if used:
                raise ApiError(409, "ORDER_NOT_CANCELLABLE", "A ticket of this order was already scanned at the door.")
            # Stand-in for the payment gateway refund call.

        for order_seat in order.seats:
            order_seat.status = "RELEASED"  # this also voids the order's tickets
        order.payment_token = None
        order.status = "CANCELLED"
        order.cancelled_at = now


def _reply(response: Response, result: Tuple[Any, bool]) -> Any:
    body, replayed = result
    if replayed:
        response.headers[idempotency.REPLAYED_HEADER] = "true"
    return body


# ---- The implementation ----
class OrdersImpl(BaseOrdersApi):

    async def orders_post(
        self,
        order_create_request: OrderCreateRequest,
        username: str,
        idempotency_key: Optional[str] = None,
        response: Optional[Response] = None,
    ) -> OrderModel:
        """POST /orders - create a PENDING order and hold its seats."""
        result = await run_in_threadpool(create_order, order_create_request, username, idempotency_key)
        return _reply(response or Response(), result)

    async def orders_order_id_get(self, orderId: str, username: str) -> OrderModel:
        """GET /orders/{orderId}"""
        return await run_in_threadpool(get_order, orderId, username)

    async def orders_order_id_patch(
        self, orderId: str, order_patch_request: OrderPatchRequest, username: str
    ) -> OrderModel:
        """PATCH /orders/{orderId} - change only the fields that were sent."""
        return await run_in_threadpool(patch_order, orderId, order_patch_request, username)

    async def orders_order_id_confirm_post(
        self,
        orderId: str,
        username: str,
        confirm_request: Optional[ConfirmRequest] = None,
        idempotency_key: Optional[str] = None,
        response: Optional[Response] = None,
    ) -> OrderModel:
        """POST /orders/{orderId}/confirm - checkout: charge and sell the seats."""
        result = await run_in_threadpool(confirm_order, orderId, username, confirm_request, idempotency_key)
        return _reply(response or Response(), result)

    async def orders_order_id_delete(self, orderId: str, username: str) -> None:
        """DELETE /orders/{orderId} - cancel; refunds a CONFIRMED order."""
        await run_in_threadpool(cancel_order, orderId, username)
