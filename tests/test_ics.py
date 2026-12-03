"""Unit tests for notifier/ics.py (the ICS/iCalendar feed writer).

- text() escaping, fold() line folding (RFC 5545, 75 octets), utc() formatting,
  event_lines() and calendar() are each covered.
- No network call and no file I/O happen here: everything is pure string handling.
"""

import datetime as dt
import unittest
from zoneinfo import ZoneInfo

from notifier import ics

TZ = ZoneInfo("Europe/Bratislava")


# --------------------------------------------------------------------- text

class TextTests(unittest.TestCase):
    def test_escapes_backslash_semicolon_comma(self):
        self.assertEqual(ics.text("a\\b;c,d"), "a\\\\b\\;c\\,d")

    def test_escapes_crlf_and_lf_newlines(self):
        self.assertEqual(ics.text("a\r\nb\nc"), "a\\nb\\nc")

    def test_converts_non_string_values(self):
        self.assertEqual(ics.text(42), "42")

    def test_plain_text_is_unchanged(self):
        self.assertEqual(ics.text("Vývoz odpadu"), "Vývoz odpadu")


# --------------------------------------------------------------------- fold

class FoldTests(unittest.TestCase):
    def test_short_line_is_not_folded(self):
        self.assertEqual(ics.fold("SUMMARY:short"), "SUMMARY:short")

    def test_line_of_exactly_75_octets_is_not_folded(self):
        line = "X" * 75
        self.assertEqual(ics.fold(line), line)

    def test_splits_at_75_octets_for_ascii(self):
        line = "X" * 76
        folded = ics.fold(line)
        parts = folded.split("\r\n")
        self.assertEqual(len(parts), 2)
        self.assertEqual(len(parts[0].encode("utf-8")), 75)
        self.assertEqual(parts[1], " X")  # continuation: one leading space + the rest

    def test_continuation_lines_are_at_most_74_octets_of_content(self):
        line = "X" * (75 + 74 + 10)  # first line 75, second line 74, third line 10
        folded = ics.fold(line)
        parts = folded.split("\r\n")
        self.assertEqual(len(parts), 3)
        self.assertEqual(len(parts[0].encode("utf-8")), 75)
        self.assertEqual(len(parts[1].encode("utf-8")), 75)  # 1 space + 74 content octets
        self.assertEqual(parts[2], " " + "X" * 10)

    def test_fold_and_unfold_round_trip_with_diacritics(self):
        """A multi-byte character is never split across two physical lines."""
        original = "DESCRIPTION:" + "Vývoz odpadu – pripomienka pre Čiernu Vodu a Zohor, " * 3
        folded = ics.fold(original)
        physical = folded.split("\r\n")
        self.assertGreater(len(physical), 1)  # the line is long enough to be folded at all
        self.assertLessEqual(len(physical[0].encode("utf-8")), 75)
        for p in physical[1:]:
            self.assertTrue(p.startswith(" "))
            self.assertLessEqual(len(p.encode("utf-8")), 75)
        unfolded = physical[0] + "".join(p[1:] for p in physical[1:])
        self.assertEqual(unfolded, original)


# ---------------------------------------------------------------------- utc

class UtcTests(unittest.TestCase):
    def test_converts_local_time_to_utc_zulu(self):
        moment = dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ)  # CET, UTC+1 in December
        self.assertEqual(ics.utc(moment), "20261210T170000Z")

    def test_already_utc_is_unchanged_in_value(self):
        moment = dt.datetime(2026, 6, 1, 12, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(ics.utc(moment), "20260601T120000Z")


# ---------------------------------------------------------------- event_lines

class EventLinesTests(unittest.TestCase):
    def test_minimal_event_has_the_required_lines_and_a_display_alarm(self):
        ev = {"uid": "u1", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "Test"}
        lines = ics.event_lines(ev, "20261201T000000Z")
        self.assertEqual(lines[0], "BEGIN:VEVENT")
        self.assertEqual(lines[-1], "END:VEVENT")
        self.assertIn("UID:u1", lines)
        self.assertIn("DTSTAMP:20261201T000000Z", lines)
        self.assertIn("DTSTART:20261210T170000Z", lines)
        self.assertIn("DTEND:20261210T170100Z", lines)  # default minutes=1
        self.assertIn("SUMMARY:Test", lines)
        self.assertIn("TRANSP:TRANSPARENT", lines)
        # no event DESCRIPTION line (only the VALARM's own DESCRIPTION, mirroring the summary)
        self.assertEqual([l for l in lines if l.startswith("DESCRIPTION:")], ["DESCRIPTION:Test"])
        self.assertFalse(any(l.startswith("URL:") for l in lines))
        self.assertIn("BEGIN:VALARM", lines)
        self.assertIn("ACTION:DISPLAY", lines)
        self.assertIn("TRIGGER:PT0M", lines)
        self.assertIn("END:VALARM", lines)

    def test_description_and_url_and_custom_minutes(self):
        ev = {"uid": "u2", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "Test",
              "minutes": 5, "description": "line1\nline2", "url": "https://x.invalid/kalendar"}
        lines = ics.event_lines(ev, "20261201T000000Z")
        self.assertIn("DESCRIPTION:line1\\nline2", lines)
        self.assertIn("URL:https://x.invalid/kalendar", lines)
        self.assertIn("DTEND:20261210T170500Z", lines)

    def test_alarm_description_mirrors_the_summary(self):
        ev = {"uid": "u3", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "a;b"}
        lines = ics.event_lines(ev, "20261201T000000Z")
        self.assertEqual(lines.count("DESCRIPTION:a\\;b"), 1)  # the VALARM description, escaped


# ------------------------------------------------------------------ calendar

class CalendarTests(unittest.TestCase):
    def test_wraps_events_with_crlf_only_and_sorts_by_start(self):
        now = dt.datetime(2026, 12, 1, tzinfo=TZ)
        later = {"uid": "b", "start": dt.datetime(2026, 12, 11, 18, 0, tzinfo=TZ), "summary": "Second"}
        earlier = {"uid": "a", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "First"}
        text = ics.calendar("Môj kalendár", [later, earlier], now)
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        self.assertIn("X-WR-CALNAME:Môj kalendár\r\n", text)
        self.assertIn("REFRESH-INTERVAL;VALUE=DURATION:PT15M\r\n", text)
        self.assertLess(text.index("SUMMARY:First"), text.index("SUMMARY:Second"))
        # every line end is a CRLF: no bare "\n" remains once every "\r\n" is stripped out
        self.assertNotIn("\n", text.replace("\r\n", ""))

    def test_no_events_still_produces_a_valid_wrapper(self):
        now = dt.datetime(2026, 12, 1, tzinfo=TZ)
        text = ics.calendar("Empty", [], now)
        self.assertIn("BEGIN:VCALENDAR", text)
        self.assertIn("END:VCALENDAR", text)
        self.assertNotIn("BEGIN:VEVENT", text)

    def test_calendar_name_is_escaped(self):
        now = dt.datetime(2026, 12, 1, tzinfo=TZ)
        text = ics.calendar("a,b;c", [], now)
        self.assertIn("X-WR-CALNAME:a\\,b\\;c\r\n", text)


if __name__ == "__main__":
    unittest.main()
