"""Tickets: one per sold seat, a QR code per ticket, and validation at the door.

Hand-written (not part of openapi.yaml), like auth.py.

    GET  /orders/{orderId}/tickets                    owner only
    GET  /orders/{orderId}/tickets/{ticketId}         owner only
    GET  /orders/{orderId}/tickets/{ticketId}/qr      owner only, image/png
    POST /door/validate                               X-Door-Key header only

Tickets are addressed by their public id; the secret code only travels in
response bodies, the QR image and the door request body - never in a URL,
because URLs are written to access logs.

Door validation is one atomic UPDATE ... WHERE used_at IS NULL: when two
scanners read the same ticket at the same moment, Postgres lets exactly one
UPDATE match, so one gets "valid" and the other "already_used".
"""

import hmac
import io
import os
from datetime import datetime
from typing import List, Literal, Optional
from zoneinfo import ZoneInfo

import qrcode
from fastapi import APIRouter, Header, Response, Security
from pydantic import BaseModel, Field
from qrcode.image.pure import PyPNGImage
from sqlalchemy import select, text
from sqlalchemy.orm import Session, joinedload

from openapi_server import clock
from openapi_server.db import transaction
from openapi_server.db.models import Order, OrderSeat, Showing, Ticket, User
from openapi_server.errors import ApiError
from openapi_server.models.extra_models import TokenModel
from openapi_server.security_api import get_token_bearerAuth

TicketStatus = Literal["VALID", "USED", "VOID"]


class TicketOut(BaseModel):
    id: str
    code: str = Field(..., description="Secret; this is what the QR code contains.")
    status: TicketStatus
    seat: str
    showing_id: str = Field(..., alias="showingId")
    movie_title: str = Field(..., alias="movieTitle")
    theater_name: str = Field(..., alias="theaterName")
    hall_number: int = Field(..., alias="hallNumber")
    starts_at: datetime = Field(..., alias="startsAt")
    used_at: Optional[datetime] = Field(None, alias="usedAt")
    qr_url: str = Field(..., alias="qrUrl")

    model_config = {"populate_by_name": True}


class DoorScan(BaseModel):
    code: str = Field(..., max_length=128)
    showing_id: Optional[str] = Field(
        None, alias="showingId", max_length=64,
        description="The showing this door is admitting. A ticket for another showing is invalid.",
    )

    model_config = {"populate_by_name": True}


class DoorTicket(BaseModel):
    id: str
    seat: str
    showing_id: str = Field(..., alias="showingId")
    movie_title: str = Field(..., alias="movieTitle")
    starts_at: datetime = Field(..., alias="startsAt")
    used_at: Optional[datetime] = Field(None, alias="usedAt")

    model_config = {"populate_by_name": True}


class DoorResult(BaseModel):
    result: Literal["valid", "already_used", "invalid"]
    reason: Optional[Literal["UNKNOWN_CODE", "ORDER_CANCELLED", "WRONG_SHOWING"]] = None
    ticket: Optional[DoorTicket] = None


# ---- Helpers ----
def qr_png(code: str) -> bytes:
    """The QR image for a ticket code, made locally (pure Python, no network)."""
    qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=4)
    qr.add_data(code)
    qr.make(fit=True)
    buffer = io.BytesIO()
    qr.make_image(image_factory=PyPNGImage).save(buffer)
    return buffer.getvalue()


def _status(ticket: Ticket) -> TicketStatus:
    if ticket.order_seat.status != "SOLD":
        return "VOID"
    return "USED" if ticket.used_at else "VALID"


def _local_start(order: Order) -> datetime:
    """When the ticket is for: the start time saved on the order."""
    return order.showing_starts_at.astimezone(ZoneInfo(order.showing.hall.timezone))


def _ticket_query():
    return select(Ticket).options(
        joinedload(Ticket.order_seat), joinedload(Ticket.seat)
    ).order_by(Ticket.order_seat_id)


def _owned_order(session: Session, order_id: str, username: str) -> Order:
    order = session.scalar(
        select(Order)
        .join(User, Order.user_id == User.id)
        .where(Order.id == order_id, User.username == username)
        .options(
            joinedload(Order.showing).joinedload(Showing.movie),
            joinedload(Order.showing).joinedload(Showing.hall),
        )
    )
    if order is None:  # also for other users' orders: don't reveal that it exists
        raise ApiError(404, "ORDER_NOT_FOUND", "The requested order does not exist.")
    return order


def _to_out(order: Order, ticket: Ticket) -> TicketOut:
    showing = order.showing
    return TicketOut(
        id=ticket.id,
        code=ticket.code,
        status=_status(ticket),
        seat=ticket.seat.label,
        showing_id=showing.id,
        movie_title=showing.movie.title,
        theater_name=showing.hall.cinema_name,
        hall_number=showing.hall.number,
        starts_at=_local_start(order),
        used_at=ticket.used_at,
        qr_url=f"/orders/{order.id}/tickets/{ticket.id}/qr",
    )


def _owned_ticket(session: Session, order_id: str, ticket_id: str, username: str):
    order = _owned_order(session, order_id, username)
    ticket = session.scalar(_ticket_query().where(Ticket.id == ticket_id, Ticket.order_id == order.id))
    if ticket is None:
        raise ApiError(404, "TICKET_NOT_FOUND", "The requested ticket does not exist.")
    return order, ticket


# ---- Owner endpoints ----
router = APIRouter(tags=["Tickets"])


@router.get("/orders/{orderId}/tickets", response_model=List[TicketOut], response_model_by_alias=True)
def list_tickets(orderId: str, token: TokenModel = Security(get_token_bearerAuth)) -> List[TicketOut]:
    """The order's tickets, one per seat. Empty until the order is CONFIRMED."""
    with transaction() as session:
        order = _owned_order(session, orderId, token.sub)
        tickets = session.scalars(_ticket_query().where(Ticket.order_id == order.id)).all()
        return [_to_out(order, t) for t in tickets]


@router.get("/orders/{orderId}/tickets/{ticketId}", response_model=TicketOut, response_model_by_alias=True)
def get_ticket(orderId: str, ticketId: str, token: TokenModel = Security(get_token_bearerAuth)) -> TicketOut:
    with transaction() as session:
        order, ticket = _owned_ticket(session, orderId, ticketId, token.sub)
        return _to_out(order, ticket)


@router.get(
    "/orders/{orderId}/tickets/{ticketId}/qr",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}, "description": "QR code with the ticket code"}},
)
def ticket_qr(orderId: str, ticketId: str, token: TokenModel = Security(get_token_bearerAuth)) -> Response:
    with transaction() as session:
        _, ticket = _owned_ticket(session, orderId, ticketId, token.sub)
        code = ticket.code
    # The image is the ticket itself: keep it out of shared caches.
    return Response(qr_png(code), media_type="image/png", headers={"Cache-Control": "no-store"})


# ---- Door ----
door_router = APIRouter(tags=["Door"])


def _require_door_key(provided: Optional[str]) -> None:
    """Until the admin role exists (phase 4), scanners authenticate with DOOR_API_KEY."""
    expected = os.environ.get("DOOR_API_KEY", "")
    if not expected:
        raise ApiError(503, "DOOR_SCANNING_DISABLED", "Door scanning is not configured on this server.")
    if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
        raise ApiError(401, "INVALID_DOOR_KEY", "A valid X-Door-Key header is required.")


@door_router.post("/door/validate", response_model=DoorResult, response_model_exclude_none=True)
def validate_ticket(
    scan: DoorScan,
    x_door_key: Optional[str] = Header(None, alias="X-Door-Key", max_length=256),
) -> DoorResult:
    """Validate a scanned ticket and mark it used. Always 200 with a `result`:
    valid (let them in), already_used, or invalid (with a reason)."""
    _require_door_key(x_door_key)
    code = scan.code.strip().upper()
    now = clock.now()
    with transaction() as session:
        # The atomic part: only one concurrent scan can flip used_at from NULL.
        admitted = session.execute(
            text(
                """
                UPDATE tickets t SET used_at = :now
                FROM order_seats os
                WHERE t.code = :code
                  AND t.used_at IS NULL
                  AND os.id = t.order_seat_id AND os.status = 'SOLD'
                  AND (CAST(:showing_id AS varchar) IS NULL OR t.showing_id = :showing_id)
                RETURNING t.id
                """
            ),
            {"now": now, "code": code, "showing_id": scan.showing_id},
        ).scalar()

        ticket = session.scalar(
            _ticket_query()
            .where(Ticket.code == code)
            .options(
                joinedload(Ticket.order_seat)
                .joinedload(OrderSeat.order)
                .joinedload(Order.showing)
                .joinedload(Showing.movie),
                joinedload(Ticket.order_seat)
                .joinedload(OrderSeat.order)
                .joinedload(Order.showing)
                .joinedload(Showing.hall),
            )
            .execution_options(populate_existing=True)
        )
        if ticket is None:
            return DoorResult(result="invalid", reason="UNKNOWN_CODE")

        showing = ticket.order_seat.order.showing
        info = DoorTicket(
            id=ticket.id,
            seat=ticket.seat.label,
            showing_id=showing.id,
            movie_title=showing.movie.title,
            starts_at=_local_start(ticket.order_seat.order),
            used_at=ticket.used_at,
        )
        if admitted:
            return DoorResult(result="valid", ticket=info)
        if ticket.order_seat.status != "SOLD":
            return DoorResult(result="invalid", reason="ORDER_CANCELLED", ticket=info)
        if scan.showing_id is not None and scan.showing_id != ticket.showing_id:
            return DoorResult(result="invalid", reason="WRONG_SHOWING", ticket=info)
        return DoorResult(result="already_used", ticket=info)
