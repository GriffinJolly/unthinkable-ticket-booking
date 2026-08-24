"""
Seat holds: exclusivity, expiry, release, and validation.

One test in this file matters more than the rest.
test_ten_customers_racing_for_one_seat_produce_one_winner is the only place the
central claim of the whole design - that two people cannot hold the same seat -
is actually put under load rather than argued for in a comment. The others check
rules; that one checks the foundation.
"""

import threading

from .base import AppTestCase  # imported first: sets the test environment
from backend import catalogue, config, database, seats


class HoldingSeatsTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.show = self.make_show()               # 2 rows x 3 seats = 6 seats
        self.all_seats = self.seat_ids(self.show["section_id"])
        self.ravi = self.make_user("ravi@test.dev")
        self.priya = self.make_user("priya@test.dev")

    def test_a_free_seat_can_be_held(self):
        hold = seats.claim_seats(
            self.show["show_id"], self.ravi["id"], self.all_seats[:2]
        )

        self.assertEqual(2, len(hold["seat_ids"]))
        self.assertEqual(config.HOLD_TTL_SECONDS, hold["seconds_remaining"])
        self.assertEqual("held", self.seat_status(self.show["show_id"], self.all_seats[0]))
        self.assertEqual(4, self.available_count(self.show["show_id"]))

    def test_a_second_customer_cannot_hold_the_same_seat(self):
        seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[0]])

        with self.assertRaises(seats.SeatUnavailable) as caught:
            seats.claim_seats(self.show["show_id"], self.priya["id"], [self.all_seats[0]])

        # The exception names the offending seat, which is what lets the UI say
        # "A1 just went" rather than "something failed".
        self.assertEqual([self.all_seats[0]], caught.exception.seat_ids)

    def test_a_partly_taken_selection_is_refused_whole(self):
        """All-or-nothing. The seats that were free must still be free after."""
        seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[0]])

        with self.assertRaises(seats.SeatUnavailable):
            seats.claim_seats(
                self.show["show_id"], self.priya["id"], self.all_seats[0:3]
            )

        # Had the transaction applied partially, these two would read 'held' now.
        self.assertEqual("available", self.seat_status(self.show["show_id"], self.all_seats[1]))
        self.assertEqual("available", self.seat_status(self.show["show_id"], self.all_seats[2]))

    def test_the_same_customer_can_hold_a_different_seat(self):
        seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[0]])
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[1]])
        self.assertEqual([self.all_seats[1]], hold["seat_ids"])

    def test_your_own_held_seats_are_marked_mine(self):
        """The seat map has to tell 'taken by you' apart from 'taken by them'."""
        seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[0]])

        mine = self._seat_flag(self.show["show_id"], self.all_seats[0], self.ravi["id"])
        theirs = self._seat_flag(self.show["show_id"], self.all_seats[0], self.priya["id"])

        self.assertTrue(mine)
        self.assertFalse(theirs)

    def test_duplicate_seat_ids_in_one_request_are_collapsed(self):
        """
        Guards a real failure mode: [7, 7] reaching executemany would trip the
        UNIQUE index against itself and read as "someone took your seat".
        """
        hold = seats.claim_seats(
            self.show["show_id"], self.ravi["id"],
            [self.all_seats[0], self.all_seats[0]],
        )
        self.assertEqual([self.all_seats[0]], hold["seat_ids"])

    def test_an_unknown_show_has_no_seat_map(self):
        self.assertEqual({}, seats.seat_map(9999))

    # helper ---------------------------------------------------------------

    def _seat_flag(self, show_id: int, seat_id: int, viewer_id: int) -> bool:
        for section in seats.seat_map(show_id, viewer_id)["sections"]:
            for row in section["rows"]:
                for seat in row["seats"]:
                    if seat["seat_id"] == seat_id:
                        return seat["mine"]
        raise AssertionError("seat not found")


class ConcurrencyTests(AppTestCase):
    def test_ten_customers_racing_for_one_seat_produce_one_winner(self):
        show = self.make_show()
        seat_id = self.seat_ids(show["section_id"])[0]
        contenders = [self.make_user("racer{}@test.dev".format(n)) for n in range(10)]

        # The barrier is not decoration. Without it the first thread reliably
        # finishes before the last one is even scheduled, and this test would
        # pass just as happily against a codebase with no locking at all.
        gate = threading.Barrier(len(contenders))
        outcomes: list[str] = []
        record = threading.Lock()

        def attempt(user: dict) -> None:
            gate.wait()
            try:
                seats.claim_seats(show["show_id"], user["id"], [seat_id])
                outcome = "won"
            except seats.SeatUnavailable:
                outcome = "lost"
            except Exception as error:  # noqa: BLE001 - deliberately broad
                # Anything else is a design failure, not a lost race. "database
                # is locked" in particular has to be visible rather than
                # quietly counted as a loss, which is why it is not swallowed
                # into the 'lost' bucket.
                outcome = "error: {}: {}".format(type(error).__name__, error)
            with record:
                outcomes.append(outcome)

        threads = [threading.Thread(target=attempt, args=(user,)) for user in contenders]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual([], [o for o in outcomes if o.startswith("error")])
        self.assertEqual(1, outcomes.count("won"))
        self.assertEqual(len(contenders) - 1, outcomes.count("lost"))

        # The assertion that actually rules out a double booking: whatever the
        # nine losers were told, the table must contain exactly one claim.
        with database.read_connection() as connection:
            claims = connection.execute(
                "SELECT COUNT(*) AS n FROM seat_claims WHERE show_id = ? AND seat_id = ?",
                (show["show_id"], seat_id),
            ).fetchone()["n"]
        self.assertEqual(1, claims)


class ExpiryTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.show = self.make_show()
        self.all_seats = self.seat_ids(self.show["section_id"])
        self.ravi = self.make_user("ravi@test.dev")
        self.priya = self.make_user("priya@test.dev")

    def test_an_expired_hold_frees_the_seat_before_any_sweep_runs(self):
        """
        The heart of the TTL design. No sweeper is called anywhere in this test -
        the row is still sitting in seat_claims when the assertions run - and the
        seat is nonetheless free, because every read compares against the clock.
        """
        seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[0]])
        self.force_expiry("seat_claims")

        self.assertEqual("available", self.seat_status(self.show["show_id"], self.all_seats[0]))

        # Displayed as free is not the same as claimable. Prove the second one.
        hold = seats.claim_seats(
            self.show["show_id"], self.priya["id"], [self.all_seats[0]]
        )
        self.assertEqual([self.all_seats[0]], hold["seat_ids"])

    def test_sweeping_reports_every_freed_seat_and_then_finds_nothing(self):
        seats.claim_seats(self.show["show_id"], self.ravi["id"], self.all_seats[:2])
        self.force_expiry("seat_claims")

        freed = seats.sweep_expired_holds()

        self.assertEqual(
            {(self.show["show_id"], seat_id) for seat_id in self.all_seats[:2]},
            set(freed),
        )
        # Running twice must not re-announce seats already cleaned up.
        self.assertEqual([], seats.sweep_expired_holds())

    def test_a_live_hold_survives_the_sweep(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[0]])
        self.assertEqual([], seats.sweep_expired_holds())
        self.assertIsNotNone(seats.hold_details(hold["hold_group"], self.ravi["id"]))

    def test_checkout_cannot_load_an_expired_hold(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[0]])
        self.assertIsNotNone(seats.hold_details(hold["hold_group"], self.ravi["id"]))

        self.force_expiry("seat_claims")

        self.assertIsNone(seats.hold_details(hold["hold_group"], self.ravi["id"]))

    def test_a_hold_is_only_visible_to_its_owner(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], [self.all_seats[0]])
        self.assertIsNone(seats.hold_details(hold["hold_group"], self.priya["id"]))

    def test_prices_are_totalled_from_the_section(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], self.all_seats[:2])
        details = seats.hold_details(hold["hold_group"], self.ravi["id"])
        self.assertEqual(2 * self.show["price"], details["total_minor"])


class ReleaseTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.show = self.make_show()
        self.all_seats = self.seat_ids(self.show["section_id"])
        self.ravi = self.make_user("ravi@test.dev")
        self.priya = self.make_user("priya@test.dev")

    def test_releasing_a_hold_returns_the_seats_immediately(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], self.all_seats[:2])

        self.assertEqual(2, seats.release_hold(hold["hold_group"], self.ravi["id"]))
        self.assertEqual(6, self.available_count(self.show["show_id"]))

    def test_a_hold_group_alone_is_not_enough_to_release_it(self):
        """Knowing the token must not be authority to act on it."""
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], self.all_seats[:1])

        self.assertEqual(0, seats.release_hold(hold["hold_group"], self.priya["id"]))
        self.assertEqual("held", self.seat_status(self.show["show_id"], self.all_seats[0]))

    def test_releasing_twice_is_harmless(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], self.all_seats[:1])
        seats.release_hold(hold["hold_group"], self.ravi["id"])
        self.assertEqual(0, seats.release_hold(hold["hold_group"], self.ravi["id"]))


class ValidationTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.show = self.make_show(rows=3, per_row=4)   # 12 seats
        self.all_seats = self.seat_ids(self.show["section_id"])
        self.ravi = self.make_user("ravi@test.dev")

    def test_an_empty_selection_is_refused(self):
        with self.assertRaises(ValueError):
            seats.claim_seats(self.show["show_id"], self.ravi["id"], [])

    def test_more_seats_than_the_per_booking_limit_is_refused(self):
        too_many = self.all_seats[: seats.MAX_SEATS_PER_BOOKING + 1]
        with self.assertRaises(ValueError):
            seats.claim_seats(self.show["show_id"], self.ravi["id"], too_many)

    def test_seats_from_another_venue_are_refused(self):
        """
        Without this check a crafted request could hold seat ids from a different
        building, which then price at zero because no show_prices row matches.
        """
        other = catalogue.create_venue(
            "Somewhere Else", "Mumbai",
            [{"name": "Stalls", "rows": 1, "seats_per_row": 2}],
        )
        foreign = self.seat_ids(other["sections"][0]["id"])

        with self.assertRaises(ValueError):
            seats.claim_seats(self.show["show_id"], self.ravi["id"], foreign)

    def test_an_unknown_show_is_refused(self):
        with self.assertRaises(ValueError):
            seats.claim_seats(9999, self.ravi["id"], self.all_seats[:1])
