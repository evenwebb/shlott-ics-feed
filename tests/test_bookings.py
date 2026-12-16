import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests

import generate_ics as scraper


def response(text, status=200):
    resp = requests.Response()
    resp.status_code = status
    resp.url = "https://www.shlott.com/bookings/up-coming"
    resp._content = text.encode()
    return resp


def booking_table(booking_id, start="13/01/2027 19:00", end="13/01/2027 20:00"):
    return (
        '<table class="data-table"><tbody><tr>'
        f"<td>{start}</td><td>{end}</td><td></td><td>Member</td><td>Lesson</td>"
        f'<td><button data-booking-id="{booking_id}"></button></td>'
        "</tr></tbody></table>"
    )


class BookingsTests(unittest.TestCase):
    def test_year_is_explicit(self):
        _, bookings = scraper.parse_upcoming_rows(booking_table("1"))
        self.assertEqual(bookings[0].start, datetime(2027, 1, 13, 19, tzinfo=timezone.utc))

    @patch.object(scraper, "enrich_booking")
    @patch.object(scraper, "fetch_with_retries")
    def test_valid_empty_pending_list(self, fetch, enrich):
        fetch.side_effect = [
            response(booking_table("1")),
            response("<p>No pending bookings</p>"),
        ]
        _, bookings = scraper.scrape_bookings(Mock())
        self.assertEqual(len(bookings), 1)
        self.assertFalse(bookings[0].pending)

    @patch.object(scraper, "fetch_with_retries")
    def test_pending_http_failure_aborts(self, fetch):
        fetch.side_effect = [response(booking_table("1")), response("Error", 503)]
        with self.assertRaises(requests.HTTPError):
            scraper.scrape_bookings(Mock())

    @patch.object(scraper, "fetch_with_retries")
    def test_pending_network_failure_aborts(self, fetch):
        fetch.side_effect = [response(booking_table("1")), requests.Timeout()]
        with self.assertRaises(requests.Timeout):
            scraper.scrape_bookings(Mock())

    @patch.object(scraper, "fetch_with_retries")
    def test_missing_pending_table_aborts(self, fetch):
        fetch.side_effect = [response(booking_table("1")), response("<html>Changed layout</html>")]
        with self.assertRaises(SystemExit) as error:
            scraper.scrape_bookings(Mock())
        self.assertEqual(error.exception.code, 1)

    def test_unparseable_booking_aborts(self):
        with self.assertRaises(ValueError):
            scraper.parse_upcoming_rows(booking_table("1", start="invalid"))

    def test_empty_table_placeholder_is_valid(self):
        _, bookings = scraper.parse_upcoming_rows(
            '<table class="data-table"><tbody><tr><td colspan="6">No data available in table</td></tr></tbody></table>'
        )
        self.assertEqual(bookings, [])

    def test_calendar_validation_allows_complete_empty_list_and_rejects_bad_events(self):
        self.assertEqual(scraper.validate_calendar(scraper.generate_ical([], "Club")), 0)
        _, bookings = scraper.parse_upcoming_rows(booking_table("1"))
        event = scraper.make_vevent(bookings[0], datetime(2026, 12, 16, tzinfo=timezone.utc))
        self.assertEqual(scraper.validate_calendar(scraper.generate_ical([event], "Club")), 1)
        with self.assertRaises(ValueError):
            scraper.validate_calendar(scraper.generate_ical([event, event], "Club"))
        with self.assertRaises(ValueError):
            scraper.validate_calendar(
                scraper.generate_ical([event.replace("END:VEVENT", "")], "Club")
            )

    def test_temporary_cookie_file_removed_on_success_and_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail), TemporaryDirectory() as tmp:
                path = Path(tmp) / "cookies.txt"
                path.write_text("test content")
                with (
                    patch.dict("os.environ", {"SHLOTT_COOKIES": "test", "SHLOTT_COOKIE": ""}),
                    patch.object(scraper, "_write_temp_netscape", return_value=str(path)),
                    patch.object(
                        scraper, "_load_netscape", side_effect=ValueError if fail else None
                    ),
                ):
                    if fail:
                        with self.assertRaises(ValueError):
                            scraper.build_session()
                    else:
                        scraper.build_session().close()
                self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
