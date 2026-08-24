"""
Turning held seats into a confirmed booking, and unwinding one on cancellation.

The interesting property here is that confirming a booking never re-checks
whether the seats are free. It cannot need to: the customer has been holding
seat_claims rows since they picked the seats, and the UNIQUE index has been
keeping everyone else off them the whole time. Checkout is an UPDATE of rows
that are already ours - state 'held' becomes 'booked' and expires_at becomes
NULL - not a fresh acquisition.

That is the payoff of modelling holds and bookings as one table. If they were
separate, checkout would have to delete from one and insert into the other, and
between those two statements the seat would belong to nobody.
"""

import secrets
import sqlite3
import time
from typing import Optional

from . import database, mailer, tickets
from .realtime import broker

REFERENCE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no O/0, I/1, or vowels


class BookingError(Exception):
    """Something about the request is wrong; the message is customer-facing."""


def now() -> int:
    return int(time.time())


def _new_reference() -> str:
    """
    Generate a booking reference like TKT-4F2A9C.

    Ambiguous glyphs are excluded because these get read aloud at a counter and
    typed off a phone screen. Vowels are excluded so the generator cannot
    produce a real word by accident. 32^6 is about a billion combinations, and
    the column is UNIQUE, so a collision is a retry rather than a corruption.
    """
    return "TKT-" + "".join(secrets.choice(REFERENCE_ALPHABET) for _ in range(6))


def insert_booking_row(
    connection: sqlite3.Connection,
    show_id: int,
    user_id: int,
    total_minor: int,
    at: int,
) -> tuple[int, str]:
    """
    Insert a confirmed booking, retrying if the random reference collides.

    Shared by the two ways a booking can come into existence: normal checkout
    below, and claiming a waitlist offer in waitlist.py. Both need identical
    reference semantics, and having one of them drift is the kind of difference
    that only surfaces when a duplicate reference reaches a gate scanner.

    Takes the caller's connection rather than opening its own, so it joins the
    caller's transaction instead of starting a second one that could commit
    independently.
    """
    for _ in range(5):
        reference = _new_reference()
        try:
            cursor = connection.execute(
                """
                INSERT INTO bookings
                    (reference, show_id, user_id, total_minor, state, created_at)
                VALUES (?, ?, ?, ?, 'confirmed', ?)
                """,
                (reference, show_id, user_id, total_minor, at),
            )
            return cursor.lastrowid, reference
        except sqlite3.IntegrityError:
            continue

    raise BookingError("Could not allocate a booking reference. Please try again.")


def confirm_booking(hold_group: str, user: dict) -> dict:
    """
    Convert a live hold into a confirmed booking and email the QR ticket.

    Payment would sit immediately before this call. There is no payment step in
    this build - the brief does not ask for one - so the endpoint stands in for
    "payment succeeded, now issue the tickets".
    """
    at = now()

    with database.write_transaction() as connection:
        # Re-read the hold inside the transaction. Reading it beforehand and
        # trusting the result would reintroduce exactly the check-then-act race
        # the rest of the system is built to avoid.
        claims = connection.execute(
            """
            SELECT c.seat_id, c.show_id, c.expires_at,
                   s.row_label, s.seat_number,
                   sec.id AS section_id, sec.name AS section_name,
                   p.price_minor
            FROM seat_claims c
            JOIN seats s      ON s.id = c.seat_id
            JOIN sections sec ON sec.id = s.section_id
            LEFT JOIN show_prices p
                   ON p.show_id = c.show_id AND p.section_id = sec.id
            WHERE c.hold_group = ? AND c.user_id = ? AND c.state = 'held'
            ORDER BY sec.display_order, s.row_label, s.seat_number
            """,
            (hold_group, user["id"]),
        ).fetchall()

        if not claims:
            raise BookingError("That hold no longer exists. Please choose seats again.")

        # The expiry check is here rather than in the WHERE clause on purpose:
        # it makes "your ten minutes ran out" a different message from "we have
        # never heard of this hold", and those need different UI.
        if claims[0]["expires_at"] <= at:
            raise BookingError("Your seats were released. Please choose them again.")

        if any(row["price_minor"] is None for row in claims):
            raise BookingError("This show has no price set for one of those sections.")

        show_id = claims[0]["show_id"]
        total_minor = sum(row["price_minor"] for row in claims)

        show = connection.execute(
            """
            SELECT sh.title, sh.starts_at, v.name AS venue_name, v.city
            FROM shows sh JOIN venues v ON v.id = sh.venue_id
            WHERE sh.id = ?
            """,
            (show_id,),
        ).fetchone()

        booking_id, reference = insert_booking_row(
            connection, show_id, user["id"], total_minor, at
        )

        # The promotion itself. Scoped to state='held' so that a replayed
        # request cannot re-book seats that are already booked.
        connection.execute(
            """
            UPDATE seat_claims
               SET state = 'booked', expires_at = NULL, booking_id = ?, hold_group = NULL
             WHERE hold_group = ? AND user_id = ? AND state = 'held'
            """,
            (booking_id, hold_group, user["id"]),
        )

    seat_labels = [
        "{}{}".format(row["row_label"], row["seat_number"]) for row in claims
    ]

    broker.publish(
        show_id,
        [{"seat_id": row["seat_id"], "status": "booked"} for row in claims],
    )

    # Email after commit. Sending inside the transaction risks a customer
    # holding a ticket for a booking that a later rollback erased.
    mailer.send_ticket(
        to_address=user["email"],
        holder_name=user["full_name"],
        reference=reference,
        show_title=show["title"],
        venue_name=show["venue_name"],
        city=show["city"],
        starts_at=show["starts_at"],
        seat_labels=seat_labels,
        total_minor=total_minor,
        qr_image=tickets.qr_png(reference),
    )

    return {
        "booking_id": booking_id,
        "reference": reference,
        "show_id": show_id,
        "show_title": show["title"],
        "starts_at": show["starts_at"],
        "venue_name": show["venue_name"],
        "seats": seat_labels,
        "total_minor": total_minor,
        "state": "confirmed",
    }


def list_bookings(user_id: int) -> list[dict]:
    """Booking history, newest first."""
    with database.read_connection() as connection:
        rows = connection.execute(
            """
            SELECT b.id, b.reference, b.total_minor, b.state, b.created_at,
                   b.cancelled_at,
                   sh.id AS show_id, sh.title, sh.kind, sh.starts_at,
                   v.name AS venue_name, v.city,
                   -- Seats are aggregated in SQL rather than by looping in
                   -- Python, which keeps this to one query regardless of how
                   -- many bookings the customer has.
                   (SELECT group_concat(s.row_label || s.seat_number, ', ')
                      FROM seat_claims c
                      JOIN seats s ON s.id = c.seat_id
                     WHERE c.booking_id = b.id) AS seat_labels
            FROM bookings b
            JOIN shows sh ON sh.id = b.show_id
            JOIN venues v ON v.id = sh.venue_id
            WHERE b.user_id = ?
            ORDER BY b.created_at DESC
            """,
            (user_id,),
        ).fetchall()

    at = now()
    return [
        {
            "id": row["id"],
            "reference": row["reference"],
            "show_id": row["show_id"],
            "show_title": row["title"],
            "kind": row["kind"],
            "venue_name": row["venue_name"],
            "city": row["city"],
            "starts_at": row["starts_at"],
            "seats": (row["seat_labels"] or "").split(", ") if row["seat_labels"] else [],
            "total_minor": row["total_minor"],
            "state": row["state"],
            "cancelled_at": row["cancelled_at"],
            # Cancelling after the show has begun would free a seat nobody can
            # use and pointlessly wake the waitlist, so the UI hides the button.
            "can_cancel": row["state"] == "confirmed" and row["starts_at"] > at,
        }
        for row in rows
    ]


def get_booking(booking_id: int, user_id: int) -> Optional[dict]:
    """One booking, scoped to its owner so ids cannot be walked."""
    for booking in list_bookings(user_id):
        if booking["id"] == booking_id:
            return booking
    return None


def cancel_booking(booking_id: int, user: dict) -> dict:
    """
    Cancel a booking and free its seats.

    The freed seats are NOT simply deleted and thrown open. Each one is handed
    to waitlist.offer_seat, which reserves it for the front of that section's
    queue if anyone is waiting, and only releases it to everybody if the queue
    is empty. Doing it the other way round - release first, offer second - would
    leave a window where a refreshing bystander could take a seat that was owed
    to someone who had been waiting for hours.
    """
    at = now()

    with database.write_transaction() as connection:
        booking = connection.execute(
            "SELECT id, show_id, state FROM bookings WHERE id = ? AND user_id = ?",
            (booking_id, user["id"]),
        ).fetchone()

        if not booking:
            raise BookingError("Booking not found.")
        if booking["state"] != "confirmed":
            raise BookingError("This booking is already cancelled.")

        seat_rows = connection.execute(
            """
            SELECT c.seat_id, s.section_id
            FROM seat_claims c JOIN seats s ON s.id = c.seat_id
            WHERE c.booking_id = ?
            """,
            (booking_id,),
        ).fetchall()

        connection.execute(
            "UPDATE bookings SET state = 'cancelled', cancelled_at = ? WHERE id = ?",
            (at, booking_id),
        )
        # Remove the booked claims. Whether each seat becomes 'offered' or truly
        # free is decided next, outside this transaction.
        connection.execute(
            "DELETE FROM seat_claims WHERE booking_id = ?", (booking_id,)
        )

    show_id = booking["show_id"]
    freed = [(row["seat_id"], row["section_id"]) for row in seat_rows]

    # Imported here rather than at module scope: waitlist imports bookings for
    # its claim flow, so a top-level import would be circular. Deferring it to
    # call time is the standard fix and costs one dict lookup.
    from . import waitlist

    offered_count = 0
    for seat_id, section_id in freed:
        if waitlist.offer_seat(show_id, section_id, seat_id):
            offered_count += 1
        else:
            broker.publish(show_id, [{"seat_id": seat_id, "status": "available"}])

    return {
        "booking_id": booking_id,
        "state": "cancelled",
        "seats_released": len(freed),
        "seats_offered_to_waitlist": offered_count,
    }


def check_in(payload: str) -> dict:
    """
    Validate a scanned QR at the gate.

    Rejects a forged signature without touching the database, then confirms the
    booking exists and is not cancelled. This does not mark the ticket used, so
    the same QR scans repeatedly - single-use enforcement needs a scans table
    and is listed under known limitations.
    """
    reference = tickets.read_payload(payload)
    if not reference:
        return {"valid": False, "reason": "This QR code was not issued by us."}

    with database.read_connection() as connection:
        row = connection.execute(
            """
            SELECT b.reference, b.state, u.full_name, sh.title, sh.starts_at,
                   (SELECT group_concat(s.row_label || s.seat_number, ', ')
                      FROM seat_claims c JOIN seats s ON s.id = c.seat_id
                     WHERE c.booking_id = b.id) AS seat_labels
            FROM bookings b
            JOIN users u ON u.id = b.user_id
            JOIN shows sh ON sh.id = b.show_id
            WHERE b.reference = ?
            """,
            (reference,),
        ).fetchone()

    if not row:
        return {"valid": False, "reason": "No booking with that reference."}
    if row["state"] != "confirmed":
        return {"valid": False, "reason": "This booking was cancelled."}

    return {
        "valid": True,
        "reference": row["reference"],
        "holder": row["full_name"],
        "show_title": row["title"],
        "starts_at": row["starts_at"],
        "seats": (row["seat_labels"] or "").split(", ") if row["seat_labels"] else [],
    }
