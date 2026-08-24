"""
Venues, seating layouts, show listings, browse/filter, and organiser revenue.

Everything an admin or organiser sets up, plus the read side customers use to
find something to book.
"""

import time
from typing import Optional

from . import database


class CatalogueError(Exception):
    """Customer-facing problem with a venue or show request."""


def now() -> int:
    return int(time.time())


def _row_labels(count: int) -> list[str]:
    """
    Row names for a layout: A..Z, then AA, AB, ...

    Spreadsheet-style rather than stopping at Z, so a 30-row arena does not
    silently produce duplicate labels - which would collide with the UNIQUE
    index on (section_id, row_label, seat_number) and fail the whole build.
    """
    labels = []
    for index in range(count):
        label = ""
        n = index
        while True:
            label = chr(ord("A") + n % 26) + label
            n = n // 26 - 1
            if n < 0:
                break
        labels.append(label)
    return labels


# ---------------------------------------------------------------------------
# Venues (admin)
# ---------------------------------------------------------------------------

def create_venue(name: str, city: str, sections: list[dict]) -> dict:
    """
    Create a venue and materialise every seat in it.

    `sections` is [{"name": "Premium", "rows": 4, "seats_per_row": 10}, ...],
    ordered nearest-the-stage first.

    Seats are inserted as rows rather than being generated on read. See the note
    in schema.sql: real layouts develop holes, and a derived grid cannot
    represent one without a second exceptions table that then has to be joined
    everywhere anyway.
    """
    if not name.strip() or not city.strip():
        raise CatalogueError("A venue needs a name and a city.")
    if not sections:
        raise CatalogueError("Add at least one seating section.")

    total_seats = 0
    for section in sections:
        rows = int(section.get("rows", 0))
        per_row = int(section.get("seats_per_row", 0))
        if not section.get("name", "").strip():
            raise CatalogueError("Every section needs a name.")
        if rows < 1 or per_row < 1:
            raise CatalogueError("Sections need at least one row and one seat per row.")
        total_seats += rows * per_row

    # A guard, not a business rule: without it a typo like 9999 rows would build
    # millions of seat rows and hang the request.
    if total_seats > 5000:
        raise CatalogueError("That layout exceeds 5000 seats. Split it into venues.")

    at = now()
    with database.write_transaction() as connection:
        venue_id = connection.execute(
            "INSERT INTO venues (name, city, created_at) VALUES (?, ?, ?)",
            (name.strip(), city.strip(), at),
        ).lastrowid

        for order, section in enumerate(sections):
            section_id = connection.execute(
                "INSERT INTO sections (venue_id, name, display_order) VALUES (?, ?, ?)",
                (venue_id, section["name"].strip(), order),
            ).lastrowid

            rows = int(section["rows"])
            per_row = int(section["seats_per_row"])
            connection.executemany(
                "INSERT INTO seats (section_id, row_label, seat_number) VALUES (?, ?, ?)",
                [
                    (section_id, label, number)
                    for label in _row_labels(rows)
                    for number in range(1, per_row + 1)
                ],
            )

    return get_venue(venue_id)


def get_venue(venue_id: int) -> Optional[dict]:
    with database.read_connection() as connection:
        venue = connection.execute(
            "SELECT id, name, city FROM venues WHERE id = ?", (venue_id,)
        ).fetchone()
        if not venue:
            return None
        sections = connection.execute(
            """
            SELECT sec.id, sec.name, sec.display_order,
                   COUNT(s.id) AS seat_count
            FROM sections sec LEFT JOIN seats s ON s.section_id = sec.id
            WHERE sec.venue_id = ?
            GROUP BY sec.id
            ORDER BY sec.display_order
            """,
            (venue_id,),
        ).fetchall()

    return {
        "id": venue["id"],
        "name": venue["name"],
        "city": venue["city"],
        "sections": [dict(row) for row in sections],
        "total_seats": sum(row["seat_count"] for row in sections),
    }


def list_venues() -> list[dict]:
    with database.read_connection() as connection:
        ids = [
            row["id"]
            for row in connection.execute("SELECT id FROM venues ORDER BY name")
        ]
    return [get_venue(venue_id) for venue_id in ids]


# ---------------------------------------------------------------------------
# Shows (organiser)
# ---------------------------------------------------------------------------

def create_show(
    organiser_id: int,
    venue_id: int,
    title: str,
    kind: str,
    description: str,
    starts_at: int,
    prices: dict,
) -> dict:
    """
    List a movie or concert at a venue with per-section pricing.

    `prices` maps section_id -> price in minor units. Every section of the venue
    must be priced: an unpriced section would render as bookable seats that
    total zero at checkout, which is worse than refusing to create the show.
    """
    if not title.strip():
        raise CatalogueError("Give the show a title.")
    if kind not in ("movie", "concert"):
        raise CatalogueError("Kind must be 'movie' or 'concert'.")
    if starts_at <= now():
        raise CatalogueError("The start time must be in the future.")

    at = now()
    with database.write_transaction() as connection:
        venue = connection.execute(
            "SELECT id FROM venues WHERE id = ?", (venue_id,)
        ).fetchone()
        if not venue:
            raise CatalogueError("That venue does not exist.")

        section_ids = [
            row["id"]
            for row in connection.execute(
                "SELECT id FROM sections WHERE venue_id = ?", (venue_id,)
            )
        ]

        normalised = {}
        for section_id in section_ids:
            raw = prices.get(str(section_id), prices.get(section_id))
            if raw is None:
                raise CatalogueError("Set a price for every section.")
            price = int(raw)
            if price < 0:
                raise CatalogueError("Prices cannot be negative.")
            normalised[section_id] = price

        show_id = connection.execute(
            """
            INSERT INTO shows
                (organiser_id, venue_id, title, kind, description, starts_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (organiser_id, venue_id, title.strip(), kind,
             description.strip(), starts_at, at),
        ).lastrowid

        connection.executemany(
            "INSERT INTO show_prices (show_id, section_id, price_minor) VALUES (?, ?, ?)",
            [(show_id, sid, price) for sid, price in normalised.items()],
        )

    return list_shows(show_id=show_id)[0]


def list_shows(
    *,
    show_id: Optional[int] = None,
    organiser_id: Optional[int] = None,
    kind: Optional[str] = None,
    city: Optional[str] = None,
    search: Optional[str] = None,
    include_past: bool = False,
) -> list[dict]:
    """
    Browse shows with optional filters.

    Availability is computed in the same query rather than by calling seat_map
    per show, which would be one full seat scan for every card on the browse
    page. The correlated subqueries here read the seat and claim counts
    directly, so the whole listing is a single round trip.
    """
    at = now()
    clauses = []
    params: list = []

    if show_id is not None:
        clauses.append("sh.id = ?")
        params.append(show_id)
    if organiser_id is not None:
        clauses.append("sh.organiser_id = ?")
        params.append(organiser_id)
    if kind:
        clauses.append("sh.kind = ?")
        params.append(kind)
    if city:
        clauses.append("v.city = ? COLLATE NOCASE")
        params.append(city)
    if search:
        # LIKE is already case-insensitive for ASCII in SQLite, which is why
        # there is no COLLATE here.
        clauses.append("(sh.title LIKE ? OR sh.description LIKE ?)")
        term = "%{}%".format(search.strip())
        params.extend([term, term])
    if not include_past:
        clauses.append("sh.starts_at > ?")
        params.append(at)

    where = "WHERE " + " AND ".join(clauses) if clauses else ""

    sql = """
        SELECT sh.id, sh.title, sh.kind, sh.description, sh.starts_at,
               sh.organiser_id, u.full_name AS organiser_name,
               v.id AS venue_id, v.name AS venue_name, v.city,
               (SELECT COUNT(*) FROM seats s
                  JOIN sections sec ON sec.id = s.section_id
                 WHERE sec.venue_id = v.id) AS total_seats,
               -- Same availability rule as seats._status_of: booked, offered,
               -- or a live hold. Kept in step deliberately, so a card that says
               -- "sold out" and a seat map with no free seats never disagree.
               (SELECT COUNT(*) FROM seat_claims c
                 WHERE c.show_id = sh.id
                   AND (c.state IN ('booked', 'offered') OR c.expires_at > ?))
                   AS taken_seats,
               (SELECT MIN(price_minor) FROM show_prices WHERE show_id = sh.id) AS from_price_minor
        FROM shows sh
        JOIN venues v ON v.id = sh.venue_id
        JOIN users u  ON u.id = sh.organiser_id
        {where}
        ORDER BY sh.starts_at ASC
    """.format(where=where)

    with database.read_connection() as connection:
        rows = connection.execute(sql, (at, *params)).fetchall()

    result = []
    for row in rows:
        available = max(0, row["total_seats"] - row["taken_seats"])
        result.append({
            "id": row["id"],
            "title": row["title"],
            "kind": row["kind"],
            "description": row["description"],
            "starts_at": row["starts_at"],
            "organiser_id": row["organiser_id"],
            "organiser_name": row["organiser_name"],
            "venue_id": row["venue_id"],
            "venue_name": row["venue_name"],
            "city": row["city"],
            "total_seats": row["total_seats"],
            "available_seats": available,
            "sold_out": available == 0,
            "from_price_minor": row["from_price_minor"] or 0,
        })
    return result


def list_cities() -> list[str]:
    """Cities that currently have an upcoming show, for the browse filter."""
    with database.read_connection() as connection:
        rows = connection.execute(
            """
            SELECT DISTINCT v.city FROM venues v
            JOIN shows sh ON sh.venue_id = v.id
            WHERE sh.starts_at > ?
            ORDER BY v.city
            """,
            (now(),),
        ).fetchall()
    return [row["city"] for row in rows]


# ---------------------------------------------------------------------------
# Organiser reporting
# ---------------------------------------------------------------------------

def show_report(show_id: int, organiser_id: int) -> Optional[dict]:
    """
    Bookings and revenue for one show.

    Revenue counts confirmed bookings only. Cancelled ones are reported
    separately as refunded rather than being netted off silently, because
    "we sold 40,000 and refunded 3,000" and "we sold 37,000" are different
    facts and an organiser needs both.
    """
    with database.read_connection() as connection:
        show = connection.execute(
            """
            SELECT sh.id, sh.title, sh.kind, sh.starts_at, sh.organiser_id,
                   v.id AS venue_id, v.name AS venue_name, v.city
            FROM shows sh JOIN venues v ON v.id = sh.venue_id
            WHERE sh.id = ?
            """,
            (show_id,),
        ).fetchone()

        if not show or show["organiser_id"] != organiser_id:
            return None

        totals = connection.execute(
            """
            SELECT
              -- COALESCE because SUM over zero rows is NULL, not 0, and a show
              -- with no bookings yet would otherwise report "null bookings".
              COALESCE(SUM(CASE WHEN state = 'confirmed' THEN 1 ELSE 0 END), 0)
                  AS confirmed_bookings,
              COALESCE(SUM(CASE WHEN state = 'cancelled' THEN 1 ELSE 0 END), 0)
                  AS cancelled_bookings,
              COALESCE(SUM(CASE WHEN state = 'confirmed' THEN total_minor END), 0)
                  AS revenue_minor,
              COALESCE(SUM(CASE WHEN state = 'cancelled' THEN total_minor END), 0)
                  AS refunded_minor
            FROM bookings WHERE show_id = ?
            """,
            (show_id,),
        ).fetchone()

        by_section = connection.execute(
            """
            SELECT sec.name AS section_name,
                   p.price_minor,
                   (SELECT COUNT(*) FROM seats s2 WHERE s2.section_id = sec.id) AS total_seats,
                   COUNT(c.id) AS seats_sold
            FROM sections sec
            LEFT JOIN show_prices p ON p.show_id = ? AND p.section_id = sec.id
            LEFT JOIN seats s ON s.section_id = sec.id
            LEFT JOIN seat_claims c
                   ON c.seat_id = s.id AND c.show_id = ? AND c.state = 'booked'
            WHERE sec.venue_id = ?
            GROUP BY sec.id
            ORDER BY sec.display_order
            """,
            (show_id, show_id, show["venue_id"]),
        ).fetchall()

        waiting = connection.execute(
            """
            SELECT sec.name AS section_name, COUNT(*) AS waiting
            FROM waitlist_entries w JOIN sections sec ON sec.id = w.section_id
            WHERE w.show_id = ? AND w.state IN ('waiting', 'offered')
            GROUP BY sec.id ORDER BY sec.display_order
            """,
            (show_id,),
        ).fetchall()

    sections = [
        {
            "section_name": row["section_name"],
            "price_minor": row["price_minor"] or 0,
            "total_seats": row["total_seats"],
            "seats_sold": row["seats_sold"],
            "revenue_minor": row["seats_sold"] * (row["price_minor"] or 0),
            "fill_percent": round(100 * row["seats_sold"] / row["total_seats"], 1)
            if row["total_seats"] else 0.0,
        }
        for row in by_section
    ]

    seats_sold = sum(section["seats_sold"] for section in sections)
    total_seats = sum(section["total_seats"] for section in sections)

    return {
        "show": {
            "id": show["id"],
            "title": show["title"],
            "kind": show["kind"],
            "starts_at": show["starts_at"],
            "venue_name": show["venue_name"],
            "city": show["city"],
        },
        "confirmed_bookings": totals["confirmed_bookings"],
        "cancelled_bookings": totals["cancelled_bookings"],
        "revenue_minor": totals["revenue_minor"],
        "refunded_minor": totals["refunded_minor"],
        "seats_sold": seats_sold,
        "total_seats": total_seats,
        "fill_percent": round(100 * seats_sold / total_seats, 1) if total_seats else 0.0,
        "sections": sections,
        "waitlist": [dict(row) for row in waiting],
    }
