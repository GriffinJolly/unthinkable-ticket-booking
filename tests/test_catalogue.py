"""
The read side: browsing and filtering shows, and the organiser's revenue report.

Availability arithmetic is what these exercise hardest. A browse card that
disagrees with the seat map - "3 seats left" over a map with none free - is a bug
a customer notices immediately, and the two are computed by different SQL, so
they need holding to the same rule on purpose.
"""

import time

from .base import AppTestCase  # imported first: sets the test environment
from backend import bookings, catalogue, database, seats

DAY = 86400


class BrowsingTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.data = self.make_show(rows=2, per_row=3)   # 6 seats
        self.show_id = self.data["show_id"]
        self.all_seats = self.seat_ids(self.data["section_id"])
        self.customer = self.make_user("ravi@test.dev")

    def card(self) -> dict:
        return catalogue.list_shows(show_id=self.show_id)[0]

    def test_a_new_show_lists_with_every_seat_available(self):
        show = self.card()
        self.assertEqual(6, show["total_seats"])
        self.assertEqual(6, show["available_seats"])
        self.assertFalse(show["sold_out"])

    def test_the_card_shows_the_cheapest_price(self):
        self.assertEqual(self.data["price"], self.card()["from_price_minor"])

    def test_a_live_hold_reduces_availability_on_the_card(self):
        seats.claim_seats(self.show_id, self.customer["id"], self.all_seats[:2])
        self.assertEqual(4, self.card()["available_seats"])

    def test_an_expired_hold_does_not_count_against_availability(self):
        """The card and the seat map have to agree that an expired hold is free."""
        seats.claim_seats(self.show_id, self.customer["id"], self.all_seats[:2])
        self.force_expiry("seat_claims")

        self.assertEqual(6, self.card()["available_seats"])
        self.assertEqual(6, self.available_count(self.show_id))

    def test_selling_every_seat_flips_the_sold_out_flag(self):
        hold = seats.claim_seats(self.show_id, self.customer["id"], self.all_seats)
        bookings.confirm_booking(hold["hold_group"], self.customer)

        show = self.card()
        self.assertEqual(0, show["available_seats"])
        self.assertTrue(show["sold_out"])

    def test_filters_narrow_the_listing(self):
        self.make_other_show("Jazz Night", kind="concert", city="Mumbai")

        self.assertTrue(all(s["kind"] == "concert" for s in catalogue.list_shows(kind="concert")))
        self.assertTrue(all(s["city"] == "Mumbai" for s in catalogue.list_shows(city="Mumbai")))
        self.assertEqual(
            ["Jazz Night"], [s["title"] for s in catalogue.list_shows(search="Jazz")]
        )

    def test_search_is_case_insensitive(self):
        self.make_other_show("Jazz Night", kind="concert", city="Mumbai")
        self.assertEqual(1, len(catalogue.list_shows(search="jazz")))

    def test_a_show_that_has_started_drops_off_the_listing(self):
        """
        create_show refuses a past start time, so the row is backdated directly.
        Browsing must hide it, and include_past must bring it back for history.
        """
        with database.write_transaction() as connection:
            connection.execute(
                "UPDATE shows SET starts_at = ? WHERE id = ?",
                (int(time.time()) - DAY, self.show_id),
            )

        self.assertEqual([], catalogue.list_shows())
        self.assertEqual(1, len(catalogue.list_shows(include_past=True)))

    def test_cities_are_listed_for_the_filter(self):
        self.make_other_show("Jazz Night", kind="concert", city="Mumbai")
        self.assertEqual(["Chennai", "Mumbai"], catalogue.list_cities())

    # helper ---------------------------------------------------------------

    def make_other_show(self, title: str, *, kind: str, city: str) -> dict:
        organiser = self.make_user("organiser2@test.dev", "organiser")
        venue = catalogue.create_venue(
            "Other Venue", city, [{"name": "Stalls", "rows": 2, "seats_per_row": 3}]
        )
        return catalogue.create_show(
            organiser["id"], venue["id"], title, kind, "",
            int(time.time()) + DAY,
            {str(venue["sections"][0]["id"]): 15000},
        )


class VenueAndShowCreationTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.organiser = self.make_user("organiser@test.dev", "organiser")

    def test_a_venue_materialises_every_seat(self):
        venue = catalogue.create_venue(
            "Two Section Hall", "Chennai",
            [{"name": "Premium", "rows": 2, "seats_per_row": 4},
             {"name": "Standard", "rows": 3, "seats_per_row": 5}],
        )
        self.assertEqual(8 + 15, venue["total_seats"])
        # Nearest the stage first, which is the order the seat map renders in.
        self.assertEqual(["Premium", "Standard"], [s["name"] for s in venue["sections"]])

    def test_row_labels_continue_past_z(self):
        """A 30-row venue must not produce duplicate labels and trip the index."""
        venue = catalogue.create_venue(
            "Arena", "Chennai", [{"name": "Stands", "rows": 28, "seats_per_row": 1}]
        )
        self.assertEqual(28, venue["total_seats"])

    def test_a_venue_needs_at_least_one_section(self):
        with self.assertRaises(catalogue.CatalogueError):
            catalogue.create_venue("Empty Hall", "Chennai", [])

    def test_an_oversized_layout_is_refused(self):
        """A guard against a typo building a million seat rows and hanging."""
        with self.assertRaises(catalogue.CatalogueError):
            catalogue.create_venue(
                "Impossible Arena", "Chennai",
                [{"name": "Everywhere", "rows": 1000, "seats_per_row": 1000}],
            )

    def test_every_section_must_be_priced(self):
        venue = catalogue.create_venue(
            "Two Section Hall", "Chennai",
            [{"name": "Premium", "rows": 1, "seats_per_row": 2},
             {"name": "Standard", "rows": 1, "seats_per_row": 2}],
        )
        # An unpriced section would render as bookable seats totalling zero.
        only_one = {str(venue["sections"][0]["id"]): 30000}

        with self.assertRaises(catalogue.CatalogueError):
            catalogue.create_show(
                self.organiser["id"], venue["id"], "Half Priced", "concert", "",
                int(time.time()) + DAY, only_one,
            )

    def test_a_show_cannot_start_in_the_past(self):
        venue = catalogue.create_venue(
            "Hall", "Chennai", [{"name": "Stalls", "rows": 1, "seats_per_row": 2}]
        )
        with self.assertRaises(catalogue.CatalogueError):
            catalogue.create_show(
                self.organiser["id"], venue["id"], "Yesterday", "movie", "",
                int(time.time()) - DAY,
                {str(venue["sections"][0]["id"]): 10000},
            )


class RevenueReportTests(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.data = self.make_show(rows=2, per_row=3, price=25000)
        self.organiser = self.data["organiser"]
        self.customer = self.make_user("ravi@test.dev")

    def book(self, count: int) -> dict:
        hold = seats.claim_seats(
            self.data["show_id"], self.customer["id"],
            self.seat_ids(self.data["section_id"])[:count],
        )
        return bookings.confirm_booking(hold["hold_group"], self.customer)

    def report(self) -> dict:
        return catalogue.show_report(self.data["show_id"], self.organiser["id"])

    def test_revenue_counts_confirmed_bookings(self):
        self.book(2)   # 2 seats x 25000

        report = self.report()
        self.assertEqual(1, report["confirmed_bookings"])
        self.assertEqual(2, report["seats_sold"])
        self.assertEqual(50000, report["revenue_minor"])
        self.assertEqual(6, report["total_seats"])

    def test_a_cancellation_is_reported_as_refunded_not_netted_off(self):
        booking = self.book(2)
        bookings.cancel_booking(booking["booking_id"], self.customer)

        report = self.report()
        # "Sold 50000, refunded 50000" is two facts an organiser needs, and it is
        # not the same information as a single net figure of zero.
        self.assertEqual(0, report["confirmed_bookings"])
        self.assertEqual(1, report["cancelled_bookings"])
        self.assertEqual(0, report["revenue_minor"])
        self.assertEqual(50000, report["refunded_minor"])
        self.assertEqual(0, report["seats_sold"])

    def test_the_per_section_breakdown_adds_up(self):
        self.book(3)

        section = self.report()["sections"][0]
        self.assertEqual("Stalls", section["section_name"])
        self.assertEqual(3, section["seats_sold"])
        self.assertEqual(75000, section["revenue_minor"])
        self.assertEqual(50.0, section["fill_percent"])

    def test_a_report_belongs_to_its_organiser_only(self):
        stranger = self.make_user("stranger@test.dev", "organiser")
        self.assertIsNone(catalogue.show_report(self.data["show_id"], stranger["id"]))

    def test_an_empty_show_reports_zeroes_not_nulls(self):
        """SUM over no rows is NULL in SQLite - the report has to coalesce it."""
        report = self.report()
        self.assertEqual(0, report["confirmed_bookings"])
        self.assertEqual(0, report["cancelled_bookings"])
        self.assertEqual(0, report["revenue_minor"])
        self.assertEqual(0.0, report["fill_percent"])
