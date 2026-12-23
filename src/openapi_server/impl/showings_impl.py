# server/src/openapi_server/impl/showings_impl.py
#
# The real logic for the /showings endpoints, backed by Postgres.
# The generated files (showings_api.py, showings_api_base.py) stay untouched:
# showings_api.py automatically finds this class because it lives in the impl folder.

from datetime import date, datetime
from typing import Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload
from starlette.concurrency import run_in_threadpool

from openapi_server import clock
from openapi_server.apis.showings_api_base import BaseShowingsApi
from openapi_server.db import transaction
from openapi_server.db.models import Hall, Hold, OrderSeat, Seat, Showing
from openapi_server.errors import ApiError
from openapi_server.models.seat import Seat as SeatModel
from openapi_server.models.showing import Showing as ShowingModel


# ---- Queries shared with orders_impl ----
def showing_query():
    return select(Showing).options(joinedload(Showing.movie), joinedload(Showing.hall))


def to_model(s: Showing, starts_at: Optional[datetime] = None) -> ShowingModel:
    """The API view of a showing. Times are shown in the cinema's own time zone.
    An order passes the start time it was made for."""
    return ShowingModel(
        id=s.id,
        movie_id=s.movie_id,
        movie_title=s.movie.title,
        theater_name=s.hall.cinema_name,
        location=s.hall.location,
        hall_number=s.hall.number,
        starts_at=(starts_at or s.starts_at).astimezone(ZoneInfo(s.hall.timezone)),
        price_per_seat=float(s.price_per_seat),
        currency=s.currency,
    )


def active_hold_filter(now: datetime):
    """A hold counts while it is permanent (demo) or not yet expired."""
    return or_(Hold.expires_at.is_(None), Hold.expires_at > now)


def sold_seat_ids(session: Session, showing_id: str) -> Set[int]:
    return set(
        session.scalars(
            select(OrderSeat.seat_id).where(
                OrderSeat.showing_id == showing_id, OrderSeat.status == "SOLD"
            )
        )
    )


def held_seats(session: Session, showing_id: str, now: datetime) -> Dict[int, Optional[str]]:
    """seat_id -> order_id (None for a demo hold) for every active hold."""
    return dict(
        session.execute(
            select(Hold.seat_id, Hold.order_id).where(
                Hold.showing_id == showing_id, active_hold_filter(now)
            )
        ).all()
    )


def hall_seats(session: Session, hall_id: int) -> List[Seat]:
    return list(
        session.scalars(
            select(Seat)
            .where(Seat.hall_id == hall_id)
            .order_by(func.length(Seat.row_label), Seat.row_label, Seat.number)
        )
    )


def _find_showing(session: Session, showing_id: str) -> Showing:
    showing = session.scalar(showing_query().where(Showing.id == showing_id))
    if showing is None:
        raise ApiError(404, "SHOWING_NOT_FOUND", f"No showing with id '{showing_id}'.")
    return showing


# ---- Sync implementations (run in the thread pool) ----
def list_showings(movie_id: Optional[str], var_date: Optional[date], city: Optional[str]) -> List[ShowingModel]:
    query = showing_query().join(Showing.hall).order_by(Showing.starts_at, Showing.id)
    if movie_id:
        query = query.where(Showing.movie_id == movie_id)
    if city:
        query = query.where(Hall.location.icontains(city, autoescape=True))
    if var_date:
        # The date as the cinema sees it, not the UTC date.
        query = query.where(func.date(func.timezone(Hall.timezone, Showing.starts_at)) == var_date)
    with transaction() as session:
        return [to_model(s) for s in session.scalars(query)]  # empty list = 200 with []


def get_showing(showing_id: str) -> ShowingModel:
    with transaction() as session:
        return to_model(_find_showing(session, showing_id))


def seat_map(showing_id: str) -> List[SeatModel]:
    now = clock.now()
    with transaction() as session:
        showing = _find_showing(session, showing_id)
        sold = sold_seat_ids(session, showing_id)
        held = held_seats(session, showing_id, now)
        return [
            SeatModel(
                seat_number=seat.label,
                status="SOLD" if seat.id in sold else "HELD" if seat.id in held else "AVAILABLE",
            )
            for seat in hall_seats(session, showing.hall_id)
        ]


# ---- The implementation ----
class ShowingsImpl(BaseShowingsApi):

    async def showings_get(self, movie_id: Optional[str], var_date, city: Optional[str]) -> List[ShowingModel]:
        """GET /showings - all showings, optionally filtered by movie, date and city."""
        return await run_in_threadpool(list_showings, movie_id, var_date, city)

    async def showings_showing_id_get(self, showingId: str) -> ShowingModel:
        """GET /showings/{showingId} - one showing, or 404."""
        return await run_in_threadpool(get_showing, showingId)

    async def showings_showing_id_seats_get(self, showingId: str) -> List[SeatModel]:
        """GET /showings/{showingId}/seats - seat map, or 404."""
        return await run_in_threadpool(seat_map, showingId)
