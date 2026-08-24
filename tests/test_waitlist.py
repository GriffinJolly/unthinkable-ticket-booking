"""
The waitlist and its time-limited offer cascade.

This is the subtlest flow in the system, so the tests are correspondingly
concrete: they sell a tiny section out, queue people behind it, cancel, and then
follow the freed seat as it is offered, claimed, or allowed to lapse down the
line. The invariant every test is really guarding: a freed seat is never on
general sale while somebody is still owed it.

A note on the section size. Every fixture here uses a two-seat section, which
makes the arithmetic in each test checkable by hand - "two seats freed, one
person waiting, so one offer and one seat back on sale" is a sentence you can
verify against the assertions without running anything. A realistic 200-seat
venue would prove nothing extra and hide the counting.
"""

from .base import AppTestCase  # imported first: sets the test environment
from backend import bookings, seats, waitlist


class WaitlistTestCase(AppTestCase):
    """A two-seat section, sold out by one customer, plus helpers to queue people."""

    def setUp(self) -> None:
        super().setUp()
        self.show = self.make_show(rows=1, per_row=2)
        self.section_id = self.show["section_id"]
        self.all_seats = self.seat_ids(self.section_id)

        self.owner = self.make_user("owner@test.dev")     # buys both seats
        hold = seats.claim_seats(self.show["show_id"], self.owner["id"], self.all_seats)
        self.booking = bookings.confirm_booking(hold["hold_group"], self.owner)
        self.clear_outbox()   # drop the owner's ticket email

    def join(self, email: str) -> tuple[dict, dict]:
        user = self.make_user(email)
        entry = waitlist.join(self.show["show_id"], self.section_id, user["id"])
        return user, entry

    def open_offer(self, user: dict) -> dict:
        """The live offer sitting against this user's waitlist entry, if any."""
        for entry in waitlist.my_entries(user["id"]):
            if entry["state"] == "offered" and entry["offer_token"]:
                return entry
        return {}

    def sell_as_singles(self) -> None:
        """
        Replace the owner's two-seat booking with two one-seat bookings, so that a
        later cancellation frees exactly one seat.

        Call this after the waitlist joins, never before - join() requires the
        section to be sold out.

        The direct DELETE is a test shortcut, not something the application does.
        Unwinding the owner's booking through cancel_booking would immediately
        offer both seats to the queue the test has not finished arranging yet,
        which is the very behaviour under test.
        """
        from backend import database

        with database.write_transaction() as connection:
            connection.execute("DELETE FROM seat_claims")
            connection.execute(
                "UPDATE bookings SET state = 'cancelled' WHERE id = ?",
                (self.booking["booking_id"],),
            )

        self.buyers = []
        self.single_bookings = []
        for index, seat_id in enumerate(self.all_seats):
            buyer = self.make_user("buyer{}@test.dev".format(index))
            hold = seats.claim_seats(self.show["show_id"], buyer["id"], [seat_id])
            self.buyers.append(buyer)
            self.single_bookings.append(
                bookings.confirm_booking(hold["hold_group"], buyer)
            )


class JoiningTests(WaitlistTestCase):
    def test_joining_a_sold_out_section_gives_a_queue_position(self):
        _user, entry = self.join("first@test.dev")
        self.assertEqual(1, entry["position"])
        self.assertEqual("waiting", entry["state"])

    def test_positions_are_handed_out_in_order(self):
        self.join("first@test.dev")
        _user, second = self.join("second@test.dev")
        self.assertEqual(2, second["position"])

    def test_you_cannot_join_a_section_that_still_has_seats(self):
        """
        A queue for a section that is still selling would never move, and the
        customer would sit waiting for an email about a seat visible on screen.
        """
        roomy = self.make_show(rows=2, per_row=3)
        customer = self.make_user("keen@test.dev")

        with self.assertRaises(waitlist.WaitlistError):
            waitlist.join(roomy["show_id"], roomy["section_id"], customer["id"])

    def test_joining_the_same_queue_twice_is_refused(self):
        user, _entry = self.join("first@test.dev")
        with self.assertRaises(waitlist.WaitlistError):
            waitlist.join(self.show["show_id"], self.section_id, user["id"])

    def test_leaving_a_queue_gives_up_your_position(self):
        user, entry = self.join("first@test.dev")
        waitlist.leave(entry["entry_id"], user["id"])
        self.assertEqual([], waitlist.my_entries(user["id"]))

    def test_you_cannot_walk_away_from_an_open_offer(self):
        """
        Leaving while an offer is outstanding would orphan the reserved seat: the
        entry would be gone, so the expiry cascade would have nothing to advance.
        """
        user, entry = self.join("first@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)

        with self.assertRaises(waitlist.WaitlistError):
            waitlist.leave(entry["entry_id"], user["id"])


class OfferOnCancellationTests(WaitlistTestCase):
    def test_cancelling_offers_the_freed_seats_to_the_queue(self):
        first_user, _ = self.join("first@test.dev")
        self.join("second@test.dev")

        result = bookings.cancel_booking(self.booking["booking_id"], self.owner)

        # Two seats freed and two people waiting, so both seats are owed to the
        # queue and nothing reaches general sale.
        self.assertEqual(2, result["seats_released"])
        self.assertEqual(2, result["seats_offered_to_waitlist"])
        self.assertEqual(0, self.available_count(self.show["show_id"]))

        # One offer email per freed seat. The glob is deliberately loose: outbox
        # filenames are timestamp-first, with the tag in the middle.
        self.assertEqual(2, len(self.outbox_files("*offer-*.eml")))

        offer = self.open_offer(first_user)
        self.assertTrue(offer)
        self.assertIsNotNone(offer["offer_token"])

    def test_the_longest_waiting_customer_is_offered_first(self):
        """One seat free, two waiting: the offer must go to the earlier joiner."""
        first_user, _ = self.join("first@test.dev")
        second_user, _ = self.join("second@test.dev")

        # Free exactly one seat by cancelling a one-seat booking.
        self.sell_as_singles()
        bookings.cancel_booking(self.single_bookings[0]["booking_id"], self.buyers[0])

        self.assertTrue(self.open_offer(first_user))
        self.assertFalse(self.open_offer(second_user))

    def test_an_offered_seat_reads_as_held_and_cannot_be_taken_by_a_passerby(self):
        # Two waiters so that BOTH freed seats stay reserved; with one waiter the
        # second seat correctly returns to general sale and would be claimable.
        self.join("first@test.dev")
        self.join("second@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)

        passerby = self.make_user("passerby@test.dev")
        for seat_id in self.all_seats:
            self.assertEqual("held", self.seat_status(self.show["show_id"], seat_id))
            with self.assertRaises(seats.SeatUnavailable):
                seats.claim_seats(self.show["show_id"], passerby["id"], [seat_id])

    def test_a_lone_waiter_gets_one_offer_and_the_spare_seat_goes_on_sale(self):
        """Two seats free, one person waiting: one offer, one seat back on sale."""
        self.join("only@test.dev")

        result = bookings.cancel_booking(self.booking["booking_id"], self.owner)

        self.assertEqual(1, result["seats_offered_to_waitlist"])
        self.assertEqual(1, self.available_count(self.show["show_id"]))

    def test_cancelling_with_an_empty_queue_frees_everything(self):
        result = bookings.cancel_booking(self.booking["booking_id"], self.owner)

        self.assertEqual(0, result["seats_offered_to_waitlist"])
        self.assertEqual(2, self.available_count(self.show["show_id"]))


class ClaimingOffersTests(WaitlistTestCase):
    def test_the_offered_customer_can_claim_the_seat(self):
        first_user, _ = self.join("first@test.dev")
        self.join("second@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        self.clear_outbox()

        token = self.open_offer(first_user)["offer_token"]
        claim = waitlist.claim_offer(token, first_user)

        self.assertEqual("confirmed", claim["state"])
        self.assertTrue(claim["reference"].startswith("TKT-"))
        self.assertEqual(1, len(claim["seats"]))

        # The entry is spent. my_entries only reports 'waiting' and 'offered', so
        # a converted entry drops out of the list entirely.
        self.assertFalse(self.open_offer(first_user))
        # And a real ticket email went out for the claimed seat.
        self.assertEqual(1, len(self.outbox_files("*ticket-*.eml")))

    def test_a_claimed_seat_reads_as_booked(self):
        first_user, _ = self.join("first@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        token = self.open_offer(first_user)["offer_token"]

        waitlist.claim_offer(token, first_user)

        booked = [
            seat_id for seat_id in self.all_seats
            if self.seat_status(self.show["show_id"], seat_id) == "booked"
        ]
        self.assertEqual(1, len(booked))

    def test_an_offer_cannot_be_claimed_twice(self):
        first_user, _ = self.join("first@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        token = self.open_offer(first_user)["offer_token"]

        waitlist.claim_offer(token, first_user)
        with self.assertRaises(waitlist.WaitlistError):
            waitlist.claim_offer(token, first_user)

    def test_another_account_cannot_claim_someone_elses_offer(self):
        """A forwarded email must not become a transferable seat."""
        first_user, _ = self.join("first@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        token = self.open_offer(first_user)["offer_token"]

        thief = self.make_user("thief@test.dev")
        with self.assertRaises(waitlist.WaitlistError):
            waitlist.claim_offer(token, thief)

    def test_an_expired_offer_cannot_be_claimed(self):
        first_user, _ = self.join("first@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        token = self.open_offer(first_user)["offer_token"]

        self.force_expiry("waitlist_offers")

        with self.assertRaises(waitlist.WaitlistError):
            waitlist.claim_offer(token, first_user)

    def test_offer_details_are_readable_without_signing_in(self):
        """
        The claim page loads this before the customer authenticates - the token is
        the credential. Requiring a login first would burn offer time on a
        sign-in redirect.
        """
        first_user, _ = self.join("first@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        token = self.open_offer(first_user)["offer_token"]

        details = waitlist.offer_details(token)

        self.assertEqual("pending", details["state"])
        self.assertEqual(first_user["email"], details["offered_to"])
        self.assertGreater(details["seconds_remaining"], 0)

    def test_an_unknown_token_has_no_details(self):
        self.assertIsNone(waitlist.offer_details("not-a-real-token"))

    def test_details_report_an_expired_offer_as_expired(self):
        first_user, _ = self.join("first@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        token = self.open_offer(first_user)["offer_token"]

        self.force_expiry("waitlist_offers")

        self.assertEqual("expired", waitlist.offer_details(token)["state"])


class OfferExpiryCascadeTests(WaitlistTestCase):
    def test_an_expired_offer_still_reads_as_held(self):
        """
        The invariant that took four files to keep consistent: an expired *offer*
        is not free. Until the sweeper re-homes it the seat stays held, because a
        passer-by taking it would rob the queue it was promised to.

        Two waiters here so both freed seats are offered, and the assertion can
        cover every seat in the section.
        """
        self.join("first@test.dev")
        self.join("second@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)

        self.force_expiry("seat_claims")   # both offers now past expires_at

        for seat_id in self.all_seats:
            self.assertEqual("held", self.seat_status(self.show["show_id"], seat_id))
        self.assertEqual(0, self.available_count(self.show["show_id"]))

    def test_an_expired_offer_is_not_claimable_by_a_passerby(self):
        self.join("first@test.dev")
        self.join("second@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        self.force_expiry("seat_claims")

        passerby = self.make_user("passerby@test.dev")
        with self.assertRaises(seats.SeatUnavailable):
            seats.claim_seats(self.show["show_id"], passerby["id"], [self.all_seats[0]])

    def test_a_lapsed_offer_cascades_to_the_next_person_in_line(self):
        """
        The headline waitlist behaviour. One seat, two waiters: the first lets the
        offer lapse, and the seat must move to the second rather than going back
        on general sale.
        """
        first_user, _ = self.join("first@test.dev")
        second_user, _ = self.join("second@test.dev")

        # Sell the section as two single seats so cancelling frees exactly one.
        self.sell_as_singles()
        bookings.cancel_booking(self.single_bookings[0]["booking_id"], self.buyers[0])

        # Sanity check on the setup before the interesting part.
        self.assertTrue(self.open_offer(first_user))
        self.assertFalse(self.open_offer(second_user))

        # First ignores the email. Both the offer and its seat reservation lapse.
        self.force_expiry("waitlist_offers")
        self.force_expiry("seat_claims")

        moved = waitlist.expire_stale_offers()

        self.assertEqual(1, moved)
        self.assertFalse(self.open_offer(first_user))
        # The seat walked down the queue instead of reaching the open market.
        self.assertTrue(self.open_offer(second_user))
        self.assertEqual(0, self.available_count(self.show["show_id"]))

    def test_someone_who_ignored_an_offer_does_not_keep_their_place(self):
        first_user, _ = self.join("first@test.dev")
        self.join("second@test.dev")
        self.sell_as_singles()
        bookings.cancel_booking(self.single_bookings[0]["booking_id"], self.buyers[0])

        self.force_expiry("waitlist_offers")
        self.force_expiry("seat_claims")
        waitlist.expire_stale_offers()

        # Their entry is 'expired', not back to 'waiting' - so they are not
        # offered the very next seat as well. my_entries hides expired entries.
        self.assertEqual([], waitlist.my_entries(first_user["id"]))

    def test_an_exhausted_queue_returns_the_seat_to_general_sale(self):
        self.join("only@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)

        self.force_expiry("waitlist_offers")
        self.force_expiry("seat_claims")
        waitlist.expire_stale_offers()

        # Nobody left to offer it to, so the seat must not stay locked forever.
        self.assertEqual(2, self.available_count(self.show["show_id"]))

    def test_expire_stale_offers_does_nothing_while_offers_are_live(self):
        self.join("first@test.dev")
        bookings.cancel_booking(self.booking["booking_id"], self.owner)
        self.assertEqual(0, waitlist.expire_stale_offers())
