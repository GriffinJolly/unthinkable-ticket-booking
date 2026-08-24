"""
Waitlist: joining a queue for a sold-out section, and the time-limited offer
flow that fires when a cancellation frees a seat.

The lifecycle of one freed seat:

    booking cancelled
      -> offer_seat(): find the longest-waiting person in that section
         - nobody waiting  -> seat becomes available to everyone, done
         - somebody waiting -> write a seat_claims row in state 'offered' with
           an expiry, mark their waitlist entry 'offered', email a tokenised
           claim link
      -> they open the link within OFFER_TTL_SECONDS
         - claim_offer(): 'offered' becomes 'booked', ticket emailed
         - no response  -> expire_stale_offers() marks it expired and calls
           offer_seat() again for the same seat, so it walks down the queue
           until somebody takes it or the queue is exhausted

The key invariant: while an offer is outstanding, the seat is held by a real
seat_claims row. The offer is never a promise the system might not be able to
keep, and the same UNIQUE index that protects normal holds protects this one -
a walk-up customer physically cannot insert a claim for an offered seat.
"""

import logging
import secrets
import sqlite3
import time
from typing import Optional

from . import bookings, config, database, mailer, tickets
from .realtime import broker

log = logging.getLogger(__name__)


class WaitlistError(Exception):
    """Customer-facing waitlist problem."""


def now() -> int:
    return int(time.time())


# ---------------------------------------------------------------------------
# Joining and leaving
# ---------------------------------------------------------------------------

def join(show_id: int, section_id: int, user_id: int) -> dict:
    """
    Join the queue for a section.

    Only allowed when the section has no available seats. Letting people queue
    for a section that is still selling would produce a queue that never moves,
    and a customer who waits for an email while the seat they wanted sits on
    screen in front of them.
    """
    at = now()

    with database.write_transaction() as connection:
        section = connection.execute(
            """
            SELECT sec.id, sec.name, sec.venue_id
            FROM sections sec JOIN shows sh ON sh.venue_id = sec.venue_id
            WHERE sec.id = ? AND sh.id = ?
            """,
            (section_id, show_id),
        ).fetchone()
        if not section:
            raise WaitlistError("That seating section is not part of this show.")

        # Count seats in this section that nobody currently holds, has booked, or
        # has been offered. Mirrors the availability rule in seats._status_of:
        # only an expired *hold* counts as free. An expired offer does not - it
        # is about to be handed to the next person in this very queue, and
        # treating it as available here would reject the join with "there are
        # still seats" while the seat map correctly shows none.
        available = connection.execute(
            """
            SELECT COUNT(*) AS n
            FROM seats s
            LEFT JOIN seat_claims c ON c.seat_id = s.id AND c.show_id = ?
            WHERE s.section_id = ?
              AND (c.id IS NULL
                   OR (c.state = 'held' AND c.expires_at <= ?))
            """,
            (show_id, section_id, at),
        ).fetchone()["n"]

        if available > 0:
            raise WaitlistError(
                "{} still has seats available - you can book directly.".format(
                    section["name"]
                )
            )

        existing = connection.execute(
            """
            SELECT id, state FROM waitlist_entries
            WHERE show_id = ? AND section_id = ? AND user_id = ?
            """,
            (show_id, section_id, user_id),
        ).fetchone()

        if existing:
            if existing["state"] in ("waiting", "offered"):
                raise WaitlistError("You are already on this waitlist.")
            # Previously left, expired, or converted. Rejoining moves them to
            # the back of the queue, which is the fair reading: someone who let
            # an offer lapse should not keep their old place ahead of people who
            # have been waiting since.
            connection.execute(
                "UPDATE waitlist_entries SET state = 'waiting', created_at = ? WHERE id = ?",
                (at, existing["id"]),
            )
            entry_id = existing["id"]
        else:
            cursor = connection.execute(
                """
                INSERT INTO waitlist_entries
                    (show_id, section_id, user_id, state, created_at)
                VALUES (?, ?, ?, 'waiting', ?)
                """,
                (show_id, section_id, user_id, at),
            )
            entry_id = cursor.lastrowid

        position = connection.execute(
            """
            SELECT COUNT(*) AS n FROM waitlist_entries
            WHERE show_id = ? AND section_id = ? AND state = 'waiting'
              AND (created_at < ? OR (created_at = ? AND id <= ?))
            """,
            (show_id, section_id, at, at, entry_id),
        ).fetchone()["n"]

    return {
        "entry_id": entry_id,
        "section_name": section["name"],
        "position": position,
        "state": "waiting",
    }


def leave(entry_id: int, user_id: int) -> None:
    """Step out of a queue. Kept as a state change so history stays readable."""
    with database.write_transaction() as connection:
        row = connection.execute(
            "SELECT state FROM waitlist_entries WHERE id = ? AND user_id = ?",
            (entry_id, user_id),
        ).fetchone()
        if not row:
            raise WaitlistError("Waitlist entry not found.")
        if row["state"] == "offered":
            raise WaitlistError(
                "You have a seat offer open. Claim it or let it expire."
            )
        connection.execute(
            "UPDATE waitlist_entries SET state = 'left' WHERE id = ?", (entry_id,)
        )


def my_entries(user_id: int) -> list[dict]:
    """A customer's queues, with live position and any open offer."""
    at = now()
    with database.read_connection() as connection:
        rows = connection.execute(
            """
            SELECT w.id, w.show_id, w.section_id, w.state, w.created_at,
                   sec.name AS section_name,
                   sh.title, sh.starts_at,
                   v.name AS venue_name,
                   o.token AS offer_token, o.expires_at AS offer_expires_at,
                   o.state AS offer_state
            FROM waitlist_entries w
            JOIN sections sec ON sec.id = w.section_id
            JOIN shows sh     ON sh.id = w.show_id
            JOIN venues v     ON v.id = sh.venue_id
            LEFT JOIN waitlist_offers o
                   ON o.entry_id = w.id AND o.state = 'pending' AND o.expires_at > ?
            WHERE w.user_id = ? AND w.state IN ('waiting', 'offered')
            ORDER BY w.created_at DESC
            """,
            (at, user_id),
        ).fetchall()

        result = []
        for row in rows:
            position = connection.execute(
                """
                SELECT COUNT(*) AS n FROM waitlist_entries
                WHERE show_id = ? AND section_id = ? AND state = 'waiting'
                  AND (created_at < ? OR (created_at = ? AND id <= ?))
                """,
                (row["show_id"], row["section_id"], row["created_at"],
                 row["created_at"], row["id"]),
            ).fetchone()["n"]

            result.append({
                "entry_id": row["id"],
                "show_id": row["show_id"],
                "show_title": row["title"],
                "venue_name": row["venue_name"],
                "starts_at": row["starts_at"],
                "section_name": row["section_name"],
                "state": row["state"],
                "position": position,
                "offer_token": row["offer_token"],
                "offer_expires_at": row["offer_expires_at"],
                "offer_seconds_remaining": (
                    max(0, row["offer_expires_at"] - at)
                    if row["offer_expires_at"] else None
                ),
            })

    return result


# ---------------------------------------------------------------------------
# Offering a freed seat
# ---------------------------------------------------------------------------

def offer_seat(show_id: int, section_id: int, seat_id: int) -> bool:
    """
    Offer one freed seat to the front of its section's queue.

    Returns True if an offer was created, False if nobody was waiting - in which
    case the caller releases the seat to everyone.

    Called by bookings.cancel_booking for each freed seat, and by
    expire_stale_offers when an offer lapses and the seat must move down the
    queue. Both paths are the same operation, so they share this function.
    """
    at = now()
    expires_at = at + config.OFFER_TTL_SECONDS
    token = secrets.token_urlsafe(24)

    with database.write_transaction() as connection:
        # Longest-waiting person first. created_at then id, so two entries in
        # the same second still have a deterministic order rather than depending
        # on whatever order the storage engine happens to return.
        entry = connection.execute(
            """
            SELECT w.id, w.user_id, u.email, u.full_name
            FROM waitlist_entries w JOIN users u ON u.id = w.user_id
            WHERE w.show_id = ? AND w.section_id = ? AND w.state = 'waiting'
            ORDER BY w.created_at ASC, w.id ASC
            LIMIT 1
            """,
            (show_id, section_id),
        ).fetchone()

        if not entry:
            return False

        # Reserve the seat before the email goes out. If this insert loses to a
        # concurrent claim the offer is abandoned rather than promising a seat
        # somebody else now owns.
        try:
            connection.execute(
                """
                INSERT INTO seat_claims
                    (show_id, seat_id, user_id, state, expires_at, created_at)
                VALUES (?, ?, ?, 'offered', ?, ?)
                """,
                (show_id, seat_id, entry["user_id"], expires_at, at),
            )
        except sqlite3.IntegrityError:
            log.warning(
                "seat %s on show %s was claimed before it could be offered",
                seat_id, show_id,
            )
            return False

        connection.execute(
            """
            INSERT INTO waitlist_offers
                (entry_id, show_id, seat_id, token, state, expires_at, created_at)
            VALUES (?, ?, ?, ?, 'pending', ?, ?)
            """,
            (entry["id"], show_id, seat_id, token, expires_at, at),
        )
        connection.execute(
            "UPDATE waitlist_entries SET state = 'offered' WHERE id = ?", (entry["id"],)
        )

        details = connection.execute(
            """
            SELECT sh.title, sh.starts_at, v.name AS venue_name,
                   s.row_label, s.seat_number,
                   sec.name AS section_name, p.price_minor
            FROM shows sh
            JOIN venues v     ON v.id = sh.venue_id
            JOIN seats s      ON s.id = ?
            JOIN sections sec ON sec.id = s.section_id
            LEFT JOIN show_prices p ON p.show_id = sh.id AND p.section_id = sec.id
            WHERE sh.id = ?
            """,
            (seat_id, show_id),
        ).fetchone()

    # The seat is reserved for one person, so to everyone else it reads exactly
    # like a held seat. No separate 'offered' status is exposed to the frontend.
    broker.publish(show_id, [{"seat_id": seat_id, "status": "held"}])

    mailer.send_waitlist_offer(
        to_address=entry["email"],
        holder_name=entry["full_name"],
        show_title=details["title"],
        venue_name=details["venue_name"],
        starts_at=details["starts_at"],
        seat_label="{}{}".format(details["row_label"], details["seat_number"]),
        section_name=details["section_name"],
        price_minor=details["price_minor"] or 0,
        claim_url="{}/claim.html?token={}".format(
            config.PUBLIC_BASE_URL.rstrip("/"), token
        ),
        expires_at=expires_at,
    )

    log.info("offered seat %s to %s until %s", seat_id, entry["email"], expires_at)
    return True


def offer_details(token: str) -> Optional[dict]:
    """
    Look up an offer for the claim page.

    Readable without authentication: the token is the credential, and it is 24
    random bytes. Requiring a login first would mean a customer who clicked
    through from email lands on a sign-in wall and burns offer time getting
    back. The claim itself still verifies the token belongs to the signed-in
    user - see claim_offer.
    """
    at = now()
    with database.read_connection() as connection:
        row = connection.execute(
            """
            SELECT o.id, o.token, o.state, o.expires_at, o.seat_id, o.show_id,
                   w.user_id, u.email,
                   sh.title, sh.starts_at,
                   v.name AS venue_name, v.city,
                   s.row_label, s.seat_number,
                   sec.name AS section_name, p.price_minor
            FROM waitlist_offers o
            JOIN waitlist_entries w ON w.id = o.entry_id
            JOIN users u      ON u.id = w.user_id
            JOIN shows sh     ON sh.id = o.show_id
            JOIN venues v     ON v.id = sh.venue_id
            JOIN seats s      ON s.id = o.seat_id
            JOIN sections sec ON sec.id = s.section_id
            LEFT JOIN show_prices p ON p.show_id = sh.id AND p.section_id = sec.id
            WHERE o.token = ?
            """,
            (token,),
        ).fetchone()

    if not row:
        return None

    live = row["state"] == "pending" and row["expires_at"] > at
    return {
        "token": row["token"],
        "state": "pending" if live else ("claimed" if row["state"] == "claimed" else "expired"),
        "show_id": row["show_id"],
        "show_title": row["title"],
        "starts_at": row["starts_at"],
        "venue_name": row["venue_name"],
        "city": row["city"],
        "seat_label": "{}{}".format(row["row_label"], row["seat_number"]),
        "section_name": row["section_name"],
        "price_minor": row["price_minor"] or 0,
        "expires_at": row["expires_at"],
        "seconds_remaining": max(0, row["expires_at"] - at),
        "offered_to": row["email"],
    }


def claim_offer(token: str, user: dict) -> dict:
    """
    Convert an offer into a confirmed booking.

    Same shape as normal checkout: the seat is already ours in state 'offered',
    so this is an UPDATE, not an acquisition. No availability check is needed or
    possible to get wrong.
    """
    at = now()

    with database.write_transaction() as connection:
        offer = connection.execute(
            """
            SELECT o.id, o.entry_id, o.show_id, o.seat_id, o.state, o.expires_at,
                   w.user_id, sec.id AS section_id, sec.name AS section_name,
                   s.row_label, s.seat_number, p.price_minor,
                   sh.title, sh.starts_at, v.name AS venue_name, v.city
            FROM waitlist_offers o
            JOIN waitlist_entries w ON w.id = o.entry_id
            JOIN seats s      ON s.id = o.seat_id
            JOIN sections sec ON sec.id = s.section_id
            JOIN shows sh     ON sh.id = o.show_id
            JOIN venues v     ON v.id = sh.venue_id
            LEFT JOIN show_prices p ON p.show_id = sh.id AND p.section_id = sec.id
            WHERE o.token = ?
            """,
            (token,),
        ).fetchone()

        if not offer:
            raise WaitlistError("That offer link is not valid.")
        # The token is unguessable, but a forwarded email would otherwise let
        # somebody else book a seat reserved for the original customer.
        if offer["user_id"] != user["id"]:
            raise WaitlistError("This offer was sent to a different account.")
        if offer["state"] == "claimed":
            raise WaitlistError("You have already claimed this seat.")
        if offer["state"] == "expired" or offer["expires_at"] <= at:
            raise WaitlistError(
                "This offer expired and the seat went to the next person in line."
            )

        price = offer["price_minor"] or 0
        booking_id, reference = bookings.insert_booking_row(
            connection, offer["show_id"], user["id"], price, at
        )

        # Scoped to state='offered' so a double submit cannot book twice.
        updated = connection.execute(
            """
            UPDATE seat_claims
               SET state = 'booked', expires_at = NULL, booking_id = ?
             WHERE show_id = ? AND seat_id = ? AND state = 'offered' AND user_id = ?
            """,
            (booking_id, offer["show_id"], offer["seat_id"], user["id"]),
        ).rowcount

        if updated != 1:
            # The reservation vanished under us - only possible if the sweeper
            # expired it in the same instant. Raising rolls back the booking row
            # too, so nothing partial survives.
            raise WaitlistError(
                "This offer just expired. The seat has gone to the next person."
            )

        connection.execute(
            "UPDATE waitlist_offers SET state = 'claimed' WHERE id = ?", (offer["id"],)
        )
        connection.execute(
            "UPDATE waitlist_entries SET state = 'converted' WHERE id = ?",
            (offer["entry_id"],),
        )

    seat_label = "{}{}".format(offer["row_label"], offer["seat_number"])
    broker.publish(offer["show_id"], [{"seat_id": offer["seat_id"], "status": "booked"}])

    mailer.send_ticket(
        to_address=user["email"],
        holder_name=user["full_name"],
        reference=reference,
        show_title=offer["title"],
        venue_name=offer["venue_name"],
        city=offer["city"],
        starts_at=offer["starts_at"],
        seat_labels=[seat_label],
        total_minor=offer["price_minor"] or 0,
        qr_image=tickets.qr_png(reference),
    )

    return {
        "booking_id": booking_id,
        "reference": reference,
        "show_title": offer["title"],
        "seats": [seat_label],
        "total_minor": offer["price_minor"] or 0,
        "state": "confirmed",
    }


# ---------------------------------------------------------------------------
# Offer expiry
# ---------------------------------------------------------------------------

def expire_stale_offers() -> int:
    """
    Retire offers whose time ran out and pass each seat to the next in line.

    Returns how many offers expired. Run by the sweeper.

    The re-offer happens outside the expiry transaction, in two steps: first
    mark everything expired and free the reservations, then offer each seat
    again. Doing the re-offer inside would mean nesting a write transaction in a
    write transaction, which SQLite does not support.

    Cascade depth is naturally bounded - each pass advances one seat by one
    queue position per sweep, so a seat with five people ahead of it takes five
    sweeps to find a taker. That is intentional: it keeps each tick short.
    """
    at = now()
    seats_to_reoffer: list[tuple[int, int, int]] = []

    with database.write_transaction() as connection:
        stale = connection.execute(
            """
            SELECT o.id, o.entry_id, o.show_id, o.seat_id, s.section_id
            FROM waitlist_offers o JOIN seats s ON s.id = o.seat_id
            WHERE o.state = 'pending' AND o.expires_at <= ?
            """,
            (at,),
        ).fetchall()

        if not stale:
            return 0

        for offer in stale:
            connection.execute(
                "UPDATE waitlist_offers SET state = 'expired' WHERE id = ?",
                (offer["id"],),
            )
            # The entry becomes 'expired', not 'waiting'. Someone who ignored an
            # offer does not silently keep their place at the front of the queue
            # and get offered the very next seat as well. They can rejoin, which
            # puts them at the back.
            connection.execute(
                "UPDATE waitlist_entries SET state = 'expired' WHERE id = ?",
                (offer["entry_id"],),
            )
            connection.execute(
                """
                DELETE FROM seat_claims
                WHERE show_id = ? AND seat_id = ? AND state = 'offered'
                """,
                (offer["show_id"], offer["seat_id"]),
            )
            seats_to_reoffer.append(
                (offer["show_id"], offer["section_id"], offer["seat_id"])
            )

    for show_id, section_id, seat_id in seats_to_reoffer:
        if not offer_seat(show_id, section_id, seat_id):
            # Queue exhausted - the seat goes back on general sale.
            broker.publish(show_id, [{"seat_id": seat_id, "status": "available"}])

    return len(seats_to_reoffer)
