"""
Seat state: reading the map, holding seats, releasing them, and expiry.

The rule the whole module is built around:

    A seat is unavailable if a seat_claims row exists for it AND that row is
    booked, or offered, or a hold that has not yet expired.

Everything else follows. Two things are worth pulling out of that sentence.

Note what is NOT in it: any notion of a cleanup job having run. An expired hold
is dead the instant its expires_at passes, because every read compares against
the clock. The background sweeper deletes those rows and tells browsers about it,
but it is never what makes them expire. That distinction is why a server restart,
a paused sweeper, or a slow tick cannot leak a seat.

Note also that an offer has no "not yet expired" qualifier. A hold that lapses is
free immediately; an offer that lapses is not, because that seat is owed to a
waitlist queue and the sweeper is about to hand it to the next person in line
rather than to whoever happens to be refreshing. Every read and every write in
this file agrees on that, which matters: a seat map that showed such a seat as
available would be inviting a click that claim_seats can only refuse.
"""

import secrets
import sqlite3
import time
from typing import Iterable, Optional

from . import config, database
from .realtime import broker

# Ceiling on seats per checkout. Without one, a script could hold an entire
# auditorium with a single request and hand every other customer a sold-out
# page for ten minutes. Eight is the usual cinema limit.
MAX_SEATS_PER_BOOKING = 8


class SeatUnavailable(Exception):
    """Raised when a requested seat is already claimed by somebody else."""

    def __init__(self, seat_ids: list[int]):
        self.seat_ids = seat_ids
        super().__init__("Some of those seats were taken while you were choosing.")


def now() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------
# Reading the map
# ---------------------------------------------------------------------------

def _status_of(claim_state: Optional[str], expires_at: Optional[int], at: int) -> str:
    """
    Turn a claim row into the status a customer sees.

    An expired hold reads as available even though the row is still sitting in
    the table, which is precisely the point - see the module docstring. An
    expired offer does not, for the reason given there.
    """
    if claim_state is None:
        return "available"
    if claim_state == "booked":
        return "booked"
    if claim_state == "offered":
        # Shown as 'held', not as its own status. Internally the difference is
        # everything; to a customer who is not the one being offered it, the only
        # relevant fact is that the seat is not theirs to take.
        return "held"
    if expires_at is not None and expires_at > at:
        return "held"
    return "available"


def seat_map(show_id: int, viewer_id: Optional[int] = None) -> dict:
    """
    The full seat map for one show, grouped into sections.

    One query for all seats, joined to their claims. The obvious alternative -
    fetch sections, then loop and fetch seats per section - turns a 400-seat
    venue into dozens of round trips for no benefit.
    """
    at = now()

    with database.read_connection() as connection:
        show = connection.execute(
            """
            SELECT sh.id, sh.title, sh.kind, sh.description, sh.starts_at,
                   sh.organiser_id, v.id AS venue_id, v.name AS venue_name, v.city
            FROM shows sh
            JOIN venues v ON v.id = sh.venue_id
            WHERE sh.id = ?
            """,
            (show_id,),
        ).fetchone()
        if not show:
            return {}

        prices = {
            row["section_id"]: row["price_minor"]
            for row in connection.execute(
                "SELECT section_id, price_minor FROM show_prices WHERE show_id = ?",
                (show_id,),
            )
        }

        rows = connection.execute(
            """
            SELECT s.id           AS seat_id,
                   s.row_label,
                   s.seat_number,
                   sec.id         AS section_id,
                   sec.name       AS section_name,
                   sec.display_order,
                   c.state        AS claim_state,
                   c.expires_at,
                   c.user_id      AS claim_user_id
            FROM seats s
            JOIN sections sec ON sec.id = s.section_id
            LEFT JOIN seat_claims c ON c.seat_id = s.id AND c.show_id = ?
            WHERE sec.venue_id = ?
            ORDER BY sec.display_order, s.row_label, s.seat_number
            """,
            (show_id, show["venue_id"]),
        ).fetchall()

    sections: list[dict] = []
    index: dict[int, dict] = {}

    for row in rows:
        section = index.get(row["section_id"])
        if section is None:
            section = {
                "section_id": row["section_id"],
                "name": row["section_name"],
                "price_minor": prices.get(row["section_id"], 0),
                "rows": [],
                "available": 0,
            }
            index[row["section_id"]] = section
            sections.append(section)

        status = _status_of(row["claim_state"], row["expires_at"], at)
        if status == "available":
            section["available"] += 1

        seat = {
            "seat_id": row["seat_id"],
            "row_label": row["row_label"],
            "seat_number": row["seat_number"],
            "status": status,
            # "Mine" is what lets the browser render your own held seats in a
            # different colour instead of showing them as taken, which is
            # otherwise a genuinely confusing moment during checkout.
            "mine": bool(
                viewer_id
                and row["claim_user_id"] == viewer_id
                and status in ("held", "booked")
            ),
        }

        # Group into display rows as we go; rows arrive in order from the query.
        if not section["rows"] or section["rows"][-1]["row_label"] != row["row_label"]:
            section["rows"].append({"row_label": row["row_label"], "seats": []})
        section["rows"][-1]["seats"].append(seat)

    total_available = sum(section["available"] for section in sections)

    return {
        "show": {
            "id": show["id"],
            "title": show["title"],
            "kind": show["kind"],
            "description": show["description"],
            "starts_at": show["starts_at"],
            "venue_name": show["venue_name"],
            "city": show["city"],
            "organiser_id": show["organiser_id"],
        },
        "sections": sections,
        "sold_out": total_available == 0,
        "hold_ttl_seconds": config.HOLD_TTL_SECONDS,
        "server_time": at,
    }


# ---------------------------------------------------------------------------
# Holding seats
# ---------------------------------------------------------------------------

def _purge_expired_holds(connection: sqlite3.Connection, show_id: int, at: int) -> list[int]:
    """
    Delete expired HOLDS for one show inside the caller's transaction.

    Deliberately leaves expired OFFERS in place. An offer is a seat promised to
    the front of the waitlist; if a passer-by could take it the moment the offer
    lapsed, the queue would be meaningless. Expired offers are cleared only by
    the sweeper, which hands the seat to the next person in line rather than
    back to the open market. Trade-off: if the sweeper is stopped, offered seats
    stay locked until it runs again. Holds have no such dependency.
    """
    rows = connection.execute(
        """
        SELECT seat_id FROM seat_claims
        WHERE show_id = ? AND state = 'held' AND expires_at <= ?
        """,
        (show_id, at),
    ).fetchall()

    if rows:
        connection.execute(
            """
            DELETE FROM seat_claims
            WHERE show_id = ? AND state = 'held' AND expires_at <= ?
            """,
            (show_id, at),
        )
    return [row["seat_id"] for row in rows]


def claim_seats(show_id: int, user_id: int, seat_ids: Iterable[int]) -> dict:
    """
    Place a time-limited hold on one or more seats.

    The concurrency-critical path. Two customers pressing "hold" on seat 42 at
    the same instant both reach this function; exactly one leaves with a hold.

    How, precisely:

      1. BEGIN IMMEDIATE takes SQLite's single write lock, so the two calls are
         serialised rather than interleaved. The second one waits.
      2. Expired holds are cleared inside that same transaction, so a stale row
         cannot make a genuinely free seat look taken.
      3. The INSERT hits UNIQUE (show_id, seat_id). The second caller's insert
         raises IntegrityError and the whole transaction rolls back - it gets a
         409 and an unchanged database, not a partial hold.

    There is no "check whether the seat is free, then take it" step anywhere in
    that sequence, which is the point. A check-then-act has a window between the
    two halves; this has none, because the write is the check.

    All-or-nothing by design: asking for three seats and getting two is worse
    than being told to choose again, because a party of three cannot use them.
    """
    seat_ids = list(dict.fromkeys(seat_ids))  # de-dupe, keep the order chosen

    if not seat_ids:
        raise ValueError("Choose at least one seat.")
    if len(seat_ids) > MAX_SEATS_PER_BOOKING:
        raise ValueError(
            "You can hold up to {} seats at a time.".format(MAX_SEATS_PER_BOOKING)
        )

    at = now()
    expires_at = at + config.HOLD_TTL_SECONDS
    hold_group = secrets.token_urlsafe(12)

    with database.write_transaction() as connection:
        show = connection.execute(
            "SELECT venue_id, starts_at FROM shows WHERE id = ?", (show_id,)
        ).fetchone()
        if not show:
            raise ValueError("That show does not exist.")
        if show["starts_at"] <= at:
            raise ValueError("This show has already started.")

        released = _purge_expired_holds(connection, show_id, at)

        # Every requested seat must belong to this show's venue. Skipping this
        # would let a crafted request hold seat ids from a different building,
        # which then price at zero because no show_prices row matches.
        found = connection.execute(
            """
            SELECT s.id FROM seats s
            JOIN sections sec ON sec.id = s.section_id
            WHERE sec.venue_id = ? AND s.id IN ({})
            """.format(database.placeholders(len(seat_ids))),
            (show["venue_id"], *seat_ids),
        ).fetchall()
        if len(found) != len(seat_ids):
            raise ValueError("Those seats are not part of this venue.")

        try:
            connection.executemany(
                """
                INSERT INTO seat_claims
                    (show_id, seat_id, user_id, state, expires_at, hold_group, created_at)
                VALUES (?, ?, ?, 'held', ?, ?, ?)
                """,
                [
                    (show_id, seat_id, user_id, expires_at, hold_group, at)
                    for seat_id in seat_ids
                ],
            )
        except sqlite3.IntegrityError:
            # The UNIQUE index fired. Work out which seats are the problem so
            # the customer gets "C4 and C5 just went" rather than a bare error.
            # The condition mirrors _status_of exactly - booked, offered, or a
            # live hold - so the seats named here are the same ones the map
            # showed as unavailable.
            taken = [
                row["seat_id"]
                for row in connection.execute(
                    """
                    SELECT seat_id FROM seat_claims
                    WHERE show_id = ? AND seat_id IN ({})
                      AND (state IN ('booked', 'offered') OR expires_at > ?)
                    """.format(database.placeholders(len(seat_ids))),
                    (show_id, *seat_ids, at),
                )
            ]
            raise SeatUnavailable(taken or seat_ids)

    # Broadcast AFTER the transaction commits. Announcing from inside would tell
    # browsers about a state that a later rollback erases.
    updates = [{"seat_id": seat_id, "status": "available"} for seat_id in released]
    updates += [{"seat_id": seat_id, "status": "held"} for seat_id in seat_ids]
    broker.publish(show_id, updates)

    return {
        "hold_group": hold_group,
        "show_id": show_id,
        "seat_ids": seat_ids,
        "expires_at": expires_at,
        "seconds_remaining": config.HOLD_TTL_SECONDS,
    }


def release_hold(hold_group: str, user_id: int) -> int:
    """
    Give up a hold early - the customer pressed "cancel" or left checkout.

    Scoped to the calling user so that knowing a hold_group is not enough to
    release somebody else's seats. Only 'held' rows are touched; a booked seat
    is released through the cancellation flow, which has to pay out the waitlist.
    """
    with database.write_transaction() as connection:
        rows = connection.execute(
            """
            SELECT show_id, seat_id FROM seat_claims
            WHERE hold_group = ? AND user_id = ? AND state = 'held'
            """,
            (hold_group, user_id),
        ).fetchall()
        if not rows:
            return 0

        connection.execute(
            "DELETE FROM seat_claims WHERE hold_group = ? AND user_id = ? AND state = 'held'",
            (hold_group, user_id),
        )

    show_id = rows[0]["show_id"]
    broker.publish(
        show_id, [{"seat_id": row["seat_id"], "status": "available"} for row in rows]
    )
    return len(rows)


def hold_details(hold_group: str, user_id: int) -> Optional[dict]:
    """
    Load a live hold with its seats and prices, for the checkout screen.

    Returns None if the hold expired, which is what turns an abandoned checkout
    into a clean "your seats were released" message instead of a crash.
    """
    at = now()
    with database.read_connection() as connection:
        rows = connection.execute(
            """
            SELECT c.show_id, c.seat_id, c.expires_at,
                   s.row_label, s.seat_number,
                   sec.id AS section_id, sec.name AS section_name,
                   p.price_minor
            FROM seat_claims c
            JOIN seats s      ON s.id = c.seat_id
            JOIN sections sec ON sec.id = s.section_id
            LEFT JOIN show_prices p
                   ON p.show_id = c.show_id AND p.section_id = sec.id
            WHERE c.hold_group = ? AND c.user_id = ? AND c.state = 'held'
              AND c.expires_at > ?
            ORDER BY sec.display_order, s.row_label, s.seat_number
            """,
            (hold_group, user_id, at),
        ).fetchall()

        if not rows:
            return None

        show = connection.execute(
            """
            SELECT sh.id, sh.title, sh.starts_at, v.name AS venue_name, v.city
            FROM shows sh JOIN venues v ON v.id = sh.venue_id
            WHERE sh.id = ?
            """,
            (rows[0]["show_id"],),
        ).fetchone()

    seats = [
        {
            "seat_id": row["seat_id"],
            "label": "{}{}".format(row["row_label"], row["seat_number"]),
            "section_name": row["section_name"],
            "price_minor": row["price_minor"] or 0,
        }
        for row in rows
    ]

    return {
        "hold_group": hold_group,
        "show": dict(show),
        "seats": seats,
        "total_minor": sum(seat["price_minor"] for seat in seats),
        "expires_at": rows[0]["expires_at"],
        "seconds_remaining": max(0, rows[0]["expires_at"] - at),
    }


# ---------------------------------------------------------------------------
# Expiry sweep
# ---------------------------------------------------------------------------

def sweep_expired_holds() -> list[tuple[int, int]]:
    """
    Delete every expired hold across all shows and return (show_id, seat_id)
    for each, so the caller can tell browsers the seats are free again.

    This is a notification and tidiness job, not a correctness job. If it never
    ran, every read would still treat these seats as available - it would just
    take a page refresh for anyone to notice. Expired offers are handled
    separately in waitlist.py, because those seats owe a debt to the queue.
    """
    at = now()
    with database.write_transaction() as connection:
        rows = connection.execute(
            "SELECT show_id, seat_id FROM seat_claims WHERE state = 'held' AND expires_at <= ?",
            (at,),
        ).fetchall()
        if not rows:
            return []
        connection.execute(
            "DELETE FROM seat_claims WHERE state = 'held' AND expires_at <= ?", (at,)
        )

    freed = [(row["show_id"], row["seat_id"]) for row in rows]

    # Group by show so each watching browser gets one message, not one per seat.
    by_show: dict[int, list[dict]] = {}
    for show_id, seat_id in freed:
        by_show.setdefault(show_id, []).append(
            {"seat_id": seat_id, "status": "available"}
        )
    for show_id, updates in by_show.items():
        broker.publish(show_id, updates)

    return freed
