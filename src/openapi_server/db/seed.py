"""Demo data: two cinema chains, realistic halls, showings in the coming weeks.

`python -m openapi_server.db init` seeds an empty database once; the tests call
`reset()``reset()` before every test.

Showings are scheduled relative to today, so the demo never runs out of future
showings: each has a number of days and an Israel wall-clock time. `init` also
calls `refresh_demo_dates()`, which moves showings that have already started.
DEMO_ANCHOR_DATE=YYYY-MM-DD replaces "today" (the tests pin it).

Halls are described row by row with `rows()`, e.g. a hall with 4 narrow front
rows and 8 wide back rows is `rows(4, 14) + rows(8, 18)`. Row letters skip I and
O like most real cinemas do (they look like 1 and 0 on a ticket).
"""

import os
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Dict, List, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, func, insert, select, text, update
from sqlalchemy.orm import Session

from openapi_server import clock
from openapi_server.db.models import (
    Base,
    Hall,
    Hold,
    Movie,
    Order,
    OrderSeat,
    Seat,
    Showing,
)

LOCAL_TZ = ZoneInfo("Asia/Jerusalem")


def anchor_date() -> date:
    pinned = os.environ.get("DEMO_ANCHOR_DATE")
    return date.fromisoformat(pinned) if pinned else clock.now().astimezone(LOCAL_TZ).date()


def demo_starts_at(days: int, local_time: str) -> datetime:
    """`days` after the anchor at an Israel wall-clock time; zoneinfo picks +02:00 or +03:00."""
    day = anchor_date() + timedelta(days=days)
    return datetime.combine(day, time.fromisoformat(local_time), tzinfo=LOCAL_TZ)


def demo_sale_time() -> datetime:
    """When the box-office sales were made: a week before the anchor."""
    return demo_starts_at(-7, "11:00")


ROW_LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"  # no I, no O


def rows(count: int, seats_per_row: int) -> List[int]:
    """`count` rows of `seats_per_row` seats each; concatenate for uneven halls."""
    return [seats_per_row] * count


def row_labels(layout: List[int]) -> List[str]:
    return [ROW_LETTERS[i] for i in range(len(layout))]


def seat_labels(layout: List[int]) -> List[str]:
    """Every seat in a layout in display order: A1, A2, ..., B1, ..."""
    return [f"{r}{n}" for r, width in zip(row_labels(layout), layout) for n in range(1, width + 1)]


MOVIES = {
    "mov_lotr1": ("The Fellowship of the Ring", 178),
    "mov_lotr2": ("The Two Towers", 179),
    "mov_dune2": ("Dune: Part Two", 166),
    "mov_interstellar": ("Interstellar", 169),
    "mov_oppenheimer": ("Oppenheimer", 180),
    "mov_spirited": ("Spirited Away", 125),
    "mov_inception": ("Inception", 148),
}

# (cinema, location, hall number) -> row widths
HALLS: Dict[Tuple[str, str, int], List[int]] = {
    ("Cinema City Glilot", "Glilot, Tel Aviv", 7): rows(4, 14) + rows(8, 18),
    ("Cinema City Glilot", "Glilot, Tel Aviv", 11): rows(3, 8),  # VIP recliners
    ("Cinema City Jerusalem", "Jerusalem", 1): rows(10, 16),
    ("Cinema City Jerusalem", "Jerusalem", 9): rows(3, 16) + rows(9, 20),
    ("Cinema City Rishon LeZion", "Rishon LeZion", 4): rows(10, 16),
    ("Cinema City Rishon LeZion", "Rishon LeZion", 6): rows(8, 12),
    ("Cinema Planet Haifa", "Haifa", 3): rows(9, 14),
    ("Cinema Planet Rishonim", "Rishonim, Rishon LeZion", 12): rows(4, 18) + rows(12, 24),
    ("Cinema Planet Rishonim", "Rishonim, Rishon LeZion", 3): rows(10, 14),
    ("Cinema Planet Jerusalem", "Jerusalem", 2): rows(8, 12),
    ("Cinema Planet Beer Sheva", "Beer Sheva", 5): rows(10, 16),
    ("Cinema Planet Beer Sheva", "Beer Sheva", 8): rows(11, 18),
}


def _hall(cinema: str, number: int) -> Tuple[str, str, int]:
    return next(key for key in HALLS if key[0] == cinema and key[2] == number)


# id, movie, hall, (days after the anchor, local time), price
SHOWINGS = [
    # ---- Cinema City ----
    ("shw_10293", "mov_lotr1", _hall("Cinema City Glilot", 7), (6, "20:30"), "49.90"),
    ("shw_30101", "mov_dune2", _hall("Cinema City Glilot", 11), (10, "22:00"), "72.00"),
    ("shw_20511", "mov_interstellar", _hall("Cinema City Jerusalem", 1), (6, "21:00"), "42.00"),
    ("shw_50301", "mov_oppenheimer", _hall("Cinema City Jerusalem", 9), (12, "20:15"), "52.00"),
    ("shw_10310", "mov_lotr2", _hall("Cinema City Rishon LeZion", 4), (8, "19:45"), "47.00"),
    ("shw_40202", "mov_spirited", _hall("Cinema City Rishon LeZion", 6), (14, "16:30"), "38.50"),
    # ---- Cinema Planet ----
    ("shw_10294", "mov_lotr1", _hall("Cinema Planet Haifa", 3), (7, "18:00"), "45.00"),
    ("shw_20530", "mov_interstellar", _hall("Cinema Planet Rishonim", 12), (9, "21:30"), "64.00"),
    ("shw_60401", "mov_inception", _hall("Cinema Planet Rishonim", 3), (20, "21:00"), "46.00"),
    ("shw_40201", "mov_spirited", _hall("Cinema Planet Jerusalem", 2), (7, "11:00"), "36.00"),
    ("shw_30102", "mov_dune2", _hall("Cinema Planet Beer Sheva", 5), (6, "20:00"), "39.00"),
    ("shw_50302", "mov_oppenheimer", _hall("Cinema Planet Beer Sheva", 8), (16, "19:00"), "44.00"),
]
CURRENCY = "ILS"


def layout_of(showing_id: str) -> List[int]:
    return HALLS[next(s[2] for s in SHOWINGS if s[0] == showing_id)]


# Seats sold at the box office before the site opened (one CONFIRMED order per showing).
DEMO_SOLD: Dict[str, List[str]] = {
    "shw_10293": ["A1", "A2", "B3"],
    "shw_30101": seat_labels(layout_of("shw_30101")),  # sold-out VIP showing
    "shw_20511": ["C5", "C6"],
    "shw_50301": [f"{r}{n}" for r in "DEFG" for n in range(9, 13)],  # centre block
    "shw_10310": ["D5", "D6", "E5", "E6"],
    "shw_10294": ["B4", "B5"],
    "shw_20530": ["F6", "F7", "F8", "E6", "E7"],
    "shw_40201": ["B2", "B3"],
    "shw_50302": ["C4", "C5", "C6"],
}
# Seats the cinema blocks permanently (camera position, broken recliner, ...).
DEMO_HELD: Dict[str, List[str]] = {
    "shw_10293": ["A5", "A6"],
    "shw_20530": ["F9", "F10"],
}


def seed(session: Session) -> None:
    """Insert all demo data. Expects empty tables."""
    seed_catalog(session)
    seed_sales(session)


def seed_catalog(session: Session) -> None:
    """Movies, halls with their seats, and showings."""
    session.execute(
        insert(Movie),
        [{"id": k, "title": t, "duration_minutes": d} for k, (t, d) in MOVIES.items()],
    )

    hall_ids = {}
    for key in HALLS:
        cinema, location, number = key
        hall_ids[key] = session.execute(
            insert(Hall)
            .values(cinema_name=cinema, location=location, number=number)
            .returning(Hall.id)
        ).scalar_one()

    session.execute(
        insert(Seat),
        [
            {"hall_id": hall_ids[key], "row_label": row, "number": n, "label": f"{row}{n}"}
            for key, layout in HALLS.items()
            for row, width in zip(row_labels(layout), layout)
            for n in range(1, width + 1)
        ],
    )

    session.execute(
        insert(Showing),
        [
            {
                "id": sid,
                "movie_id": movie,
                "hall_id": hall_ids[hall],
                "starts_at": demo_starts_at(*starts),
                "price_per_seat": Decimal(price),
                "currency": CURRENCY,
            }
            for sid, movie, hall, starts, price in SHOWINGS
        ],
    )


def seed_sales(session: Session) -> None:
    """The box-office sales and the permanently blocked seats."""

    def seat_ids(showing_id: str, labels: List[str]) -> List[int]:
        found = dict(
            session.execute(
                select(Seat.label, Seat.id)
                .join(Showing, Showing.hall_id == Seat.hall_id)
                .where(Showing.id == showing_id, Seat.label.in_(labels))
            ).all()
        )
        return [found[label] for label in labels]

    prices = {s[0]: Decimal(s[4]) for s in SHOWINGS}
    starts = dict(session.execute(select(Showing.id, Showing.starts_at)).all())
    sold_at = demo_sale_time()
    session.execute(
        insert(Order),
        [
            {
                "id": f"ord_boxoffice_{sid[4:]}",
                "user_id": None,
                "showing_id": sid,
                "status": "CONFIRMED",
                "total_price": prices[sid] * len(labels),
                "currency": CURRENCY,
                "showing_starts_at": starts[sid],
                "created_at": sold_at,
                "confirmed_at": sold_at,
            }
            for sid, labels in DEMO_SOLD.items()
        ],
    )
    session.execute(
        insert(OrderSeat),
        [
            {"order_id": f"ord_boxoffice_{sid[4:]}", "showing_id": sid, "seat_id": seat, "status": "SOLD"}
            for sid, labels in DEMO_SOLD.items()
            for seat in seat_ids(sid, labels)
        ],
    )
    session.execute(
        insert(Hold),
        [
            {"showing_id": sid, "seat_id": seat}
            for sid, labels in DEMO_HELD.items()
            for seat in seat_ids(sid, labels)
        ],
    )


def seed_if_empty(session: Session) -> bool:
    """Seed once. The advisory lock stops two containers seeding at the same time."""
    session.execute(text("SELECT pg_advisory_xact_lock(20270204)"))
    if session.scalar(select(func.count()).select_from(Movie)):
        return False
    seed(session)
    return True


def refresh_demo_dates(session: Session) -> int:
    """Give demo showings that have already started a new future date. Returns how many.

    Customers' orders keep the start time they were made for (orders.showing_starts_at);
    showings that are not part of the demo data are never touched."""
    now = clock.now()
    moved = 0
    for sid, _, _, starts, _ in SHOWINGS:
        new_start = demo_starts_at(*starts)
        if new_start <= now:
            continue  # pinned to a past anchor
        moved += session.execute(
            update(Showing).where(Showing.id == sid, Showing.starts_at <= now).values(starts_at=new_start)
        ).rowcount
    return moved


CATALOG_TABLES = ("movies", "halls", "seats", "showings")
SALES_TABLES = (
    "users", "orders", "order_seats", "holds", "payments", "idempotency_keys", "tickets",
)
_catalog_fingerprint: Dict[str, str] = {}


def _fingerprint(session: Session) -> str:
    """A hash of every catalog row, so reset() can tell whether a test changed it."""
    parts = " || ".join(
        f"(SELECT coalesce(md5(string_agg(t::text, ',' ORDER BY t::text)), '') FROM {table} t)"
        for table in CATALOG_TABLES
    )
    return session.execute(text(f"SELECT md5({parts})")).scalar_one()


def reset(engine: Engine) -> None:
    """Back to pristine demo data. For tests only.

    Sales tables are always wiped and re-seeded. The catalog (~2000 seats) is only
    rebuilt when its fingerprint shows something changed it, which keeps a test
    reset at a few milliseconds."""
    key = engine.url.render_as_string()
    with Session(engine) as session, session.begin():
        if _catalog_fingerprint.get(key) == _fingerprint(session):
            session.execute(text(f"TRUNCATE {', '.join(SALES_TABLES)} RESTART IDENTITY CASCADE"))
            seed_sales(session)
            return
        tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
        session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        seed(session)
        _catalog_fingerprint[key] = _fingerprint(session)
