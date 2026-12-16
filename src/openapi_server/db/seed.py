"""Demo data: two cinema chains, realistic halls, showings in February 2027.

`python -m openapi_server.db init` seeds an empty database once; the tests call
`reset()` before every test. Times are Israel local time (+02:00 in February).

Halls are described row by row with `rows()`, e.g. a hall with 4 narrow front
rows and 8 wide back rows is `rows(4, 14) + rows(8, 18)`. Row letters skip I and
O like most real cinemas do (they look like 1 and 0 on a ticket).
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict, List, Tuple

from sqlalchemy import Engine, func, insert, select, text
from sqlalchemy.orm import Session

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


# id, movie, hall, starts at (local), price
SHOWINGS = [
    # ---- Cinema City ----
    ("shw_10293", "mov_lotr1", _hall("Cinema City Glilot", 7), "2027-02-04T20:30:00+02:00", "49.90"),
    ("shw_30101", "mov_dune2", _hall("Cinema City Glilot", 11), "2027-02-08T22:00:00+02:00", "72.00"),
    ("shw_20511", "mov_interstellar", _hall("Cinema City Jerusalem", 1), "2027-02-04T21:00:00+02:00", "42.00"),
    ("shw_50301", "mov_oppenheimer", _hall("Cinema City Jerusalem", 9), "2027-02-10T20:15:00+02:00", "52.00"),
    ("shw_10310", "mov_lotr2", _hall("Cinema City Rishon LeZion", 4), "2027-02-06T19:45:00+02:00", "47.00"),
    ("shw_40202", "mov_spirited", _hall("Cinema City Rishon LeZion", 6), "2027-02-12T16:30:00+02:00", "38.50"),
    # ---- Cinema Planet ----
    ("shw_10294", "mov_lotr1", _hall("Cinema Planet Haifa", 3), "2027-02-05T18:00:00+02:00", "45.00"),
    ("shw_20530", "mov_interstellar", _hall("Cinema Planet Rishonim", 12), "2027-02-07T21:30:00+02:00", "64.00"),
    ("shw_60401", "mov_inception", _hall("Cinema Planet Rishonim", 3), "2027-02-18T21:00:00+02:00", "46.00"),
    ("shw_40201", "mov_spirited", _hall("Cinema Planet Jerusalem", 2), "2027-02-05T11:00:00+02:00", "36.00"),
    ("shw_30102", "mov_dune2", _hall("Cinema Planet Beer Sheva", 5), "2027-02-04T20:00:00+02:00", "39.00"),
    ("shw_50302", "mov_oppenheimer", _hall("Cinema Planet Beer Sheva", 8), "2027-02-14T19:00:00+02:00", "44.00"),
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
DEMO_SALE_TIME = datetime(2027, 1, 1, 9, 0, tzinfo=timezone.utc)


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
                "starts_at": datetime.fromisoformat(starts),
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
                "created_at": DEMO_SALE_TIME,
                "confirmed_at": DEMO_SALE_TIME,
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
