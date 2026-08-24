"""
Shared setup for the tests.

The one thing worth understanding here: backend.config reads os.environ at
import time, so the environment has to be set BEFORE anything imports it. That
is why this module sets the variables at module scope, and why every test module
imports this one first. Doing it inside setUp() would be too late - config would
already hold the defaults, including a booking.db in the project root, and the
tests would quietly scribble on a real database.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

# Project root on the path, so `python -m unittest` works from anywhere.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TEMP_DIR = tempfile.mkdtemp(prefix="tickets-tests-")

os.environ["DB_PATH"] = str(Path(_TEMP_DIR) / "test.db")
os.environ["OUTBOX_DIR"] = str(Path(_TEMP_DIR) / "outbox")
os.environ["MAIL_MODE"] = "file"          # never touch a real SMTP server
os.environ["JWT_SECRET"] = "test-secret"
os.environ["HOLD_TTL_SECONDS"] = "600"
os.environ["OFFER_TTL_SECONDS"] = "300"

from backend import auth, catalogue, config, database, seats  # noqa: E402

TEMP_DIR = Path(_TEMP_DIR)
DAY = 86400


class AppTestCase(unittest.TestCase):
    """A fresh, empty database for every single test.

    Deleting the file rather than truncating tables means each test also gets
    fresh autoincrement ids, so an assertion can never accidentally pass because
    it matched a row left over from a previous test.
    """

    def setUp(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(config.DB_PATH + suffix)
            if candidate.exists():
                candidate.unlink()
        database.init_db()
        # Counter behind make_show, so calling it more than once in a single test
        # cannot collide on the organiser's (unique) email or the venue name.
        self._show_seq = 0

    # --- fixtures ---------------------------------------------------------

    def make_user(self, email: str, role: str = "customer") -> dict:
        """Create a user and return the dict shape the service layer expects."""
        import time

        with database.write_transaction() as connection:
            user_id = connection.execute(
                """
                INSERT INTO users (email, password_hash, full_name, role, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (email, auth.hash_password("password123"), email.split("@")[0],
                 role, int(time.time())),
            ).lastrowid

        return {
            "id": user_id,
            "email": email,
            "full_name": email.split("@")[0],
            "role": role,
        }

    def make_show(self, rows: int = 2, per_row: int = 3, price: int = 20000) -> dict:
        """
        A one-section venue with a show on it.

        Small on purpose: a 6-seat section can be sold out in one booking, which
        is what the waitlist tests need. Each call gets its own organiser and
        venue name, so a test can stand up two shows without an email collision.
        """
        import time

        self._show_seq += 1
        seq = self._show_seq
        organiser = self.make_user("organiser{}@test.dev".format(seq), "organiser")
        venue = catalogue.create_venue(
            "Test Venue {}".format(seq), "Chennai",
            [{"name": "Stalls", "rows": rows, "seats_per_row": per_row}],
        )
        show = catalogue.create_show(
            organiser["id"], venue["id"], "Test Show {}".format(seq), "movie", "",
            int(time.time()) + DAY,
            {str(venue["sections"][0]["id"]): price},
        )
        return {
            "organiser": organiser,
            "venue": venue,
            "section_id": venue["sections"][0]["id"],
            "show_id": show["id"],
            "price": price,
        }

    def seat_ids(self, section_id: int) -> list[int]:
        with database.read_connection() as connection:
            return [
                row["id"]
                for row in connection.execute(
                    "SELECT id FROM seats WHERE section_id = ? ORDER BY row_label, seat_number",
                    (section_id,),
                )
            ]

    def force_expiry(self, table: str, seconds_ago: int = 5) -> None:
        """
        Backdate expires_at so a TTL can be tested without sleeping.

        Manipulating the clock is the alternative and it is worse: it makes the
        test depend on a patched time source rather than on the same expires_at
        comparison the production code performs. Backdating the data exercises
        the real code path.
        """
        import time

        column = "expires_at"
        with database.write_transaction() as connection:
            connection.execute(
                "UPDATE {} SET {} = ? WHERE {} IS NOT NULL".format(table, column, column),
                (int(time.time()) - seconds_ago,),
            )

    def seat_status(self, show_id: int, seat_id: int) -> str:
        """The status one seat is showing on the map, as a customer would see it."""
        for section in seats.seat_map(show_id)["sections"]:
            for row in section["rows"]:
                for seat in row["seats"]:
                    if seat["seat_id"] == seat_id:
                        return seat["status"]
        raise AssertionError("seat {} is not on show {}".format(seat_id, show_id))

    def available_count(self, show_id: int) -> int:
        return sum(s["available"] for s in seats.seat_map(show_id)["sections"])

    # --- outbox -----------------------------------------------------------

    def outbox_files(self, pattern: str = "*.eml") -> list[Path]:
        outbox = Path(config.OUTBOX_DIR)
        return sorted(outbox.glob(pattern)) if outbox.exists() else []

    def clear_outbox(self) -> None:
        for path in self.outbox_files("*"):
            path.unlink()
