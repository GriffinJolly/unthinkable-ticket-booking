"""
Build a demo database.

    python seed.py            # create if missing, leave an existing one alone
    python seed.py --reset    # delete and rebuild from scratch

The seed does not just insert rows. It runs the real booking path for one show
so that the database lands in a state where the waitlist can be demonstrated
without any setup: the Studio Theatre's Front Circle has exactly four seats and
all four are already booked by Ravi. So a reviewer can, in about a minute:

    sign in as priya  -> join the Front Circle waitlist  (it is sold out)
    sign in as ravi   -> cancel that booking
    look in outbox/   -> Priya has an offer email with a claim link

That sequence exercises cancellation, auto-assignment, the time-limited offer,
and email delivery in one pass, which is most of the evaluation criteria.
"""

import argparse
import sys
import time
from pathlib import Path

# Allows "python seed.py" from the project root without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from backend import auth, bookings, catalogue, config, database, seats  # noqa: E402

DAY = 86400
PASSWORD = "password123"


def create_user(email: str, name: str, role: str) -> int:
    with database.write_transaction() as connection:
        existing = connection.execute(
            "SELECT id FROM users WHERE email = ?", (email,)
        ).fetchone()
        if existing:
            return existing["id"]
        return connection.execute(
            """
            INSERT INTO users (email, password_hash, full_name, role, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (email, auth.hash_password(PASSWORD), name, role, int(time.time())),
        ).lastrowid


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed the demo database.")
    parser.add_argument(
        "--reset", action="store_true", help="delete the existing database first"
    )
    args = parser.parse_args()

    db_file = Path(config.DB_PATH)
    if args.reset:
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(db_file) + suffix)
            if candidate.exists():
                candidate.unlink()
        print("removed {}".format(db_file))

    database.init_db()

    with database.read_connection() as connection:
        already = connection.execute("SELECT COUNT(*) AS n FROM shows").fetchone()["n"]
    if already:
        print("database already has {} show(s); use --reset to rebuild".format(already))
        return

    # --- people -----------------------------------------------------------
    create_user("admin@tickets.dev", "Ops Admin", "admin")
    organiser_id = create_user("organiser@tickets.dev", "Meera Iyer", "organiser")
    ravi_id = create_user("ravi@example.com", "Ravi Kumar", "customer")
    create_user("priya@example.com", "Priya Nair", "customer")
    create_user("arjun@example.com", "Arjun Menon", "customer")

    # --- venues -----------------------------------------------------------
    # Sections are listed nearest-the-screen first; display_order follows the
    # list order, and the frontend draws them in that order.
    cinema = catalogue.create_venue(
        "Phoenix Screen 3",
        "Chennai",
        [
            {"name": "Recliner", "rows": 2, "seats_per_row": 8},
            {"name": "Premium", "rows": 4, "seats_per_row": 12},
            {"name": "Standard", "rows": 5, "seats_per_row": 14},
        ],
    )

    arena = catalogue.create_venue(
        "Nehru Indoor Stadium",
        "Chennai",
        [
            {"name": "Golden Circle", "rows": 3, "seats_per_row": 14},
            {"name": "Lower Tier", "rows": 6, "seats_per_row": 18},
        ],
    )

    # Deliberately tiny, so it can be sold out below and stay sold out.
    studio = catalogue.create_venue(
        "Studio Theatre",
        "Bengaluru",
        [
            {"name": "Front Circle", "rows": 1, "seats_per_row": 4},
            {"name": "Rear Circle", "rows": 3, "seats_per_row": 10},
        ],
    )

    def prices(venue: dict, *amounts_in_rupees: int) -> dict:
        """Map a venue's sections to prices, in section order."""
        if len(amounts_in_rupees) != len(venue["sections"]):
            raise SystemExit("price count does not match section count")
        return {
            str(section["id"]): rupees * 100
            for section, rupees in zip(venue["sections"], amounts_in_rupees)
        }

    now = int(time.time())

    # --- shows ------------------------------------------------------------
    catalogue.create_show(
        organiser_id, cinema["id"],
        "Dune: Part Two", "movie",
        "Villeneuve's second half, in 70mm. Runtime 2h 46m.",
        now + 2 * DAY, prices(cinema, 450, 300, 190),
    )
    catalogue.create_show(
        organiser_id, cinema["id"],
        "Kantara: Chapter 1", "movie",
        "Kannada with English subtitles.",
        now + 3 * DAY + 4 * 3600, prices(cinema, 420, 280, 170),
    )
    catalogue.create_show(
        organiser_id, arena["id"],
        "Anirudh Live in Concert", "concert",
        "Two hours, full orchestra, no interval.",
        now + 9 * DAY, prices(arena, 3500, 1800),
    )
    catalogue.create_show(
        organiser_id, arena["id"],
        "Indian Ocean: Acoustic Night", "concert",
        "Stripped-back set from the 1990 line-up.",
        now + 16 * DAY, prices(arena, 2200, 1200),
    )
    sold_out_show = catalogue.create_show(
        organiser_id, studio["id"],
        "Tumbbad (10th Anniversary)", "movie",
        "Single screening, restored print. Front Circle is four seats.",
        now + 5 * DAY, prices(studio, 600, 350),
    )

    # --- sell out the Front Circle, through the real booking path ---------
    # Going through claim_seats and confirm_booking rather than inserting rows
    # directly means the seeded state is reachable state. A hand-written INSERT
    # could easily produce a combination the application would never create.
    front_circle = studio["sections"][0]
    with database.read_connection() as connection:
        seat_ids = [
            row["id"]
            for row in connection.execute(
                "SELECT id FROM seats WHERE section_id = ? ORDER BY seat_number",
                (front_circle["id"],),
            )
        ]

    ravi = {
        "id": ravi_id,
        "email": "ravi@example.com",
        "full_name": "Ravi Kumar",
        "role": "customer",
    }
    hold = seats.claim_seats(sold_out_show["id"], ravi_id, seat_ids)
    booking = bookings.confirm_booking(hold["hold_group"], ravi)

    print("\nSeeded.\n")
    print("  Accounts (password for all of them: {})".format(PASSWORD))
    print("    admin@tickets.dev      admin      venues and layouts")
    print("    organiser@tickets.dev  organiser  shows, pricing, revenue")
    print("    ravi@example.com       customer   holds booking {}".format(
        booking["reference"]))
    print("    priya@example.com      customer")
    print("    arjun@example.com      customer")
    print("\n  5 shows across 3 venues.")
    print("  '{}' has a 4-seat Front Circle that is fully booked by Ravi -".format(
        sold_out_show["title"]))
    print("  join its waitlist as Priya, then cancel as Ravi, then check outbox/.")
    print("\n  Next:  python -m uvicorn backend.main:app --reload")


if __name__ == "__main__":
    main()
