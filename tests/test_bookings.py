"""
Booking a hold into a ticket, cancelling, QR verification, and the email that
goes out. Everything from "I have seats held" to "I have a ticket in my inbox".
"""

from .base import AppTestCase  # imported first: sets the test environment
from backend import bookings, seats, tickets


class ConfirmBookingTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.show = self.make_show()
        self.all_seats = self.seat_ids(self.show["section_id"])
        self.ravi = self.make_user("ravi@test.dev")
        self.clear_outbox()

    def _hold(self, count: int = 2):
        return seats.claim_seats(
            self.show["show_id"], self.ravi["id"], self.all_seats[:count]
        )

    def test_a_hold_becomes_a_confirmed_booking(self):
        hold = self._hold(2)
        booking = bookings.confirm_booking(hold["hold_group"], self.ravi)

        self.assertEqual("confirmed", booking["state"])
        self.assertTrue(booking["reference"].startswith("TKT-"))
        self.assertEqual(2 * self.show["price"], booking["total_minor"])
        self.assertEqual(2, len(booking["seats"]))

    def test_booked_seats_read_as_booked_on_the_map(self):
        hold = self._hold(1)
        bookings.confirm_booking(hold["hold_group"], self.ravi)
        self.assertEqual("booked", self.seat_status(self.show["show_id"], self.all_seats[0]))

    def test_booking_writes_one_ticket_email_with_the_qr(self):
        hold = self._hold(1)
        booking = bookings.confirm_booking(hold["hold_group"], self.ravi)

        emails = self.outbox_files("*.eml")
        self.assertEqual(1, len(emails))

        raw = emails[0].read_text(encoding="utf-8", errors="replace")
        # The reference has to be in the human-readable body, and the QR has to
        # be attached under the cid the HTML <img> points at.
        self.assertIn(booking["reference"], raw)
        self.assertIn("ticket-qr", raw)
        # The loose PNG is dropped alongside so the QR is scannable without an
        # email client at all.
        self.assertEqual(1, len(self.outbox_files("*-qr.png")))

    def test_the_same_hold_cannot_be_booked_twice(self):
        hold = self._hold(1)
        bookings.confirm_booking(hold["hold_group"], self.ravi)

        # The second call finds no rows still in state 'held' - the first
        # promoted them to 'booked' - so it reads as a vanished hold, not a
        # double booking.
        with self.assertRaises(bookings.BookingError):
            bookings.confirm_booking(hold["hold_group"], self.ravi)

    def test_an_expired_hold_cannot_be_booked(self):
        hold = self._hold(1)
        self.force_expiry("seat_claims")

        with self.assertRaises(bookings.BookingError) as caught:
            bookings.confirm_booking(hold["hold_group"], self.ravi)
        # Distinct wording from "never heard of this hold" - the UI shows a
        # different message for each.
        self.assertIn("released", str(caught.exception).lower())

    def test_an_unknown_hold_group_is_refused(self):
        with self.assertRaises(bookings.BookingError):
            bookings.confirm_booking("not-a-real-group", self.ravi)


class BookingHistoryTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.show = self.make_show()
        self.all_seats = self.seat_ids(self.show["section_id"])
        self.ravi = self.make_user("ravi@test.dev")
        self.priya = self.make_user("priya@test.dev")

    def _book(self, user, count):
        hold = seats.claim_seats(self.show["show_id"], user["id"], self.all_seats[:count])
        return bookings.confirm_booking(hold["hold_group"], user)

    def test_history_lists_a_customers_own_bookings_only(self):
        mine = self._book(self.ravi, 1)

        ravi_history = bookings.list_bookings(self.ravi["id"])
        priya_history = bookings.list_bookings(self.priya["id"])

        self.assertEqual([mine["reference"]], [b["reference"] for b in ravi_history])
        self.assertEqual([], priya_history)

    def test_a_confirmed_future_booking_can_be_cancelled(self):
        self._book(self.ravi, 1)
        row = bookings.list_bookings(self.ravi["id"])[0]
        self.assertTrue(row["can_cancel"])

    def test_get_booking_is_scoped_to_its_owner(self):
        booking = self._book(self.ravi, 1)
        self.assertIsNotNone(bookings.get_booking(booking["booking_id"], self.ravi["id"]))
        # Another user cannot read it by guessing the id.
        self.assertIsNone(bookings.get_booking(booking["booking_id"], self.priya["id"]))


class CancellationTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.show = self.make_show()
        self.all_seats = self.seat_ids(self.show["section_id"])
        self.ravi = self.make_user("ravi@test.dev")

    def test_cancelling_with_no_waitlist_frees_the_seats(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], self.all_seats[:2])
        booking = bookings.confirm_booking(hold["hold_group"], self.ravi)

        result = bookings.cancel_booking(booking["booking_id"], self.ravi)

        self.assertEqual("cancelled", result["state"])
        self.assertEqual(2, result["seats_released"])
        self.assertEqual(0, result["seats_offered_to_waitlist"])
        # No queue, so the seats go straight back to general sale.
        self.assertEqual(6, self.available_count(self.show["show_id"]))

    def test_a_booking_cannot_be_cancelled_twice(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], self.all_seats[:1])
        booking = bookings.confirm_booking(hold["hold_group"], self.ravi)
        bookings.cancel_booking(booking["booking_id"], self.ravi)

        with self.assertRaises(bookings.BookingError):
            bookings.cancel_booking(booking["booking_id"], self.ravi)

    def test_cancelling_someone_elses_booking_is_refused(self):
        hold = seats.claim_seats(self.show["show_id"], self.ravi["id"], self.all_seats[:1])
        booking = bookings.confirm_booking(hold["hold_group"], self.ravi)
        stranger = self.make_user("stranger@test.dev")

        with self.assertRaises(bookings.BookingError):
            bookings.cancel_booking(booking["booking_id"], stranger)


class QrVerificationTests(AppTestCase):
    def test_a_genuine_payload_round_trips_to_its_reference(self):
        payload = tickets.build_payload("TKT-ABC123")
        self.assertEqual("TKT-ABC123", tickets.read_payload(payload))

    def test_a_tampered_reference_is_rejected(self):
        payload = tickets.build_payload("TKT-ABC123")
        # Swap the reference but keep the original signature: the HMAC no longer
        # matches, so verification fails before any database lookup.
        version, _reference, signature = payload.split("|")
        forged = "{}|{}|{}".format(version, "TKT-ZZZ999", signature)
        self.assertIsNone(tickets.read_payload(forged))

    def test_a_malformed_payload_is_rejected(self):
        self.assertIsNone(tickets.read_payload("garbage"))
        self.assertIsNone(tickets.read_payload("TKT1|only-two-parts"))

    def test_check_in_accepts_a_real_ticket_and_rejects_a_cancelled_one(self):
        show = self.make_show()
        seat_list = self.seat_ids(show["section_id"])
        ravi = self.make_user("ravi@test.dev")
        hold = seats.claim_seats(show["show_id"], ravi["id"], seat_list[:1])
        booking = bookings.confirm_booking(hold["hold_group"], ravi)

        payload = tickets.build_payload(booking["reference"])
        gate = bookings.check_in(payload)
        self.assertTrue(gate["valid"])
        self.assertEqual(booking["reference"], gate["reference"])

        bookings.cancel_booking(booking["booking_id"], ravi)
        after = bookings.check_in(payload)
        self.assertFalse(after["valid"])

    def test_check_in_rejects_a_forged_qr_without_a_lookup(self):
        result = bookings.check_in("TKT1|TKT-NOPE00|deadbeefcafe")
        self.assertFalse(result["valid"])
