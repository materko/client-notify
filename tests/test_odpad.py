"""Unit tests for notifier/modules/odpad/__init__.py (the odpad module).

- The module has two municipalities (features): chorvatsky_grob and zohor (see odpad.OBCE).
- Uses a small calendar fixture per municipality (tests/fixtures/calendar_data_min.json and
  tests/fixtures/calendar_data_zohor_min.json) instead of the real calendar files, so the
  tests do not depend on real-world holiday dates.
- Uses two Google Sheets CSV fixtures (tests/fixtures/sheet_chgrob_2026_v1/v2.csv) that
  parse_sheet() accepts, and one Zohor HTML page fixture (tests/fixtures/zohor_page.html)
  that zohor_rows()/zohor_tables_csv() accept, built in each municipality's table format.
- No network call and no real SMTP happen: core.http_get and the mailer are mocked.
"""

import datetime as dt
import os
import re
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from notifier import core
from notifier.modules import odpad
from tests._helpers import CALENDAR_FILE, FIXTURES, read_fixture

TZ = ZoneInfo("Europe/Bratislava")
MIN_CAL_FILE = os.path.join(FIXTURES, "calendar_data_min.json")
ZOHOR_MIN_CAL_FILE = os.path.join(FIXTURES, "calendar_data_zohor_min.json")


def make_cfg(tmpdir, sheets_enabled=True, calendar_file=MIN_CAL_FILE, zohor_calendar_file=ZOHOR_MIN_CAL_FILE):
    """Build a resolved config with both odpad features, using the minimal calendars, no subscribers."""
    raw = {
        "timezone": "Europe/Bratislava",
        "admin_email": "admin@example.com",
        "smtp": {"host": "smtp.invalid", "from": "n@example.com"},
        "kuma": {"push_url": ""},
        "modules": {"odpad": {
            "enabled": True,
            "features": {
                "chorvatsky_grob": {
                    "enabled": True,
                    "calendar_file": calendar_file,
                    "page_check": {"url": "https://example.invalid/kalendar", "interval_hours": 24},
                    "sheets": {"enabled": sheets_enabled, "interval_days": 7},
                },
                "zohor": {
                    "enabled": True,
                    "calendar_file": zohor_calendar_file,
                    "page_check": {"url": "https://example.invalid/zohor", "interval_hours": 24},
                    "sheets": {"enabled": sheets_enabled, "interval_days": 7},
                },
            },
        }},
        "recipients": [],
    }
    return core.resolve_config(raw, tmpdir)


def add_recipient(cfg, email, sub, obec="chorvatsky_grob", enabled=True, rid=None, name=""):
    """Add a recipient subscribed to one feature (obec) of odpad, allowed to use that obec."""
    cfg["recipients"].append({"id": rid or email, "email": email, "name": name, "enabled": enabled,
                              "subscriptions": {"odpad": {obec: sub}},
                              "allowed": {"odpad": [obec]}})


def fake_http_get(pdf_bytes=b"pdf-bytes-v1"):
    def _get(url, timeout=30):
        if url.endswith(".pdf"):
            return pdf_bytes
        return b'<a href="/cal.pdf">kalendar</a>'
    return _get


class FakeMailer:
    """A mailer double: records sent mail, can be told to fail."""

    def __init__(self):
        self.sent = []
        self.html = []  # HTML part of each sent mail (None for text-only mail)
        self.fail = False

    def send(self, to, subject, body, html=None):
        if self.fail:
            raise OSError("SMTP 421 service not available")
        self.sent.append((to, subject, body))
        self.html.append(html)


class FakePusher:
    """A core.Pusher double: records sent push notifications, can be told to fail."""

    def __init__(self):
        self.sent = []
        self.fail = False

    def send(self, topic, title, message, click="", tags=()):
        if self.fail:
            raise OSError("ntfy 500 Internal Server Error")
        self.sent.append((topic, title, message, click, tuple(tags)))


def make_base_ctx(cfg, state, now, mailer, force=(), dry_run=False):
    return core.RunContext(cfg, "odpad", state, mailer, now, set(force), dry_run)


def make_ctx(cfg, state, now, mailer, obec="chorvatsky_grob", force=(), dry_run=False):
    """Return a FeatureContext for one municipality, for the tests of feature-level functions."""
    return odpad.FeatureContext(make_base_ctx(cfg, state, now, mailer, force, dry_run), obec)


# -------------------------------------------------------------------- tables

class LoadCalendarTests(unittest.TestCase):
    def test_loads_and_caches_by_path(self):
        odpad._calendars.pop(MIN_CAL_FILE, None)  # start from a clean cache for this test
        try:
            with mock.patch("notifier.modules.odpad.core.load_json",
                            wraps=core.load_json) as loader:
                cal1 = odpad.load_calendar({"calendar_file": MIN_CAL_FILE})
                cal2 = odpad.load_calendar({"calendar_file": MIN_CAL_FILE})
                self.assertIs(cal1, cal2)
                loader.assert_called_once()
        finally:
            odpad._calendars.pop(MIN_CAL_FILE, None)

    def test_real_calendar_file_loads(self):
        cal = odpad.load_calendar({"calendar_file": CALENDAR_FILE})
        self.assertIn("zko", cal)
        self.assertIn("2026", cal["years"])

    def test_real_zohor_calendar_file_loads(self):
        zohor_file = os.path.join(os.path.dirname(CALENDAR_FILE), "zohor_data.json")
        cal = odpad.load_calendar({"calendar_file": zohor_file})
        self.assertIn("zohor", cal["zko"]["areas"])
        self.assertIn("2026", cal["years"])


class ParseSheetTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def test_parses_fixture_v1(self):
        p = odpad.parse_sheet(read_fixture("sheet_chgrob_2026_v1.csv"), self.cal)
        self.assertEqual(p["year"], 2026)
        self.assertEqual(p["area"], "chgrob")
        self.assertEqual(len(p["codes"]["F52"]), 5)
        self.assertEqual(p["events"], [(dt.date(2026, 12, 1), "Mikulassky jarmok")])
        self.assertEqual(p["seko"], {dt.date(2026, 12, 5): "10 - 14"})

    def test_raises_without_year_or_f52(self):
        with self.assertRaises(ValueError):
            odpad.parse_sheet("a,b,c\n", self.cal)

    def test_raises_when_f52_weekday_matches_no_area(self):
        # F52 dates all on a Monday (weekday 0): no area in the fixture calendar has weekday 0.
        csv_text = ("December 2026,,,,,,,,,,,,\n"
                    "pondelok,,7,,F52,,,,,,,,\n"
                    "pondelok,,14,,F52,,,,,,,,\n")
        with self.assertRaises(ValueError):
            odpad.parse_sheet(csv_text, self.cal)


class ShortDateTests(unittest.TestCase):
    def test_format(self):
        self.assertEqual(odpad.short_date(dt.date(2026, 3, 5)), "5.3.")


class SekoEventsTests(unittest.TestCase):
    def test_normal_hours_produce_no_event(self):
        # Saturday with the normal 9-13 hours: no event.
        seko = {dt.date(2026, 12, 5): "9 - 13"}  # 2026-12-05 is a Saturday
        self.assertEqual(odpad.seko_events(seko), [])

    def test_abnormal_hours_produce_an_event(self):
        seko = {dt.date(2026, 12, 5): "10 - 14"}
        out = odpad.seko_events(seko)
        self.assertEqual(out, [(dt.date(2026, 12, 5), "otváracie hodiny 10 - 14")])

    def test_closed_single_weekday_is_reported(self):
        seko = {dt.date(2026, 12, 7): "X"}  # Monday closed: not a plain Sunday
        out = odpad.seko_events(seko)
        self.assertEqual(out, [(dt.date(2026, 12, 7), "zatvorený 7.12.")])

    def test_closed_plain_sunday_is_not_reported(self):
        seko = {dt.date(2026, 12, 6): "X"}  # Sunday, normally closed
        self.assertEqual(odpad.seko_events(seko), [])

    def test_closed_range_is_merged(self):
        seko = {dt.date(2026, 12, 24): "X", dt.date(2026, 12, 25): "X", dt.date(2026, 12, 26): "X"}
        out = odpad.seko_events(seko)
        self.assertEqual(out, [(dt.date(2026, 12, 24), "zatvorený 24.12. – 26.12.")])


class SheetCsvUrlTests(unittest.TestCase):
    def test_converts_pubhtml_to_csv_export(self):
        src = ("https://docs.google.com/spreadsheets/d/e/2PACX/pubhtml?gid=123456&amp;single=true")
        url = odpad.sheet_csv_url(src)
        self.assertIn("/pub?", url)
        self.assertIn("gid=123456", url)
        self.assertIn("output=csv", url)
        self.assertNotIn("pubhtml", url)

    def test_missing_gid_defaults_to_zero(self):
        url = odpad.sheet_csv_url("https://docs.google.com/spreadsheets/d/e/x/pubhtml")
        self.assertIn("gid=0", url)


class DownloadTablesTests(unittest.TestCase):
    def test_downloads_every_table_on_the_page(self):
        cal = core.load_json(MIN_CAL_FILE)
        csv_v1 = read_fixture("sheet_chgrob_2026_v1.csv")
        page_html = ('<iframe src="https://docs.google.com/spreadsheets/d/e/x/pubhtml?gid=1"></iframe>')

        def fake_get(url, timeout=30):
            if "docs.google.com" in url:
                return csv_v1.encode("utf-8")
            return page_html.encode("utf-8")

        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_get):
            tables = odpad.download_tables("https://example.invalid/kalendar", cal)
        self.assertEqual(list(tables), ["2026|chgrob"])
        self.assertEqual(tables["2026|chgrob"]["csv"], csv_v1)

    def test_raises_without_any_table(self):
        with mock.patch("notifier.modules.odpad.core.http_get", return_value=b"<html></html>"):
            with self.assertRaises(RuntimeError):
                odpad.download_tables("https://example.invalid/kalendar", {})


# ------------------------------------------------------------------- Zohor

class TableParserTests(unittest.TestCase):
    def test_collects_rows_of_every_table(self):
        p = odpad.TableParser()
        p.feed(read_fixture("zohor_page.html"))
        self.assertEqual(len(p.tables), 2)
        self.assertEqual(p.tables[0][0][0], "DÁTUM")
        self.assertEqual(p.tables[0][1][0], "12.01.2026")
        self.assertEqual(p.tables[1][0], ["Legenda"])

    def test_collapses_internal_whitespace_in_cells(self):
        p = odpad.TableParser()
        p.feed("<table><tr><td>  a \n b  </td></tr></table>")
        self.assertEqual(p.tables, [[["a b"]]])


class ZohorRowsTests(unittest.TestCase):
    def setUp(self):
        p = odpad.TableParser()
        p.feed(read_fixture("zohor_page.html"))
        self.tables = p.tables

    def test_first_table_parses_dates_and_codes(self):
        rows = odpad.zohor_rows(self.tables[0])
        self.assertEqual(rows, [
            (12, 1, 2026, ["M1", "M2"]),
            (26, 1, 2026, ["M2"]),
            (7, 4, 2025, ["PKV"]),  # the typo year, not yet corrected at this level
            (2, 2, 2026, ["PAP"]),
        ])

    def test_table_without_dátum_header_is_ignored(self):
        self.assertEqual(odpad.zohor_rows(self.tables[1]), [])

    def test_table_without_pkv_column_is_ignored(self):
        table = [["DÁTUM", "Deň"], ["01.01.2026", "Štvrtok"]]
        self.assertEqual(odpad.zohor_rows(table), [])


class ZohorTablesCsvTests(unittest.TestCase):
    def test_wrong_year_row_is_corrected_and_second_table_ignored(self):
        by_year = odpad.zohor_tables_csv(read_fixture("zohor_page.html"))
        self.assertEqual(set(by_year), {2026})
        csv_text = by_year[2026]
        self.assertIn("2026-04-07,PKV", csv_text)  # corrected from 07.04.25
        self.assertIn("2026-01-12,M1 M2", csv_text)
        self.assertIn("2026-01-26,M2", csv_text)
        self.assertIn("2026-02-02,PAP", csv_text)

    def test_no_tables_gives_empty_dict(self):
        self.assertEqual(odpad.zohor_tables_csv("<html><body>no tables here</body></html>"), {})


class ParseZohorTests(unittest.TestCase):
    def test_parses_normalised_csv(self):
        cal = core.load_json(ZOHOR_MIN_CAL_FILE)
        csv_text = "2026-01-12,M1 M2\n2026-01-26,M2\n2026-04-07,PKV\n2026-02-02,PAP\n"
        p = odpad.parse_zohor(csv_text, cal)
        self.assertEqual(p["year"], 2026)
        self.assertEqual(p["area"], "zohor")
        self.assertEqual(p["codes"]["M1"], [dt.date(2026, 1, 12)])
        self.assertEqual(p["codes"]["M2"], [dt.date(2026, 1, 12), dt.date(2026, 1, 26)])
        self.assertEqual(p["events"], [])
        self.assertEqual(p["seko"], {})

    def test_raises_on_empty_csv(self):
        cal = core.load_json(ZOHOR_MIN_CAL_FILE)
        with self.assertRaises(ValueError):
            odpad.parse_zohor("", cal)


class DownloadZohorTablesTests(unittest.TestCase):
    def test_downloads_and_parses_page(self):
        cal = core.load_json(ZOHOR_MIN_CAL_FILE)
        html_text = read_fixture("zohor_page.html")
        with mock.patch("notifier.modules.odpad.core.http_get", return_value=html_text.encode("utf-8")):
            tables = odpad.download_zohor_tables("https://example.invalid/zohor", cal)
        self.assertEqual(list(tables), ["2026|zohor"])
        self.assertIn("2026-04-07,PKV", tables["2026|zohor"]["csv"])

    def test_raises_without_any_table(self):
        cal = {"zko": {"areas": {"zohor": {}}}}
        with mock.patch("notifier.modules.odpad.core.http_get", return_value=b"<html></html>"):
            with self.assertRaises(RuntimeError):
                odpad.download_zohor_tables("https://example.invalid/zohor", cal)


# -------------------------------------------------------------------- obce

class ObecTests(unittest.TestCase):
    def test_obce_has_both_municipalities(self):
        self.assertEqual(set(odpad.OBCE), {"chorvatsky_grob", "zohor"})
        self.assertEqual(odpad.DEFAULT_OBEC, "chorvatsky_grob")

    def test_obec_of_defaults_to_chorvatsky_grob(self):
        self.assertIs(odpad.obec_of({}), odpad.OBCE["chorvatsky_grob"])

    def test_obec_of_reads_obec_key(self):
        self.assertIs(odpad.obec_of({"obec": "zohor"}), odpad.OBCE["zohor"])

    def test_default_settings_shape(self):
        s = odpad.OBCE["zohor"].default_settings()
        self.assertTrue(s["enabled"])
        self.assertEqual(s["page_check"]["url"], odpad.ZOHOR_URL)
        self.assertTrue(s["sheets"]["enabled"])

    def test_only_zohor_has_a_pdf_pattern(self):
        self.assertIsNone(odpad.OBCE["chorvatsky_grob"].pdf_pattern)
        self.assertIsNotNone(odpad.OBCE["zohor"].pdf_pattern)


class PageUrlOfTests(unittest.TestCase):
    def test_uses_page_check_url_when_set(self):
        settings = {"page_check": {"url": "https://x.invalid/a"}}
        self.assertEqual(odpad.page_url_of(settings), "https://x.invalid/a")

    def test_falls_back_to_obec_default(self):
        self.assertEqual(odpad.page_url_of({"obec": "zohor"}), odpad.ZOHOR_URL)
        self.assertEqual(odpad.page_url_of({}), odpad.PAGE_URL)


class TableTitleAndChangesTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def test_table_title(self):
        self.assertEqual(odpad.table_title(self.cal, "2026|chgrob"), "Chorvatsky Grob 2026")

    def test_table_changes_new_table(self):
        lines = odpad.table_changes(self.cal, "2026|chgrob", None, "irrelevant")
        self.assertEqual(len(lines), 1)
        self.assertIn("nová tabuľka", lines[0])

    def test_table_changes_detects_diffs(self):
        v1 = read_fixture("sheet_chgrob_2026_v1.csv")
        v2 = read_fixture("sheet_chgrob_2026_v2.csv")
        lines = odpad.table_changes(self.cal, "2026|chgrob", v1, v2)
        joined = "\n".join(lines)
        self.assertIn("BIO: 2026-12-17", joined)   # added
        self.assertIn("PAP: 2026-12-08", joined)    # removed
        self.assertIn("akcia 2026-12-15", joined)   # new event
        self.assertIn("zberný dvor 2026-12-05", joined)  # seko hours changed

    def test_table_changes_no_diff(self):
        v1 = read_fixture("sheet_chgrob_2026_v1.csv")
        self.assertEqual(odpad.table_changes(self.cal, "2026|chgrob", v1, v1), [])

    def test_table_changes_uses_the_given_parse_function(self):
        zcal = core.load_json(ZOHOR_MIN_CAL_FILE)
        old_csv = "2026-01-12,M1 M2\n"
        new_csv = "2026-01-12,M1 M2\n2026-01-26,M2\n"
        lines = odpad.table_changes(zcal, "2026|zohor", old_csv, new_csv, odpad.parse_zohor)
        self.assertIn("M2: 2026-01-26", "\n".join(lines))


class RefreshTablesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cal = core.load_json(MIN_CAL_FILE)

    def _ctx(self, sheets_enabled=True, now=None):
        cfg = make_cfg(self.tmp.name, sheets_enabled=sheets_enabled)
        state = {}
        return make_ctx(cfg, state, now or dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), FakeMailer())

    def test_disabled_returns_off(self):
        ctx = self._ctx(sheets_enabled=False)
        self.assertEqual(odpad.refresh_tables(ctx, self.cal), "tables off")

    def test_first_download_stores_cache_and_reports_checked(self):
        ctx = self._ctx()
        csv_v1 = read_fixture("sheet_chgrob_2026_v1.csv")
        page_html = b'<iframe src="https://docs.google.com/spreadsheets/d/e/x/pubhtml?gid=1"></iframe>'

        def fake_get(url, timeout=30):
            return csv_v1.encode("utf-8") if "docs.google.com" in url else page_html

        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_get):
            note = odpad.refresh_tables(ctx, self.cal)
        # the very first download always reports "updated" (table_changes sees a new table),
        # but no mail goes out because there was no previous local copy to compare with.
        self.assertEqual(note, "tables updated")
        self.assertEqual(ctx.mailer.sent, [])
        self.assertTrue(os.path.exists(ctx.settings["sheets"]["cache_file"]))
        self.assertEqual(ctx.state["sheets_checked_at"], ctx.now.isoformat(timespec="seconds"))

    def test_not_due_returns_cached(self):
        ctx = self._ctx()
        ctx.state["sheets_checked_at"] = ctx.now.isoformat(timespec="seconds")
        with mock.patch("notifier.modules.odpad.core.http_get") as http_get:
            note = odpad.refresh_tables(ctx, self.cal)
        self.assertEqual(note, "tables cached")
        http_get.assert_not_called()

    def test_download_failure_emails_admin_once(self):
        ctx = self._ctx()
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=OSError("down")):
            note1 = odpad.refresh_tables(ctx, self.cal)
            note2 = odpad.refresh_tables(ctx, self.cal, force=True)
        self.assertEqual(note1, "tables failed, cached copy used")
        self.assertEqual(note2, "tables failed, cached copy used")
        admin_mails = [m for m in ctx.mailer.sent if m[0] == "admin@example.com"]
        self.assertEqual(len(admin_mails), 1)
        self.assertIn("nepodarilo", admin_mails[0][1])

    def test_recovery_after_failure_emails_admin(self):
        ctx = self._ctx()
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=OSError("down")):
            odpad.refresh_tables(ctx, self.cal, force=True)
        csv_v1 = read_fixture("sheet_chgrob_2026_v1.csv")
        page_html = b'<iframe src="https://docs.google.com/spreadsheets/d/e/x/pubhtml?gid=1"></iframe>'

        def fake_get(url, timeout=30):
            return csv_v1.encode("utf-8") if "docs.google.com" in url else page_html

        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_get):
            note = odpad.refresh_tables(ctx, self.cal, force=True)
        self.assertEqual(note, "tables updated")  # first local copy ever stored
        subjects = [m[1] for m in ctx.mailer.sent if m[0] == "admin@example.com"]
        self.assertTrue(any("opäť dostupné" in s for s in subjects))

    def test_changed_table_emails_admin(self):
        ctx = self._ctx()
        v1 = read_fixture("sheet_chgrob_2026_v1.csv")
        v2 = read_fixture("sheet_chgrob_2026_v2.csv")
        page_html = b'<iframe src="https://docs.google.com/spreadsheets/d/e/x/pubhtml?gid=1"></iframe>'
        with mock.patch("notifier.modules.odpad.core.http_get",
                        side_effect=lambda u, timeout=30: v1.encode() if "docs" in u else page_html):
            odpad.refresh_tables(ctx, self.cal, force=True)
        ctx.mailer.sent.clear()
        with mock.patch("notifier.modules.odpad.core.http_get",
                        side_effect=lambda u, timeout=30: v2.encode() if "docs" in u else page_html):
            note = odpad.refresh_tables(ctx, self.cal, force=True)
        self.assertEqual(note, "tables updated")
        subjects = [m[1] for m in ctx.mailer.sent if m[0] == "admin@example.com"]
        self.assertTrue(any("zmena tabuliek" in s for s in subjects))


# ------------------------------------------------------------------ calendar

class ZkoDatesTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def test_f52_weekly_from_jan1(self):
        dates = odpad.zko_dates(self.cal, 2026, "chgrob", "F52")
        self.assertEqual(dates[0], dt.date(2026, 1, 1))
        self.assertEqual(dates[1], dt.date(2026, 1, 8))

    def test_unknown_year_returns_empty(self):
        self.assertEqual(odpad.zko_dates(self.cal, 2099, "chgrob", "F52"), [])

    def test_moves_apply_holiday_shift(self):
        cal = core.load_json(MIN_CAL_FILE)
        cal["years"]["2026"]["zko_moves"]["chgrob"] = {"2026-01-01": "2026-01-03"}
        dates = odpad.zko_dates(cal, 2026, "chgrob", "F52")
        self.assertEqual(dates[0], dt.date(2026, 1, 3))

    def test_f26_biweekly_parity(self):
        dates = odpad.zko_dates(self.cal, 2026, "chgrob", "F26")
        weeks = {d.isocalendar()[1] % 2 for d in dates}
        self.assertEqual(weeks, {0})  # even parity configured in the fixture

    def test_explicit_zko_dates_list_is_used_as_is(self):
        zcal = core.load_json(ZOHOR_MIN_CAL_FILE)
        dates = odpad.zko_dates(zcal, 2026, "zohor", "M1")
        self.assertEqual(dates, [dt.date(2026, 1, 12), dt.date(2026, 2, 9)])

    def test_explicit_zko_dates_unknown_frequency_is_empty(self):
        zcal = core.load_json(ZOHOR_MIN_CAL_FILE)
        self.assertEqual(odpad.zko_dates(zcal, 2026, "zohor", "M3"), [])


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)
        self.v1 = read_fixture("sheet_chgrob_2026_v1.csv")

    def test_unparseable_table_is_skipped_not_raised(self):
        sched = odpad.Schedule(self.cal, {"bad|key": {"url": "x", "csv": "not,a,table\n"}})
        self.assertEqual(sched.tables, {})

    def test_items_zko_from_table_when_present(self):
        sched = odpad.Schedule(self.cal, {"2026|chgrob": {"url": "x", "csv": self.v1}})
        sub = {"zko": {"area": "chgrob", "frequency": "F52"}}
        dates = [d for d, _ in sched.items(sub, "zko", 2026)]
        self.assertEqual(dates, [dt.date(2026, 12, 3), dt.date(2026, 12, 10),
                                 dt.date(2026, 12, 17), dt.date(2026, 12, 24), dt.date(2026, 12, 31)])

    def test_items_zko_falls_back_to_pdf_rule_without_table(self):
        sched = odpad.Schedule(self.cal, {})
        sub = {"zko": {"area": "chgrob", "frequency": "F52"}}
        dates = [d for d, _ in sched.items(sub, "zko", 2026)]
        self.assertEqual(dates[0], dt.date(2026, 1, 1))

    def test_items_sheet_type_from_table(self):
        sched = odpad.Schedule(self.cal, {"2026|chgrob": {"url": "x", "csv": self.v1}})
        sub = {"zko": {"area": "chgrob", "frequency": "F52"}}
        dates = [d for d, _ in sched.items(sub, "bio", 2026)]
        self.assertEqual(dates, [dt.date(2026, 12, 5)])

    def test_items_akcie_dedups_text(self):
        sched = odpad.Schedule(self.cal, {"2026|chgrob": {"url": "x", "csv": self.v1}})
        sub = {"zko": {"area": "chgrob", "frequency": "F52"}}
        items = sched.items(sub, "akcie", 2026)
        self.assertEqual(items, [(dt.date(2026, 12, 1), "Mikulassky jarmok")])

    def test_items_seko_from_table(self):
        sched = odpad.Schedule(self.cal, {"2026|chgrob": {"url": "x", "csv": self.v1}})
        sub = {"zko": {"area": "chgrob", "frequency": "F52"}}
        items = sched.items(sub, "seko", 2026)
        self.assertEqual(items, [(dt.date(2026, 12, 5), "otváracie hodiny 10 - 14")])

    def test_items_falls_back_to_pdf_dates_dict(self):
        sched = odpad.Schedule(self.cal, {})
        sub = {}
        items = sched.items(sub, "bio", 2026)
        self.assertEqual(items, [(dt.date(2026, 12, 10), "")])

    def test_covered_zko_true_from_pdf_rule(self):
        sched = odpad.Schedule(self.cal, {})
        sub = {"zko": {"area": "chgrob", "frequency": "F52"}}
        self.assertTrue(sched.covered(sub, "zko", 2026))

    def test_covered_false_for_missing_year(self):
        sched = odpad.Schedule(self.cal, {})
        sub = {"zko": {"area": "chgrob", "frequency": "F52"}}
        self.assertFalse(sched.covered(sub, "zko", 2099))

    def test_covered_seko_false_without_table(self):
        sched = odpad.Schedule(self.cal, {})
        self.assertFalse(sched.covered({}, "seko", 2026))

    def test_covered_seko_true_with_table(self):
        sched = odpad.Schedule(self.cal, {"2026|chgrob": {"url": "x", "csv": self.v1}})
        sub = {"zko": {"area": "chgrob"}}
        self.assertTrue(sched.covered(sub, "seko", 2026))

    def test_source_table_vs_pdf(self):
        sched = odpad.Schedule(self.cal, {"2026|chgrob": {"url": "x", "csv": self.v1}})
        self.assertEqual(sched.source(2026), "tabuľka")
        self.assertEqual(sched.source(2099), "PDF")


class ScheduleZohorParseTests(unittest.TestCase):
    """Schedule accepts a parse argument: this covers it with parse_zohor instead of parse_sheet."""

    def setUp(self):
        self.cal = core.load_json(ZOHOR_MIN_CAL_FILE)

    def test_items_zko_from_zohor_table(self):
        csv_text = "2026-01-12,M1 M2\n2026-01-26,M2\n"
        sched = odpad.Schedule(self.cal, {"2026|zohor": {"url": "x", "csv": csv_text}}, odpad.parse_zohor)
        sub = {"zko": {"area": "zohor", "frequency": "M2"}}
        dates = [d for d, _ in sched.items(sub, "zko", 2026)]
        self.assertEqual(dates, [dt.date(2026, 1, 12), dt.date(2026, 1, 26)])

    def test_covered_true_from_table(self):
        sched = odpad.Schedule(self.cal, {"2026|zohor": {"url": "x", "csv": "2026-01-12,M1 M2\n"}},
                               odpad.parse_zohor)
        self.assertTrue(sched.covered({"zko": {"area": "zohor"}}, "zko", 2026))

    def test_falls_back_to_explicit_zko_dates_without_table(self):
        sched = odpad.Schedule(self.cal, {}, odpad.parse_zohor)
        sub = {"zko": {"area": "zohor", "frequency": "M1"}}
        dates = [d for d, _ in sched.items(sub, "zko", 2026)]
        self.assertEqual(dates, [dt.date(2026, 1, 12), dt.date(2026, 2, 9)])


class LoadScheduleTests(unittest.TestCase):
    def test_disabled_sheets_gives_empty_tables(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d, sheets_enabled=False)
            sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
            self.assertEqual(sched.tables, {})

    def test_reads_cache_file_when_enabled(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d, sheets_enabled=True)
            cache_file = cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]["sheets"]["cache_file"]
            core.save_json(cache_file, {"tables": {"2026|chgrob": {
                "url": "x", "csv": read_fixture("sheet_chgrob_2026_v1.csv")}}})
            sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
            self.assertIn(2026, sched.tables)

    def test_zohor_feature_uses_the_zohor_parser(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            fs = cfg["modules"]["odpad"]["features"]["zohor"]
            core.save_json(fs["sheets"]["cache_file"], {"tables": {"2026|zohor": {
                "url": "x", "csv": "2026-01-12,M1 M2\n"}}})
            sched = odpad.load_schedule(fs)
            self.assertIn("zohor", sched.tables.get(2026, {}))


class TypeLabelTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def test_zko_includes_area_and_frequency(self):
        sub = {"zko": {"area": "chgrob", "frequency": "F26"}}
        label = odpad.type_label(self.cal, sub, "zko")
        self.assertIn("Chorvatsky Grob", label)
        self.assertIn("F26", label)

    def test_other_type_with_detail(self):
        label = odpad.type_label(self.cal, {}, "bio", "extra")
        self.assertEqual(label, "BIO: extra")

    def test_other_type_without_detail(self):
        self.assertEqual(odpad.type_label(self.cal, {}, "bio"), "BIO")


# ------------------------------------------------------------------- reminders

class CollectionTimeTests(unittest.TestCase):
    def test_default(self):
        self.assertEqual(odpad.collection_time({}), dt.time(5, 0))

    def test_custom(self):
        self.assertEqual(odpad.collection_time({"collection_at": "06:30"}), dt.time(6, 30))

    def test_invalid_raises(self):
        with self.assertRaises(ValueError):
            odpad.collection_time({"collection_at": "not-a-time"})


class CollectionDeadlineTests(unittest.TestCase):
    def test_combines_date_and_time(self):
        d = dt.date(2026, 12, 10)
        deadline = odpad.collection_deadline({"collection_at": "06:30"}, d, TZ)
        self.assertEqual(deadline, dt.datetime(2026, 12, 10, 6, 30, tzinfo=TZ))


class SubRemindersTests(unittest.TestCase):
    def test_default_reminders(self):
        sub = {"reminders": [{"days_before": 1, "at": "18:00"}]}
        self.assertEqual(odpad.sub_reminders(sub, "bio"), [{"days_before": 1, "at": "18:00"}])

    def test_per_type_overrides_default(self):
        sub = {"reminders": [{"days_before": 1, "at": "18:00"}],
               "reminders_by_type": {"akcie": [{"days_before": 3, "at": "08:00"}]}}
        self.assertEqual(odpad.sub_reminders(sub, "akcie"), [{"days_before": 3, "at": "08:00"}])
        self.assertEqual(odpad.sub_reminders(sub, "bio"), [{"days_before": 1, "at": "18:00"}])


class ReminderMessageTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def test_single_date_subject_mentions_collection(self):
        items = [{"date": dt.date(2026, 12, 10), "type": "bio", "short": "BIO",
                  "label": "BIO", "recipient": {"email": "a@b.cd", "name": "Ján"}}]
        subject, body = odpad.reminder_message(items, dt.date(2026, 12, 9))
        self.assertIn("Vývoz odpadu", subject)
        self.assertIn("BIO", subject)
        self.assertIn("Ján", body)
        self.assertIn("Nádoby vyložte večer", body)

    def test_multiple_dates_subject_is_generic(self):
        items = [{"date": dt.date(2026, 12, 10), "type": "akcie", "short": "Akcia",
                  "label": "Akcia", "recipient": {"email": "a@b.cd"}},
                 {"date": dt.date(2026, 12, 15), "type": "akcie", "short": "Akcia2",
                  "label": "Akcia2", "recipient": {"email": "a@b.cd"}}]
        subject, body = odpad.reminder_message(items, dt.date(2026, 12, 9))
        self.assertEqual(subject, "Pripomienka vývozu odpadu")

    def test_non_collection_type_has_no_bin_hint(self):
        items = [{"date": dt.date(2026, 12, 10), "type": "akcie", "short": "Akcia",
                  "label": "Akcia", "recipient": {"email": "a@b.cd"}}]
        subject, body = odpad.reminder_message(items, dt.date(2026, 12, 9))
        self.assertIn("Pripomienka", subject)
        self.assertNotIn("Nádoby vyložte", body)

    def test_item_page_url_overrides_the_default_calendar_link(self):
        items = [{"date": dt.date(2026, 12, 10), "type": "zko", "short": "ZKO", "label": "ZKO",
                  "recipient": {"email": "a@b.cd"}, "page_url": "https://zohor.invalid/kalendar"}]
        subject, body = odpad.reminder_message(items, dt.date(2026, 12, 9))
        self.assertIn("https://zohor.invalid/kalendar", body)
        self.assertNotIn(odpad.PAGE_URL, body)


def html_item(date, wtype="plast", short="Plast", label="PKV – plasty", name="Ján",
              area="Čierna Voda", collection_at="05:00", page_url=None):
    item = {"date": date, "type": wtype, "short": short, "label": label,
            "recipient": {"email": "a@b.cd", "name": name}, "area": area,
            "collection_at": collection_at}
    if page_url is not None:
        item["page_url"] = page_url
    return item


class PushMessageTests(unittest.TestCase):
    """push_message() builds the short title/text of the mobile notification."""

    def test_single_date_body_is_just_the_labels(self):
        items = [html_item(dt.date(2026, 12, 10), wtype="bio", short="BIO", label="BIO")]
        title, body = odpad.push_message(items, dt.date(2026, 12, 9))
        self.assertIn("Vývoz odpadu", title)  # same subject as reminder_message()
        self.assertEqual(body, "BIO\nNádoby vyložte večer pred vývozom.")

    def test_more_dates_each_get_a_when_prefixed_line(self):
        items = [html_item(dt.date(2026, 12, 10), wtype="bio", short="BIO", label="BIO"),
                 html_item(dt.date(2026, 12, 13), wtype="plast", short="Plast", label="Plast")]
        title, body = odpad.push_message(items, dt.date(2026, 12, 9))
        lines = body.split("\n")
        self.assertEqual(lines[0], "Zajtra (štvrtok 10.12.2026): BIO")
        self.assertEqual(lines[1], f"{odpad.when_words(dt.date(2026, 12, 13), dt.date(2026, 12, 9)).capitalize()} "
                                   f"({odpad.fmt_date(dt.date(2026, 12, 13))}): Plast")

    def test_collection_type_adds_the_night_before_hint(self):
        items = [html_item(dt.date(2026, 12, 10), wtype="bio", short="BIO", label="BIO")]
        _, body = odpad.push_message(items, dt.date(2026, 12, 9))
        self.assertIn("Nádoby vyložte večer pred vývozom.", body)

    def test_non_collection_type_has_no_night_before_hint(self):
        items = [html_item(dt.date(2026, 12, 10), wtype="akcie", short="Akcia", label="Akcia: textil")]
        _, body = odpad.push_message(items, dt.date(2026, 12, 9))
        self.assertNotIn("Nádoby vyložte", body)
        self.assertEqual(body, "Akcia: textil")


class AreaNameTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def test_known_area_returns_its_name(self):
        area = next(iter(self.cal["zko"]["areas"]))
        self.assertEqual(odpad.area_name(self.cal, {"zko": {"area": area}}),
                         self.cal["zko"]["areas"][area]["name"])

    def test_no_or_unknown_area_returns_empty(self):
        self.assertEqual(odpad.area_name(self.cal, {}), "")
        self.assertEqual(odpad.area_name(self.cal, {"zko": {"area": "nope"}}), "")


class HtmlCardTests(unittest.TestCase):
    def test_card_has_bin_colour_short_name_and_label(self):
        row = odpad.html_card(html_item(dt.date(2026, 12, 11)))
        self.assertIn(odpad.TYPE_COLORS["plast"], row)
        self.assertIn(">Plast<", row)
        self.assertIn("PKV – plasty", row)

    def test_unknown_type_gets_grey_and_text_is_escaped(self):
        row = odpad.html_card(html_item(dt.date(2026, 12, 11), wtype="x", short="<b>", label="a&b"))
        self.assertIn("#6b7280", row)
        self.assertIn("&lt;b&gt;", row)
        self.assertIn("a&amp;b", row)


class HtmlDayTitleTests(unittest.TestCase):
    def test_tomorrow(self):
        self.assertEqual(odpad.html_day_title(dt.date(2026, 12, 11), dt.date(2026, 12, 10)),
                         "Zajtra, piatok 11. 12.")

    def test_today(self):
        self.assertEqual(odpad.html_day_title(dt.date(2026, 12, 11), dt.date(2026, 12, 11)),
                         "Dnes, piatok 11. 12.")


class ReminderHtmlTests(unittest.TestCase):
    TODAY = dt.date(2026, 12, 10)

    def test_single_collection_day(self):
        items = [html_item(dt.date(2026, 12, 11)),
                 html_item(dt.date(2026, 12, 11), wtype="zko", short="Zmesový odpad", label="ZKO")]
        out = odpad.reminder_html(items, self.TODAY, "https://cn.example.com/")
        self.assertTrue(out.startswith("<!DOCTYPE html>"))
        self.assertIn("Zajtra, piatok 11. 12.", out)
        self.assertIn("Vývoz odpadu · Čierna Voda", out)
        self.assertIn("Dobrý deň, Ján,", out)
        self.assertIn("zajtra sa vyváža tento odpad:", out)
        self.assertIn("Zajtra sa vyváža: Plast, Zmesový odpad.", out)  # preheader
        self.assertIn("Vývoz začína zajtra o 05:00.", out)
        self.assertIn('href="https://cn.example.com/"', out)
        self.assertIn(odpad.PAGE_URL, out)
        self.assertLess(out.index(">Plast<"), out.index(">Zmesový odpad<"))  # plast sorts before zko

    def test_collection_time_of_subscription_is_used(self):
        out = odpad.reminder_html([html_item(dt.date(2026, 12, 11), collection_at="06:30")],
                                  self.TODAY)
        self.assertIn("o 06:30.", out)

    def test_without_web_url_there_is_no_settings_link(self):
        out = odpad.reminder_html([html_item(dt.date(2026, 12, 11))], self.TODAY, "")
        self.assertIn("v nastaveniach odberu.", out)
        self.assertNotIn('href="https://cn.', out)

    def test_multiple_dates_have_a_heading_each(self):
        items = [html_item(dt.date(2026, 12, 11)),
                 html_item(dt.date(2026, 12, 14), wtype="bio", short="BIO", label="BIO")]
        out = odpad.reminder_html(items, self.TODAY)
        self.assertIn("Pripomienka vývozu odpadu", out)
        self.assertIn("piatok 11.12.2026 (zajtra)", out)
        self.assertIn("pondelok 14.12.2026 (o 4 dní)", out)
        self.assertIn("pripomíname:", out)

    def test_event_only_has_no_bin_hint_and_no_area(self):
        out = odpad.reminder_html([html_item(dt.date(2026, 12, 11), wtype="akcie", short="Akcia",
                                             label="Akcia: textil", area="")], self.TODAY)
        self.assertNotIn("Nádoby vyložte", out)
        self.assertIn(">Vývoz odpadu<", out)
        self.assertIn("Pripomienka: Akcia.", out)

    def test_name_is_escaped_and_missing_name_is_plain_greeting(self):
        out = odpad.reminder_html([html_item(dt.date(2026, 12, 11), name="<i>x</i>")], self.TODAY)
        self.assertIn("Dobrý deň, &lt;i&gt;x&lt;/i&gt;,", out)
        out = odpad.reminder_html([html_item(dt.date(2026, 12, 11), name="")], self.TODAY)
        self.assertIn("Dobrý deň,<br>", out)

    def test_item_page_url_is_used_for_the_calendar_button(self):
        out = odpad.reminder_html([html_item(dt.date(2026, 12, 11),
                                             page_url="https://zohor.invalid/kalendar")], self.TODAY)
        self.assertIn('href="https://zohor.invalid/kalendar"', out)
        self.assertNotIn(odpad.PAGE_URL, out)


class DueRemindersTests(unittest.TestCase):
    """Covers core.due_reminder via due_reminders(): a reminder goes out at any run
    before the collection time and never at or after it (see the odpad README)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cal = core.load_json(MIN_CAL_FILE)

    def _ctx(self, now, sub):
        cfg = make_cfg(self.tmp.name)
        add_recipient(cfg, "jan@example.com", sub)
        return make_ctx(cfg, {}, now, FakeMailer())

    def test_not_due_before_reminder_time(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}
        ctx = self._ctx(dt.datetime(2026, 12, 9, 17, 5, tzinfo=TZ), sub)
        sched = odpad.load_schedule(ctx.settings)
        self.assertEqual(odpad.due_reminders(ctx, self.cal, sched), {})

    def test_due_after_reminder_time_before_collection(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}
        ctx = self._ctx(dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), sub)
        sched = odpad.load_schedule(ctx.settings)
        result = odpad.due_reminders(ctx, self.cal, sched)
        self.assertIn("jan@example.com", result)
        self.assertEqual(result["jan@example.com"][0]["type"], "bio")
        self.assertEqual(result["jan@example.com"][0]["page_url"], "https://example.invalid/kalendar")

    def test_not_due_at_or_after_collection_time(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}],
               "collection_at": "05:00"}
        ctx = self._ctx(dt.datetime(2026, 12, 10, 5, 0, tzinfo=TZ), sub)
        sched = odpad.load_schedule(ctx.settings)
        self.assertEqual(odpad.due_reminders(ctx, self.cal, sched), {})

    def test_custom_collection_at_extends_window(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}],
               "collection_at": "07:00"}
        ctx = self._ctx(dt.datetime(2026, 12, 10, 6, 30, tzinfo=TZ), sub)
        sched = odpad.load_schedule(ctx.settings)
        self.assertIn("jan@example.com", odpad.due_reminders(ctx, self.cal, sched))

    def test_already_sent_key_is_skipped(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}
        ctx = self._ctx(dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), sub)
        sched = odpad.load_schedule(ctx.settings)
        first = odpad.due_reminders(ctx, self.cal, sched)
        key = first["jan@example.com"][0]["key"]
        ctx.state["sent"][key] = ctx.now.isoformat()
        self.assertEqual(odpad.due_reminders(ctx, self.cal, sched), {})

    def test_calendar_only_subscriber_gets_no_reminder_mail(self):
        """due_reminders() goes over ctx.email_subscribers, not ctx.subscribers."""
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        ctx = self._ctx(dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), sub)
        sched = odpad.load_schedule(ctx.settings)
        self.assertEqual(odpad.due_reminders(ctx, self.cal, sched), {})

    def _push_ctx(self, now, topic="cn-topic1"):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["push"]}
        cfg = make_cfg(self.tmp.name)
        add_recipient(cfg, "jan@example.com", sub)
        cfg["recipients"][0]["push_topic"] = topic
        return make_ctx(cfg, {}, now, FakeMailer())

    def test_push_subscribers_key_ends_with_push_suffix(self):
        ctx = self._push_ctx(dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ))
        sched = odpad.load_schedule(ctx.settings)
        result = odpad.due_reminders(ctx, self.cal, sched, ctx.push_subscribers, "|push", "push_topic")
        self.assertIn("cn-topic1", result)
        self.assertTrue(result["cn-topic1"][0]["key"].endswith("|push"))

    def test_push_result_is_grouped_by_push_topic(self):
        """Two subscribers that share the same secret topic get merged into one group."""
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["push"]}
        cfg = make_cfg(self.tmp.name)
        add_recipient(cfg, "jan@example.com", sub, rid="r1")
        add_recipient(cfg, "eva@example.com", sub, rid="r2")
        cfg["recipients"][0]["push_topic"] = "cn-shared"
        cfg["recipients"][1]["push_topic"] = "cn-shared"
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), FakeMailer())
        sched = odpad.load_schedule(ctx.settings)
        result = odpad.due_reminders(ctx, self.cal, sched, ctx.push_subscribers, "|push", "push_topic")
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result["cn-shared"]), 2)

    def test_push_suffix_keeps_email_and_push_sends_independent(self):
        """The |push suffix means a sent push does not mark the e-mail key (or vice versa) as sent."""
        ctx = self._push_ctx(dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ))
        sched = odpad.load_schedule(ctx.settings)
        push_result = odpad.due_reminders(ctx, self.cal, sched, ctx.push_subscribers, "|push", "push_topic")
        push_key = push_result["cn-topic1"][0]["key"]
        ctx.state["sent"][push_key] = ctx.now.isoformat()
        # the e-mail-style key (same recipient/type/date/idx, no suffix) is unaffected
        email_key = push_key[:-len("|push")]
        self.assertNotIn(email_key, ctx.state["sent"])
        # a second call for push is now skipped (already sent)
        self.assertEqual(odpad.due_reminders(ctx, self.cal, sched, ctx.push_subscribers, "|push", "push_topic"), {})


# --------------------------------------------------------------------- page

class PageFingerprintTests(unittest.TestCase):
    def test_returns_hash_per_pdf_link(self):
        html = b'<a href="/a.pdf">a</a><a href="/b.pdf">b</a>'
        with mock.patch("notifier.modules.odpad.core.http_get",
                        side_effect=lambda u, timeout=30: html if u.endswith("kalendar") else b"x"):
            fp = odpad.page_fingerprint("https://example.invalid/kalendar")
        self.assertEqual(set(fp), {"https://example.invalid/a.pdf", "https://example.invalid/b.pdf"})

    def test_raises_without_pdf_link(self):
        with mock.patch("notifier.modules.odpad.core.http_get", return_value=b"<html></html>"):
            with self.assertRaises(RuntimeError):
                odpad.page_fingerprint("https://example.invalid/kalendar")

    def test_pattern_filters_matching_links_only(self):
        html = b'<a href="/rozpis_2026.pdf">a</a><a href="/other.pdf">b</a>'
        with mock.patch("notifier.modules.odpad.core.http_get",
                        side_effect=lambda u, timeout=30: html if u.endswith("zohor") else b"x"):
            fp = odpad.page_fingerprint("https://example.invalid/zohor", pattern=r"rozpis")
        self.assertEqual(set(fp), {"https://example.invalid/rozpis_2026.pdf"})

    def test_pattern_matching_nothing_raises(self):
        html = b'<a href="/other.pdf">b</a>'
        with mock.patch("notifier.modules.odpad.core.http_get", return_value=html):
            with self.assertRaises(RuntimeError):
                odpad.page_fingerprint("https://example.invalid/zohor", pattern=r"rozpis")


class DescribeChangeTests(unittest.TestCase):
    def test_added_removed_and_changed(self):
        old = {"a": "h1", "b": "h2"}
        new = {"a": "h1x", "c": "h3"}
        lines = odpad.describe_change(old, new)
        joined = "\n".join(lines)
        self.assertIn("nový súbor", joined)
        self.assertIn("c", joined)
        self.assertIn("odstránený", joined)
        self.assertIn("b", joined)
        self.assertIn("zmenený obsah", joined)
        self.assertIn("a", joined)


class ChangeHtmlTests(unittest.TestCase):
    def test_item_text_becomes_a_list_entry_with_the_label_and_the_unquoted_file_name(self):
        changes = ["  + nový súbor:    https://x.sk/files/Harmonogram%202027.pdf"]
        html = odpad.change_html("Zohor", "https://x.sk/kalendar", changes)
        self.assertIn("<li", html)
        self.assertIn("nový súbor", html)
        self.assertIn('href="https://x.sk/files/Harmonogram%202027.pdf"', html)
        self.assertIn("Harmonogram 2027.pdf", html)  # % escapes are unquoted in the link text

    def test_label_strips_the_leading_marker(self):
        changes = ["  - odstránený:    https://x.sk/a.pdf"]
        html = odpad.change_html("Zohor", "https://x.sk/kalendar", changes)
        self.assertIn(">odstránený:", html)
        self.assertNotIn("-odstránený", html)

    def test_no_items_means_no_list(self):
        html = odpad.change_html("Zohor", "https://x.sk/kalendar", [])
        self.assertNotIn("<ul", html)
        self.assertNotIn("<li", html)

    def test_button_links_to_the_calendar_url(self):
        html = odpad.change_html("Zohor", "https://x.sk/kalendar", [])
        self.assertIn('href="https://x.sk/kalendar"', html)
        self.assertIn(">Odpadový kalendár obce<", html)

    def test_escapes_the_obec_title(self):
        html = odpad.change_html("<b>Zohor</b>", "https://x.sk/kalendar", [])
        self.assertIn("&lt;b&gt;Zohor&lt;/b&gt;", html)
        self.assertNotIn("<b>Zohor</b>", html)


class CheckPageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _ctx(self, now=None):
        cfg = make_cfg(self.tmp.name)
        return make_ctx(cfg, {}, now or dt.datetime(2026, 12, 1, tzinfo=TZ), FakeMailer())

    def test_first_check_stores_baseline(self):
        ctx = self._ctx()
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get()):
            self.assertTrue(odpad.check_page(ctx, force=True))
        self.assertIn("page_fingerprint", ctx.state)
        self.assertEqual(ctx.mailer.sent, [])

    def test_not_due_skips_check(self):
        ctx = self._ctx()
        ctx.state["page_checked_at"] = ctx.now.isoformat(timespec="seconds")
        with mock.patch("notifier.modules.odpad.core.http_get") as http_get:
            self.assertTrue(odpad.check_page(ctx))
        http_get.assert_not_called()

    def test_network_failure_below_limit_still_ok(self):
        ctx = self._ctx()
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=OSError("down")):
            self.assertTrue(odpad.check_page(ctx, force=True))
        self.assertEqual(ctx.state["page_fail_count"], 1)

    def test_network_failure_reaching_limit_fails(self):
        ctx = self._ctx()
        ctx.state["page_fail_count"] = odpad.PAGE_FAIL_LIMIT - 1
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=OSError("down")):
            self.assertFalse(odpad.check_page(ctx, force=True))

    def test_changed_pdf_emails_admin_and_subscribers(self):
        cfg = make_cfg(self.tmp.name)
        add_recipient(cfg, "jan@example.com", {"types": ["bio"]})
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 1, tzinfo=TZ), FakeMailer())
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v1")):
            odpad.check_page(ctx, force=True)
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v2")):
            ok = odpad.check_page(ctx, force=True)
        self.assertTrue(ok)
        recipients = {m[0] for m in ctx.mailer.sent}
        self.assertEqual(recipients, {"admin@example.com", "jan@example.com"})

    def test_sends_html_to_the_user_but_the_admin_mail_stays_text(self):
        cfg = make_cfg(self.tmp.name)
        add_recipient(cfg, "jan@example.com", {"types": ["bio"]})
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 1, tzinfo=TZ), FakeMailer())
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v1")):
            odpad.check_page(ctx, force=True)
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v2")):
            odpad.check_page(ctx, force=True)
        by_to = dict(zip((m[0] for m in ctx.mailer.sent), ctx.mailer.html))
        self.assertIsNone(by_to["admin@example.com"])
        self.assertIsNotNone(by_to["jan@example.com"])
        self.assertIn("Odpadový kalendár obce", by_to["jan@example.com"])

    def test_calendar_only_subscriber_gets_no_change_mail(self):
        """check_page() mails only ctx.email_subscribers, not calendar-only subscribers."""
        cfg = make_cfg(self.tmp.name)
        add_recipient(cfg, "jan@example.com", {"types": ["bio"], "channels": ["calendar"]})
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 1, tzinfo=TZ), FakeMailer())
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v1")):
            odpad.check_page(ctx, force=True)
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v2")):
            ok = odpad.check_page(ctx, force=True)
        self.assertTrue(ok)
        recipients = {m[0] for m in ctx.mailer.sent}
        self.assertEqual(recipients, {"admin@example.com"})  # jan is calendar-only: no mail

    def test_admin_mail_subject_names_the_municipality(self):
        ctx = self._ctx()
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v1")):
            odpad.check_page(ctx, force=True)
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v2")):
            odpad.check_page(ctx, force=True)
        subject = next(m[1] for m in ctx.mailer.sent if m[0] == "admin@example.com")
        self.assertIn("Odpad Chorvátsky Grob:", subject)

    def test_mail_failure_keeps_retry_next_run(self):
        cfg = make_cfg(self.tmp.name)
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 1, tzinfo=TZ), FakeMailer())
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v1")):
            odpad.check_page(ctx, force=True)
        ctx.mailer.fail = True
        with mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get(b"v2")):
            ok = odpad.check_page(ctx, force=True)
        self.assertFalse(ok)
        self.assertNotIn("page_checked_at", ctx.state)  # retried next time


class CheckCalendarCoverageTests(unittest.TestCase):
    def test_missing_year_data_emails_admin_once(self):
        cal = {"source_url": "https://example.invalid", "years": {}}
        sched = odpad.Schedule(cal, {})

        class Ctx:
            today = dt.date(2026, 12, 15)
            state = {}
            subscribers = [({"email": "a@b.cd"}, {"types": ["bio"]})]

            def admin_mail(self, subject, body):
                self.sent = getattr(self, "sent", [])
                self.sent.append((subject, body))

        ctx = Ctx()
        odpad.check_calendar_coverage(ctx, cal, sched)
        self.assertEqual(len(ctx.sent), 1)
        self.assertIn("bio", ctx.sent[0][1])
        # calling again with the same missing report does not send a second mail
        odpad.check_calendar_coverage(ctx, cal, sched)
        self.assertEqual(len(ctx.sent), 1)

    def test_no_mail_when_everything_is_covered(self):
        cal = core.load_json(MIN_CAL_FILE)
        sched = odpad.Schedule(cal, {})

        class Ctx:
            today = dt.date(2026, 11, 1)  # +30 days stays in 2026
            state = {}
            subscribers = [({"email": "a@b.cd"}, {"types": ["bio"]})]

            def admin_mail(self, subject, body):
                raise AssertionError("no mail expected")

        odpad.check_calendar_coverage(Ctx(), cal, sched)


class PdfTableMismatchTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def test_no_tables_means_no_mismatch(self):
        sched = odpad.Schedule(self.cal, {})
        self.assertEqual(odpad.pdf_table_mismatches(self.cal, sched), [])

    def test_table_vs_pdf_dates_differ(self):
        sched = odpad.Schedule(self.cal, {"2026|chgrob": {
            "url": "x", "csv": read_fixture("sheet_chgrob_2026_v1.csv")}})
        lines = odpad.pdf_table_mismatches(self.cal, sched)
        joined = "\n".join(lines)
        self.assertIn("BIO", joined)
        self.assertTrue(len(lines) > 0)


class CheckPdfVsTablesTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def _ctx(self):
        class Ctx:
            state = {}
            sent = []

            def admin_mail(self, subject, body):
                self.sent.append((subject, body))
        return Ctx()

    def test_mismatch_emails_admin_once(self):
        ctx = self._ctx()
        sched = odpad.Schedule(self.cal, {"2026|chgrob": {
            "url": "x", "csv": read_fixture("sheet_chgrob_2026_v1.csv")}})
        odpad.check_pdf_vs_tables(ctx, self.cal, sched)
        self.assertEqual(len(ctx.sent), 1)
        odpad.check_pdf_vs_tables(ctx, self.cal, sched)  # same report: no new mail
        self.assertEqual(len(ctx.sent), 1)

    def test_no_mismatch_clears_state(self):
        ctx = self._ctx()
        ctx.state["mismatch_reported"] = "stale"
        sched = odpad.Schedule(self.cal, {})
        odpad.check_pdf_vs_tables(ctx, self.cal, sched)
        self.assertEqual(ctx.sent, [])
        self.assertNotIn("mismatch_reported", ctx.state)


# ------------------------------------------------------------------- missed

class CheckMissedTests(unittest.TestCase):
    """Covers check_missed(): reminders not sent before the collection time are
    reported once to the admin, with the stored SMTP error or NO_RUN_REASON."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cal = core.load_json(MIN_CAL_FILE)

    def _cfg_with_sub(self, email, sub):
        cfg = make_cfg(self.tmp.name)
        add_recipient(cfg, email, sub)
        return cfg

    def test_first_run_reports_nothing(self):
        cfg = self._cfg_with_sub("jan@example.com",
                                  {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {}
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        sched = odpad.load_schedule(ctx.settings)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 0)
        self.assertEqual(mailer.sent, [])
        self.assertIn("last_run_at", ctx.state)

    def test_reminder_sent_in_time_is_not_missed(self):
        cfg = self._cfg_with_sub("jan@example.com",
                                  {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {}
        sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
        # the reminder for 2026-12-10 bio was sent successfully at 04:05
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 9, 23, 5, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)  # establishes last_run_at = 23:05
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 10, 4, 5, tzinfo=TZ), mailer)
        due = odpad.due_reminders(ctx, self.cal, sched)
        key = due["jan@example.com"][0]["key"]
        ctx.state["sent"][key] = ctx.now.isoformat()
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 10, 5, 5, tzinfo=TZ), mailer)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 0)
        self.assertEqual(mailer.sent, [])

    def test_smtp_error_is_reported_with_stored_message(self):
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["ku"], "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {}
        sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
        # ku collection is 2026-12-04; notify at 2026-12-03 18:00; deadline 2026-12-04 05:00
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 3, 17, 5, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)  # first run: last_run_at only

        mailer.fail = True
        for when in [dt.datetime(2026, 12, 3, 18, 5, tzinfo=TZ),
                     dt.datetime(2026, 12, 4, 4, 5, tzinfo=TZ)]:
            ctx = make_ctx(cfg, state, when, mailer)
            due = odpad.due_reminders(ctx, self.cal, sched)
            for email, items in due.items():
                try:
                    mailer.send(email, *odpad.reminder_message(items, ctx.today))
                except Exception as e:
                    for i in items:
                        ctx.state.setdefault("send_errors", {})[i["key"]] = f"odoslanie zlyhalo: {e}"
            odpad.check_missed(ctx, self.cal, sched)

        mailer.fail = False  # SMTP is back up, so the admin report mail itself can go out
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 4, 6, 5, tzinfo=TZ), mailer)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 1)
        self.assertEqual(len(mailer.sent), 1)
        self.assertIn("odoslanie zlyhalo", mailer.sent[0][2])

    def test_server_down_reports_no_run_reason(self):
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {}
        sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
        # plast collection 2026-12-11; the app does not run again until long after the deadline.
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 1)
        self.assertIn(odpad.NO_RUN_REASON, mailer.sent[0][2])

    def test_calendar_only_subscriber_is_never_reported_as_missed(self):
        """check_missed() goes over ctx.email_subscribers, not ctx.subscribers."""
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}],
                                   "channels": ["calendar"]})
        mailer = FakeMailer()
        state = {}
        sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 0)
        self.assertEqual(mailer.sent, [])

    def test_missed_report_mentions_recipient_and_collection_time(self):
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}],
                                   "collection_at": "06:00"})
        mailer = FakeMailer()
        state = {}
        sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)
        body = mailer.sent[0][2]
        self.assertIn("eva@example.com", body)
        self.assertIn("06:00", body)

    def test_push_subscriber_missed_reported_with_mobil_suffix(self):
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}],
                                   "channels": ["push"]})
        cfg["recipients"][0]["push_topic"] = "cn-x"
        mailer = FakeMailer()
        state = {}
        sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)  # first run: last_run_at only
        # plast collection 2026-12-11; the push for it failed and is still unresolved
        due_ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 10, 18, 5, tzinfo=TZ), mailer)
        due = odpad.due_reminders(due_ctx, self.cal, sched, due_ctx.push_subscribers, "|push", "push_topic")
        key = due["cn-x"][0]["key"]
        self.assertTrue(key.endswith("|push"))
        due_ctx.state.setdefault("send_errors", {})[key] = "odoslanie zlyhalo: ntfy 500 Internal Server Error"
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 1)
        body = mailer.sent[0][2]
        self.assertIn("eva@example.com <eva@example.com> (mobil)", body)
        self.assertIn("odoslanie zlyhalo: ntfy 500 Internal Server Error", body)

    def test_push_key_already_sent_is_not_reported(self):
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}],
                                   "channels": ["push"]})
        cfg["recipients"][0]["push_topic"] = "cn-x"
        mailer = FakeMailer()
        state = {}
        sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)
        due_ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 10, 18, 5, tzinfo=TZ), mailer)
        due = odpad.due_reminders(due_ctx, self.cal, sched, due_ctx.push_subscribers, "|push", "push_topic")
        key = due["cn-x"][0]["key"]
        due_ctx.state.setdefault("sent", {})[key] = dt.datetime(2026, 12, 10, 18, 5, tzinfo=TZ).isoformat()
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 0)
        self.assertEqual(mailer.sent, [])

    def test_ctx_without_push_subscribers_still_works(self):
        """getattr(ctx, "push_subscribers", []) must not crash a ctx that lacks the attribute."""
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {}
        sched = odpad.load_schedule(cfg["modules"]["odpad"]["features"]["chorvatsky_grob"])
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        del ctx.push_subscribers
        odpad.check_missed(ctx, self.cal, sched)
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        del ctx.push_subscribers
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 1)
        self.assertIn(odpad.NO_RUN_REASON, mailer.sent[0][2])


class FmtTsTests(unittest.TestCase):
    def test_empty_is_dash(self):
        self.assertEqual(odpad.fmt_ts(""), "–")
        self.assertEqual(odpad.fmt_ts(None), "–")

    def test_formats_iso_timestamp(self):
        self.assertEqual(odpad.fmt_ts("2026-12-10T18:05:00"), "2026-12-10 18:05")


# ------------------------------------------------------------------ features

class FeatureContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _base(self, recipients, state=None):
        cfg = make_cfg(self.tmp.name)
        cfg["recipients"] = recipients
        return core.RunContext(cfg, "odpad", state if state is not None else {}, FakeMailer(),
                               dt.datetime(2026, 12, 1, tzinfo=TZ), set(), False)

    def test_subscribers_filtered_by_allowed_and_presence(self):
        base = self._base([
            {"id": "a", "email": "a@b.cd", "enabled": True,
             "subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}},
            {"id": "b", "email": "b@b.cd", "enabled": True,  # subscribed but not allowed
             "subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"]}}},
             "allowed": {"odpad": []}},
            {"id": "c", "email": "c@b.cd", "enabled": True,  # allowed, but no chorvatsky_grob sub
             "subscriptions": {"odpad": {"zohor": {"types": ["plast"]}}},
             "allowed": {"odpad": ["chorvatsky_grob", "zohor"]}},
        ])
        fctx = odpad.FeatureContext(base, "chorvatsky_grob")
        self.assertEqual([r["email"] for r, _ in fctx.subscribers], ["a@b.cd"])

    def test_email_subscribers_excludes_calendar_only_subscribers(self):
        base = self._base([
            {"id": "a", "email": "a@b.cd", "enabled": True,
             "subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["email"]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}},
            {"id": "b", "email": "b@b.cd", "enabled": True,
             "subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["calendar"]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}},
            {"id": "c", "email": "c@b.cd", "enabled": True,  # no channels key: defaults to e-mail
             "subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}},
        ])
        fctx = odpad.FeatureContext(base, "chorvatsky_grob")
        self.assertEqual([r["email"] for r, _ in fctx.subscribers], ["a@b.cd", "b@b.cd", "c@b.cd"])

    def test_push_subscribers_need_the_push_channel_and_a_topic(self):
        base = self._base([
            {"id": "a", "email": "a@b.cd", "enabled": True, "push_topic": "cn-a",
             "subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["push"]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}},
            {"id": "b", "email": "b@b.cd", "enabled": True,  # push channel but no topic yet
             "subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["push"]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}},
            {"id": "c", "email": "c@b.cd", "enabled": True, "push_topic": "cn-c",  # e-mail channel only
             "subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["email"]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}},
        ])
        fctx = odpad.FeatureContext(base, "chorvatsky_grob")
        self.assertEqual([r["email"] for r, _ in fctx.push_subscribers], ["a@b.cd"])

    def test_settings_and_state_are_the_feature_slice(self):
        base = self._base([])
        fctx = odpad.FeatureContext(base, "zohor")
        self.assertEqual(fctx.settings["obec"], "zohor")
        self.assertIs(fctx.state, base.state["features"]["zohor"])

    def test_admin_mail_rewrites_odpad_subject_with_the_title(self):
        base = self._base([])
        fctx = odpad.FeatureContext(base, "zohor")
        fctx.admin_mail("Odpad: zmena", "body")
        self.assertEqual(base.mailer.sent[0][1], f"[{core.APP_NAME}] Odpad Zohor: zmena")

    def test_admin_mail_leaves_other_subjects_unchanged(self):
        base = self._base([])
        fctx = odpad.FeatureContext(base, "chorvatsky_grob")
        fctx.admin_mail("Iný predmet", "body")
        self.assertEqual(base.mailer.sent[0][1], f"[{core.APP_NAME}] Iný predmet")


class ModuleMigrateTests(unittest.TestCase):
    def test_moves_flat_settings_into_features_chorvatsky_grob(self):
        raw = {"modules": {"odpad": {
            "enabled": True, "collection_at": "06:00",
            "page_check": {"url": "https://old.invalid", "interval_hours": 12},
            "sheets": {"enabled": True, "interval_days": 3},
            "calendar_file": "custom.json",
        }}, "recipients": []}
        odpad.Module().migrate(raw)
        settings = raw["modules"]["odpad"]
        self.assertNotIn("page_check", settings)
        self.assertNotIn("collection_at", settings)
        grob = settings["features"]["chorvatsky_grob"]
        self.assertEqual(grob["page_check"]["url"], "https://old.invalid")
        self.assertEqual(grob["calendar_file"], "custom.json")

    def test_settings_with_features_already_are_left_alone(self):
        raw = {"modules": {"odpad": {"features": {"chorvatsky_grob": {"enabled": False}}}},
               "recipients": []}
        odpad.Module().migrate(raw)
        self.assertEqual(raw["modules"]["odpad"]["features"]["chorvatsky_grob"]["enabled"], False)

    def test_migrates_flat_subscription_and_grants_allowed(self):
        raw = {"recipients": [{"email": "a@b.cd", "subscriptions": {"odpad": {
            "types": ["bio"], "zko": {"area": "chgrob", "frequency": "F26"},
            "reminders": [{"days_before": 1, "at": "18:00"}]}}}]}
        odpad.Module().migrate(raw)
        r = raw["recipients"][0]
        self.assertEqual(r["subscriptions"]["odpad"]["chorvatsky_grob"]["types"], ["bio"])
        self.assertEqual(r["allowed"]["odpad"], ["chorvatsky_grob"])

    def test_migrate_is_idempotent_for_already_migrated_subscription(self):
        raw = {"recipients": [{"email": "a@b.cd", "subscriptions": {"odpad": {
            "chorvatsky_grob": {"types": ["bio"]}}}, "allowed": {"odpad": ["chorvatsky_grob"]}}]}
        odpad.Module().migrate(raw)
        self.assertEqual(raw["recipients"][0]["allowed"]["odpad"], ["chorvatsky_grob"])

    def test_no_modules_or_recipients_keys_is_safe(self):
        odpad.Module().migrate({})  # must not raise


class MigrateStateTests(unittest.TestCase):
    def test_moves_flat_state_into_features_chorvatsky_grob(self):
        state = {"sent": {"a": "b"}, "page_fingerprint": {"x": "y"}, "last_run_at": "2026-12-01T10:00:00"}
        odpad.migrate_state(state)
        self.assertEqual(state, {"features": {"chorvatsky_grob": {
            "sent": {"a": "b"}, "page_fingerprint": {"x": "y"}, "last_run_at": "2026-12-01T10:00:00"}}})

    def test_already_migrated_state_is_left_alone(self):
        state = {"features": {"chorvatsky_grob": {"sent": {}}, "zohor": {"sent": {}}}}
        odpad.migrate_state(state)
        self.assertEqual(set(state["features"]), {"chorvatsky_grob", "zohor"})

    def test_empty_state_stays_empty(self):
        state = {}
        odpad.migrate_state(state)
        self.assertEqual(state, {})


class FeatureSubErrorsTests(unittest.TestCase):
    def setUp(self):
        self.settings = {"calendar_file": MIN_CAL_FILE}

    def test_invalid_sub_type(self):
        self.assertEqual(odpad.feature_sub_errors("not-a-dict", self.settings, "who"),
                         ["who: neplatný odber"])

    def test_unknown_type(self):
        errors = odpad.feature_sub_errors({"types": ["nope"]}, self.settings, "who")
        self.assertTrue(any("neznámy typ" in e for e in errors))

    def test_zko_without_area(self):
        errors = odpad.feature_sub_errors({"types": ["zko"]}, self.settings, "who")
        self.assertTrue(any("oblasť" in e for e in errors))

    def test_zko_without_frequency(self):
        errors = odpad.feature_sub_errors({"types": ["zko"], "zko": {"area": "chgrob"}},
                                          self.settings, "who")
        self.assertTrue(any("frekvenciu" in e for e in errors))

    def test_missing_reminders(self):
        errors = odpad.feature_sub_errors({"types": ["bio"], "reminders": []}, self.settings, "who")
        self.assertTrue(any("pripomienka" in e for e in errors))

    def test_invalid_collection_at(self):
        errors = odpad.feature_sub_errors(
            {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}],
             "collection_at": "nope"}, self.settings, "who")
        self.assertTrue(any("neplatný čas vývozu" in e for e in errors))

    def test_reminder_on_collection_day_at_or_after_collection_time_is_an_error(self):
        errors = odpad.feature_sub_errors(
            {"types": ["bio"], "reminders": [{"days_before": 0, "at": "06:00"}],
             "collection_at": "05:00"}, self.settings, "who")
        self.assertTrue(any("nie je pred" in e and "Zmeňte" in e for e in errors))

    def test_reminder_before_collection_time_is_valid(self):
        errors = odpad.feature_sub_errors(
            {"types": ["bio"], "reminders": [{"days_before": 0, "at": "04:00"}],
             "collection_at": "05:00"}, self.settings, "who")
        self.assertEqual(errors, [])

    def test_channels_empty_list_is_an_error(self):
        """feature_sub_errors() delegates channel validation to core.check_channels()."""
        errors = odpad.feature_sub_errors(
            {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": []},
            self.settings, "who")
        self.assertTrue(any("vyberte aspoň jeden" in e for e in errors))

    def test_channels_unknown_value_is_an_error(self):
        errors = odpad.feature_sub_errors(
            {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["sms"]},
            self.settings, "who")
        self.assertTrue(any("neznámy spôsob upozornenia" in e for e in errors))

    def test_channels_valid_list_has_no_error(self):
        errors = odpad.feature_sub_errors(
            {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}],
             "channels": ["email", "calendar"]}, self.settings, "who")
        self.assertEqual(errors, [])

    def test_missing_channels_key_has_no_error(self):
        errors = odpad.feature_sub_errors(
            {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}, self.settings, "who")
        self.assertEqual(errors, [])

    def test_reminders_by_type_unknown_type(self):
        errors = odpad.feature_sub_errors(
            {"types": [], "reminders_by_type": {"nope": [{"days_before": 1, "at": "18:00"}]}},
            self.settings, "who")
        self.assertTrue(any("reminders_by_type" in e for e in errors))

    def test_valid_subscription_has_no_errors(self):
        errors = odpad.feature_sub_errors(
            {"types": ["zko", "bio"], "zko": {"area": "chgrob", "frequency": "F26"},
             "reminders": [{"days_before": 1, "at": "18:00"}]}, self.settings, "who")
        self.assertEqual(errors, [])

    def test_zohor_subscription_without_zko_has_no_errors(self):
        errors = odpad.feature_sub_errors(
            {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}]},
            {"calendar_file": ZOHOR_MIN_CAL_FILE}, "who")
        self.assertEqual(errors, [])


class RunFeatureTests(unittest.TestCase):
    """run_feature() is what Module.run() calls per municipality; this covers it directly
    (see ModuleRunIntegrationTests for the behaviour through Module.run() itself)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.http_patch = mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get())
        self.http_patch.start()
        self.addCleanup(self.http_patch.stop)

    def test_sends_due_reminder_and_returns_ok(self):
        cfg = make_cfg(self.tmp.name, sheets_enabled=False)
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), mailer)
        ok, notes = odpad.run_feature(ctx)
        self.assertTrue(ok)
        self.assertIn("1 reminder mail(s)", notes)
        self.assertEqual(mailer.sent[0][0], "jan@example.com")

    def test_sends_due_reminder_records_an_ok_email_entry_in_the_history(self):
        cfg = make_cfg(self.tmp.name, sheets_enabled=False)
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}]})
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), FakeMailer())
        odpad.run_feature(ctx)
        entries = [e for e in ctx.history if e["channel"] == "email"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["to"], "jan@example.com")
        self.assertTrue(entries[0]["ok"])

    def test_a_failing_reminder_mail_records_a_failed_email_entry(self):
        cfg = make_cfg(self.tmp.name, sheets_enabled=False)
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        mailer.fail = True
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), mailer)
        ok, notes = odpad.run_feature(ctx)
        self.assertFalse(ok)
        entries = [e for e in ctx.history if e["channel"] == "email"]
        self.assertEqual(len(entries), 1)
        self.assertFalse(entries[0]["ok"])
        self.assertIn("SMTP 421 service not available", entries[0]["error"])

    def _push_ctx(self, topic="cn-topic1", now=None):
        cfg = make_cfg(self.tmp.name, sheets_enabled=False)
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}],
                                                "channels": ["push"]})
        cfg["recipients"][0]["push_topic"] = topic
        ctx = make_ctx(cfg, {}, now or dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), FakeMailer())
        ctx.pusher = FakePusher()
        return ctx

    def test_sends_due_push_and_counts_note(self):
        ctx = self._push_ctx()
        ok, notes = odpad.run_feature(ctx)
        self.assertTrue(ok)
        self.assertIn("1 push(es)", notes)
        self.assertEqual(ctx.pusher.sent[0][0], "cn-topic1")

    def test_sends_due_push_records_an_ok_push_entry_in_the_history(self):
        ctx = self._push_ctx()
        odpad.run_feature(ctx)
        entries = [e for e in ctx.history if e["channel"] == "push"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["to"], "jan@example.com")
        self.assertTrue(entries[0]["ok"])

    def test_push_failure_records_a_failed_push_entry_in_the_history(self):
        ctx = self._push_ctx()
        ctx.pusher.fail = True
        odpad.run_feature(ctx)
        entries = [e for e in ctx.history if e["channel"] == "push"]
        self.assertEqual(len(entries), 1)
        self.assertFalse(entries[0]["ok"])
        self.assertIn("ntfy 500 Internal Server Error", entries[0]["error"])

    def test_sent_push_key_is_stored_with_push_suffix(self):
        ctx = self._push_ctx()
        odpad.run_feature(ctx)
        self.assertTrue(any(k.endswith("|push") for k in ctx.state["sent"]))

    def test_push_failure_sets_ok_false_and_logs(self):
        ctx = self._push_ctx()
        ctx.pusher.fail = True
        with self.assertLogs(odpad.log, level="ERROR") as cm:
            ok, notes = odpad.run_feature(ctx)
        self.assertFalse(ok)
        self.assertIn("0 push(es)", notes)
        self.assertTrue(any("push to" in m for m in cm.output))

    def test_no_push_note_without_push_subscribers(self):
        """The "N push(es)" note is added only when the municipality has push subscribers."""
        cfg = make_cfg(self.tmp.name, sheets_enabled=False)
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}]})
        ctx = make_ctx(cfg, {}, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), FakeMailer())
        ctx.pusher = FakePusher()
        ok, notes = odpad.run_feature(ctx)
        self.assertFalse(any("push(es)" in n for n in notes))

    def test_push_failure_stores_send_errors_with_push_suffix(self):
        ctx = self._push_ctx()
        ctx.pusher.fail = True
        odpad.run_feature(ctx)
        self.assertTrue(any(k.endswith("|push") for k in ctx.state["send_errors"]))

    def test_first_push_failure_sends_one_admin_mail(self):
        ctx = self._push_ctx()
        ctx.pusher.fail = True
        odpad.run_feature(ctx)
        self.assertEqual(len(ctx.mailer.sent), 1)
        to, subject, body = ctx.mailer.sent[0]
        self.assertEqual(to, ctx.admin_email)
        self.assertEqual(subject, f"[{core.APP_NAME}] Odpad Chorvátsky Grob: notifikácia do mobilu zlyhala")
        self.assertIn("jan@example.com", body)

    def test_repeated_push_failure_for_same_reminder_sends_no_new_admin_mail(self):
        ctx = self._push_ctx()
        ctx.pusher.fail = True
        odpad.run_feature(ctx)  # first failure: one admin mail
        self.assertEqual(len(ctx.mailer.sent), 1)
        odpad.run_feature(ctx)  # same reminder still failing: no second admin mail
        self.assertEqual(len(ctx.mailer.sent), 1)

    def test_successful_push_removes_send_errors_key(self):
        ctx = self._push_ctx()
        ctx.pusher.fail = True
        odpad.run_feature(ctx)
        key = next(k for k in ctx.state["send_errors"] if k.endswith("|push"))
        ctx.pusher.fail = False
        odpad.run_feature(ctx)
        self.assertNotIn(key, ctx.state["send_errors"])

    def test_admin_mail_failure_for_push_adds_note_and_logs(self):
        ctx = self._push_ctx()
        ctx.pusher.fail = True
        ctx.mailer.fail = True  # the admin mail itself (sent through the same mailer) also fails
        with self.assertLogs(odpad.log, level="ERROR") as cm:
            ok, notes = odpad.run_feature(ctx)
        self.assertIn("push-failure mail failed", notes)
        self.assertTrue(any("push-failure mail failed" in m for m in cm.output))


class FeatureUpcomingTests(unittest.TestCase):
    def test_lists_future_dates_within_range(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            settings = cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]
            sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}
            rows = odpad.feature_upcoming(settings, sub, dt.date(2026, 12, 1), 60)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], dt.date(2026, 12, 10))
            self.assertIn("Chorvátsky Grob", rows[0][1])

    def test_empty_without_types(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            settings = cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]
            self.assertEqual(odpad.feature_upcoming(settings, {"types": []}, dt.date(2026, 12, 1), 60), [])

    def test_empty_when_subscription_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            settings = cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]
            sub = {"types": ["zko"]}  # no area: invalid
            self.assertEqual(odpad.feature_upcoming(settings, sub, dt.date(2026, 12, 1), 60), [])


class FeatureFormHtmlParseTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def test_form_html_lists_types_and_default_collection_at(self):
        html = odpad.feature_form_html(self.cal, None, "m_odpad_chorvatsky_grob_")
        self.assertIn("m_odpad_chorvatsky_grob_type_bio", html)
        self.assertIn('value="05:00"', html)

    def test_form_html_shows_channel_checkboxes_email_checked_by_default(self):
        html = odpad.feature_form_html(self.cal, None, "m_odpad_chorvatsky_grob_")
        self.assertIn('name="m_odpad_chorvatsky_grob_ch_email"', html)
        self.assertIn('name="m_odpad_chorvatsky_grob_ch_calendar"', html)
        email_box = re.search(r'<label><input type="checkbox" name="m_odpad_chorvatsky_grob_ch_email"[^>]*>',
                              html).group()
        calendar_box = re.search(
            r'<label><input type="checkbox" name="m_odpad_chorvatsky_grob_ch_calendar"[^>]*>', html).group()
        self.assertIn("checked", email_box)  # a new subscription defaults to e-mail only
        self.assertNotIn("checked", calendar_box)

    def test_form_html_shows_the_calendar_channel_checked_when_subscribed(self):
        sub = {"types": ["bio"], "channels": ["calendar"]}
        html = odpad.feature_form_html(self.cal, sub, "m_odpad_chorvatsky_grob_")
        calendar_box = re.search(
            r'<label><input type="checkbox" name="m_odpad_chorvatsky_grob_ch_calendar"[^>]*>', html).group()
        email_box = re.search(r'<label><input type="checkbox" name="m_odpad_chorvatsky_grob_ch_email"[^>]*>',
                              html).group()
        self.assertIn("checked", calendar_box)
        self.assertNotIn("checked", email_box)

    def test_form_parse_no_type_checked_returns_none(self):
        self.assertIsNone(odpad.feature_form_parse(self.cal, {}, None, "m_odpad_chorvatsky_grob_"))

    def test_form_parse_stores_the_checked_channels(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_bio": "on", f"{prefix}ch_calendar": "on"}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["channels"], ["calendar"])

    def test_form_parse_stores_both_channels_in_core_channels_order(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_bio": "on", f"{prefix}ch_email": "on", f"{prefix}ch_calendar": "on"}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["channels"], ["email", "calendar"])

    def test_form_html_shows_the_invite_channel_checkbox(self):
        html = odpad.feature_form_html(self.cal, None, "m_odpad_chorvatsky_grob_")
        self.assertIn('name="m_odpad_chorvatsky_grob_ch_invite"', html)

    def test_form_parse_stores_the_invite_channel(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_bio": "on", f"{prefix}ch_invite": "on"}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["channels"], ["invite"])

    def test_form_parse_stores_all_three_channels_in_core_channels_order(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_bio": "on", f"{prefix}ch_email": "on", f"{prefix}ch_invite": "on",
                f"{prefix}ch_calendar": "on"}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["channels"], ["email", "invite", "calendar"])

    def test_form_parse_no_channel_checked_gives_empty_list(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_bio": "on"}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["channels"], [])

    def test_form_parse_builds_subscription(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_bio": "on", f"{prefix}zko_area": "", f"{prefix}rem_days_0": "1",
                f"{prefix}rem_at_0": "18:00", f"{prefix}collection_at": "06:30"}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["types"], ["bio"])
        self.assertNotIn("zko", sub)
        self.assertEqual(sub["reminders"], [{"days_before": 1, "at": "18:00"}])
        self.assertEqual(sub["collection_at"], "06:30")

    def test_form_parse_defaults_collection_at_when_blank(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_bio": "on", f"{prefix}collection_at": ""}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["collection_at"], odpad.DEFAULT_COLLECTION_AT)

    def test_form_parse_keeps_invalid_collection_at_for_validation(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_bio": "on", f"{prefix}collection_at": "nope"}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["collection_at"], "nope")

    def test_form_parse_with_zko_area_and_frequency(self):
        prefix = "m_odpad_chorvatsky_grob_"
        form = {f"{prefix}type_zko": "on", f"{prefix}zko_area": "chgrob",
                f"{prefix}zko_frequency": "F26", f"{prefix}collection_at": "05:00"}
        sub = odpad.feature_form_parse(self.cal, form, None, prefix)
        self.assertEqual(sub["zko"], {"area": "chgrob", "frequency": "F26"})

    def test_single_area_calendar_hides_the_area_field(self):
        zcal = core.load_json(ZOHOR_MIN_CAL_FILE)
        html = odpad.feature_form_html(zcal, None, "m_odpad_zohor_")
        self.assertIn('type="hidden" name="m_odpad_zohor_zko_area" value="zohor"', html)


class FeatureSettingsHtmlParseTests(unittest.TestCase):
    def test_round_trip(self):
        settings = {"page_check": {"interval_hours": 24}, "sheets": {"enabled": True, "interval_days": 7}}
        html = odpad.feature_settings_html(settings, {}, "m_odpad_chorvatsky_grob_")
        self.assertIn("m_odpad_chorvatsky_grob_pdf_interval_hours", html)
        form = {"m_odpad_chorvatsky_grob_pdf_interval_hours": "12",
                "m_odpad_chorvatsky_grob_sheets_enabled": "on",
                "m_odpad_chorvatsky_grob_sheets_interval_days": "3"}
        errors = []
        odpad.feature_settings_parse(form, settings, "m_odpad_chorvatsky_grob_", "Chorvátsky Grob", errors)
        self.assertEqual(errors, [])
        self.assertEqual(settings["page_check"]["interval_hours"], 12)
        self.assertEqual(settings["sheets"]["interval_days"], 3)
        self.assertFalse(settings["enabled"])  # the "enabled" checkbox was absent from the form

    def test_reports_out_of_range_with_the_given_title(self):
        settings = {}
        errors = []
        odpad.feature_settings_parse({"m_odpad_zohor_pdf_interval_hours": "999"}, settings,
                                     "m_odpad_zohor_", "Zohor", errors)
        self.assertTrue(any("Zohor" in e for e in errors))


class FeatureCalendarEventsTests(unittest.TestCase):
    """feature_calendar_events() builds the ICS events of one municipality subscription.

    - MIN_CAL_FILE (2026): bio -> 2026-12-10, ku -> 2026-12-04, plast -> 2026-12-11,
      papier -> 2026-12-18; the chgrob F52 ZKO weekday (Thursday) falls on 2026-12-10 too.
    """

    def setUp(self):
        self.settings = {"calendar_file": MIN_CAL_FILE, "sheets": {"enabled": False},
                         "page_check": {"url": "https://example.invalid/kalendar"}}
        self.now = dt.datetime(2026, 12, 1, tzinfo=TZ)

    def test_no_events_without_the_calendar_channel(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}  # default: e-mail only
        self.assertEqual(odpad.feature_calendar_events(self.settings, sub, self.now), [])

    def test_no_events_without_types(self):
        sub = {"types": [], "channels": ["calendar"]}
        self.assertEqual(odpad.feature_calendar_events(self.settings, sub, self.now), [])

    def test_no_events_when_the_subscription_has_errors(self):
        sub = {"types": ["zko"], "channels": ["calendar"]}  # zko without an area: invalid
        self.assertEqual(odpad.feature_calendar_events(self.settings, sub, self.now), [])

    def test_one_event_per_reminder_row_and_collection_date(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        events = odpad.feature_calendar_events(self.settings, sub, self.now)
        self.assertEqual(len(events), 1)
        ev = events[0]
        self.assertEqual(ev["uid"], "odpad-chorvatsky_grob-2026-12-10-1-0")
        self.assertEqual(ev["start"], dt.datetime(2026, 12, 9, 18, 0, tzinfo=TZ))
        self.assertEqual(ev["minutes"], 1)
        self.assertEqual(ev["summary"], "Vývoz odpadu zajtra (Chorvátsky Grob): BIO")
        self.assertIn("Vývoz začína o 05:00.", ev["description"])
        self.assertEqual(ev["url"], "https://example.invalid/kalendar")

    def test_two_reminder_rows_give_two_events(self):
        sub = {"types": ["bio"], "channels": ["calendar"],
               "reminders": [{"days_before": 1, "at": "18:00"}, {"days_before": 2, "at": "08:00"}]}
        events = odpad.feature_calendar_events(self.settings, sub, self.now)
        self.assertEqual({e["uid"] for e in events},
                         {"odpad-chorvatsky_grob-2026-12-10-1-0", "odpad-chorvatsky_grob-2026-12-10-2-0"})

    def test_types_with_the_same_date_and_time_share_one_event(self):
        """2026-12-10 is both a chgrob F52 ZKO Thursday and the fixture's bio date."""
        sub = {"types": ["zko", "bio"], "zko": {"area": "chgrob", "frequency": "F52"},
               "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        events = odpad.feature_calendar_events(self.settings, sub, self.now)
        shared = [e for e in events if e["uid"] == "odpad-chorvatsky_grob-2026-12-10-1-0"]
        self.assertEqual(len(shared), 1)
        self.assertIn("BIO", shared[0]["summary"])
        self.assertIn("ZKO", shared[0]["summary"])

    def test_uid_stays_the_same_when_only_the_reminder_time_changes(self):
        sub1 = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        sub2 = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "08:00"}], "channels": ["calendar"]}
        ev1 = odpad.feature_calendar_events(self.settings, sub1, self.now)[0]
        ev2 = odpad.feature_calendar_events(self.settings, sub2, self.now)[0]
        self.assertEqual(ev1["uid"], ev2["uid"])
        self.assertNotEqual(ev1["start"], ev2["start"])  # the calendar application moves the event

    def test_uid_changes_when_the_collection_date_changes(self):
        sub_bio = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        sub_ku = {"types": ["ku"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        ev_bio = odpad.feature_calendar_events(self.settings, sub_bio, self.now)[0]
        ev_ku = odpad.feature_calendar_events(self.settings, sub_ku, self.now)[0]
        self.assertNotEqual(ev_bio["uid"], ev_ku["uid"])

    def test_summary_says_vyvoz_for_a_collection_type(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        ev = odpad.feature_calendar_events(self.settings, sub, self.now)[0]
        self.assertTrue(ev["summary"].startswith("Vývoz odpadu"))

    def test_summary_says_pripomienka_for_a_non_collection_type(self):
        with tempfile.TemporaryDirectory() as d:
            cache_file = os.path.join(d, "cache.json")
            core.save_json(cache_file, {"tables": {"2026|chgrob": {
                "url": "x", "csv": read_fixture("sheet_chgrob_2026_v1.csv")}}})
            settings = dict(self.settings, sheets={"enabled": True, "cache_file": cache_file})
            sub = {"types": ["seko"], "zko": {"area": "chgrob"}, "channels": ["calendar"],
                   "reminders": [{"days_before": 1, "at": "08:00"}]}
            events = odpad.feature_calendar_events(settings, sub, self.now)
        self.assertTrue(events)
        self.assertTrue(all(e["summary"].startswith("Pripomienka") for e in events))

    def test_disabled_obec_is_handled_at_the_module_level_not_here(self):
        # feature_calendar_events() itself has no "enabled" notion: that filter lives in
        # odpad.Module.calendar_events() (see ModuleCalendarEventsTests).
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        self.assertTrue(odpad.feature_calendar_events(self.settings, sub, self.now))

    def test_channel_param_selects_the_invite_channel(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["invite"]}
        self.assertEqual(odpad.feature_calendar_events(self.settings, sub, self.now), [])  # default "calendar"
        events = odpad.feature_calendar_events(self.settings, sub, self.now, channel="invite")
        self.assertEqual(len(events), 1)

    def test_calendar_channel_subscription_gives_no_invite_events(self):
        sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}], "channels": ["calendar"]}
        self.assertEqual(odpad.feature_calendar_events(self.settings, sub, self.now, channel="invite"), [])


class FeatureStatusRowsTests(unittest.TestCase):
    def test_status_rows(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            settings = cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]
            rows = odpad.feature_status_rows(settings, {})
            labels = [label for label, _ in rows]
            self.assertIn("Posledná kontrola PDF", labels)
            self.assertIn("Lokálne tabuľky", labels)


# -------------------------------------------------------------------- module

class ModuleDefaultSettingsTests(unittest.TestCase):
    def test_default_settings_shape(self):
        settings = odpad.Module().default_settings()
        self.assertTrue(settings["enabled"])
        self.assertEqual(set(settings["features"]), {"chorvatsky_grob", "zohor"})
        self.assertIn("page_check", settings["features"]["chorvatsky_grob"])
        self.assertIn("sheets", settings["features"]["zohor"])

    def test_resolve_settings_makes_paths_absolute(self):
        settings = odpad.Module().default_settings()
        odpad.Module().resolve_settings(settings, os.path.join(tempfile.gettempdir(), "data"))
        grob = settings["features"]["chorvatsky_grob"]
        self.assertTrue(os.path.isabs(grob["calendar_file"]))
        self.assertTrue(os.path.isabs(grob["sheets"]["cache_file"]))
        self.assertEqual(grob["page_check"]["url"], odpad.PAGE_URL)
        zohor = settings["features"]["zohor"]
        self.assertTrue(os.path.isabs(zohor["calendar_file"]))
        self.assertEqual(zohor["page_check"]["url"], odpad.ZOHOR_URL)

    def test_resolve_settings_keeps_custom_calendar_file(self):
        settings = odpad.Module().default_settings()
        settings["features"]["chorvatsky_grob"]["calendar_file"] = MIN_CAL_FILE
        odpad.Module().resolve_settings(settings, os.path.join(tempfile.gettempdir(), "data"))
        self.assertEqual(settings["features"]["chorvatsky_grob"]["calendar_file"], MIN_CAL_FILE)

    def test_features_lists_both_obce_with_enabled_flag(self):
        settings = odpad.Module().default_settings()
        settings["features"]["zohor"]["enabled"] = False
        feats = odpad.Module().features(settings)
        self.assertEqual(feats, [("chorvatsky_grob", "Chorvátsky Grob", True),
                                 ("zohor", "Zohor", False)])


class ModuleSubscriptionErrorsTests(unittest.TestCase):
    def setUp(self):
        self.module = odpad.Module()
        self.settings = {"features": {
            "chorvatsky_grob": {"calendar_file": MIN_CAL_FILE},
            "zohor": {"calendar_file": ZOHOR_MIN_CAL_FILE},
        }}

    def test_invalid_sub_type(self):
        self.assertEqual(self.module.subscription_errors("x", self.settings, "who"),
                         ["who: neplatný odber"])

    def test_unknown_obec_is_reported(self):
        errors = self.module.subscription_errors({"nope": {}}, self.settings, "who")
        self.assertTrue(any("neznáma obec" in e for e in errors))

    def test_delegates_to_feature_sub_errors(self):
        errors = self.module.subscription_errors(
            {"chorvatsky_grob": {"types": ["nope"]}}, self.settings, "who")
        self.assertTrue(any("neznámy typ" in e for e in errors))

    def test_valid_multi_obec_subscription_has_no_errors(self):
        sub = {
            "chorvatsky_grob": {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]},
            "zohor": {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}]},
        }
        self.assertEqual(self.module.subscription_errors(sub, self.settings, "who"), [])


class ModuleFormHtmlTests(unittest.TestCase):
    def setUp(self):
        self.module = odpad.Module()
        self.cfg = {"modules": {"odpad": {"features": {
            "chorvatsky_grob": {"calendar_file": MIN_CAL_FILE},
            "zohor": {"calendar_file": ZOHOR_MIN_CAL_FILE},
        }}}}

    def test_no_features_shows_a_hint(self):
        html = self.module.form_html(self.cfg, None, "m_odpad_", features=[])
        self.assertIn("Nemáte povolenú žiadnu obec", html)

    def test_lists_only_the_allowed_feature(self):
        html = self.module.form_html(self.cfg, None, "m_odpad_", features=["chorvatsky_grob"])
        self.assertIn("Chorvátsky Grob", html)
        self.assertNotIn("Zohor", html)
        self.assertIn("m_odpad_chorvatsky_grob_type_bio", html)

    def test_features_none_shows_every_obec(self):
        html = self.module.form_html(self.cfg, None, "m_odpad_")
        self.assertIn("Chorvátsky Grob", html)
        self.assertIn("Zohor", html)


class ModuleFormParseTests(unittest.TestCase):
    def setUp(self):
        self.module = odpad.Module()
        self.cfg = {"modules": {"odpad": {"features": {
            "chorvatsky_grob": {"calendar_file": MIN_CAL_FILE},
            "zohor": {"calendar_file": ZOHOR_MIN_CAL_FILE},
        }}}}

    def test_builds_subscription_for_the_allowed_feature_only(self):
        form = {"m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00"}
        sub = self.module.form_parse(form, None, self.cfg, "m_odpad_", features=["chorvatsky_grob"])
        self.assertEqual(set(sub), {"chorvatsky_grob"})
        self.assertEqual(sub["chorvatsky_grob"]["types"], ["bio"])

    def test_feature_outside_features_param_keeps_its_old_subscription(self):
        old = {"zohor": {"types": ["plast"]}}
        sub = self.module.form_parse({}, old, self.cfg, "m_odpad_", features=["chorvatsky_grob"])
        self.assertEqual(sub, {"zohor": {"types": ["plast"]}})

    def test_no_subscription_at_all_returns_none(self):
        self.assertIsNone(self.module.form_parse({}, None, self.cfg, "m_odpad_",
                                                  features=["chorvatsky_grob"]))


class ModuleSettingsHtmlParseTests(unittest.TestCase):
    def setUp(self):
        self.module = odpad.Module()

    def test_settings_html_lists_both_obce(self):
        settings = odpad.Module().default_settings()
        html = self.module.settings_html(settings, {}, "m_odpad_")
        self.assertIn("m_odpad_chorvatsky_grob_pdf_interval_hours", html)
        self.assertIn("m_odpad_zohor_pdf_interval_hours", html)
        self.assertIn("Chorvátsky Grob", html)
        self.assertIn("Zohor", html)

    def test_settings_parse_round_trip_for_both_obce(self):
        settings = odpad.Module().default_settings()
        form = {"m_odpad_chorvatsky_grob_pdf_interval_hours": "12",
                "m_odpad_chorvatsky_grob_sheets_enabled": "on",
                "m_odpad_chorvatsky_grob_sheets_interval_days": "3",
                "m_odpad_zohor_pdf_interval_hours": "6",
                "m_odpad_zohor_sheets_enabled": "on",
                "m_odpad_zohor_sheets_interval_days": "5"}
        errors = []
        self.module.settings_parse(form, settings, "m_odpad_", errors)
        self.assertEqual(errors, [])
        self.assertEqual(settings["features"]["chorvatsky_grob"]["sheets"]["interval_days"], 3)
        self.assertEqual(settings["features"]["zohor"]["page_check"]["interval_hours"], 6)

    def test_settings_parse_reports_out_of_range_for_one_obec(self):
        settings = odpad.Module().default_settings()
        form = {"m_odpad_chorvatsky_grob_pdf_interval_hours": "999",
                "m_odpad_zohor_pdf_interval_hours": "6", "m_odpad_zohor_sheets_interval_days": "5"}
        errors = []
        self.module.settings_parse(form, settings, "m_odpad_", errors)
        self.assertTrue(any("Chorvátsky Grob" in e for e in errors))

    def test_settings_parse_removes_legacy_collection_at(self):
        settings = odpad.Module().default_settings()
        settings["collection_at"] = "06:00"
        form = {"m_odpad_chorvatsky_grob_pdf_interval_hours": "24",
                "m_odpad_chorvatsky_grob_sheets_interval_days": "7",
                "m_odpad_zohor_pdf_interval_hours": "24",
                "m_odpad_zohor_sheets_interval_days": "7"}
        self.module.settings_parse(form, settings, "m_odpad_", [])
        self.assertNotIn("collection_at", settings)


class ModuleSummaryTests(unittest.TestCase):
    def test_summary_lists_each_subscribed_obec_and_types(self):
        module = odpad.Module()
        sub = {"chorvatsky_grob": {"types": ["bio", "plast"]}, "zohor": {"types": ["zko"]}}
        summary = module.summary(sub)
        self.assertIn("Chorvátsky Grob (bio, plast; e-mail)", summary)
        self.assertIn("Zohor (zko; e-mail)", summary)

    def test_summary_shows_the_calendar_channel(self):
        sub = {"zohor": {"types": ["plast"], "channels": ["email", "calendar"]}}
        self.assertEqual(odpad.Module().summary(sub), "Odpad: Zohor (plast; e-mail, kalendár (odkaz))")

    def test_summary_of_empty_subscription(self):
        self.assertEqual(odpad.Module().summary(None), "Odpad: ")


class ModuleStatusRowsTests(unittest.TestCase):
    def test_status_rows_cover_both_obce(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            rows = odpad.Module().status_rows(cfg, {})
            labels = [label for label, _ in rows]
            self.assertTrue(any(l.startswith("Chorvátsky Grob:") for l in labels))
            self.assertTrue(any(l.startswith("Zohor:") for l in labels))

    def test_status_rows_handle_the_pre_migration_state_shape(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            state = {"page_checked_at": "2026-12-01T10:00:00"}  # old flat state, no "features" key
            rows = odpad.Module().status_rows(cfg, state)
            grob_page = next(text for label, text in rows if label == "Chorvátsky Grob: Posledná kontrola PDF")
            self.assertEqual(grob_page, "2026-12-01 10:00")


class ModuleUpcomingTests(unittest.TestCase):
    def test_upcoming_lists_future_dates_within_range(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"chorvatsky_grob": {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}}
            rows = module.upcoming(cfg, sub, dt.date(2026, 12, 1), 60)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], dt.date(2026, 12, 10))

    def test_upcoming_empty_without_types(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            self.assertEqual(module.upcoming(cfg, {"chorvatsky_grob": {"types": []}},
                                             dt.date(2026, 12, 1), 60), [])

    def test_upcoming_empty_when_subscription_invalid(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"chorvatsky_grob": {"types": ["zko"]}}  # no area: invalid
            self.assertEqual(module.upcoming(cfg, sub, dt.date(2026, 12, 1), 60), [])

    def test_upcoming_respects_the_features_filter(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"chorvatsky_grob": {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}}
            self.assertEqual(module.upcoming(cfg, sub, dt.date(2026, 12, 1), 60, features=["zohor"]), [])
            self.assertEqual(len(module.upcoming(cfg, sub, dt.date(2026, 12, 1), 60,
                                                 features=["chorvatsky_grob"])), 1)

    def test_upcoming_skips_a_disabled_obec(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]["enabled"] = False
            sub = {"chorvatsky_grob": {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}}
            self.assertEqual(module.upcoming(cfg, sub, dt.date(2026, 12, 1), 60), [])


class ModuleCalendarEventsTests(unittest.TestCase):
    def test_calendar_events_for_the_subscribed_obec(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"chorvatsky_grob": {"types": ["bio"], "channels": ["calendar"],
                                       "reminders": [{"days_before": 1, "at": "18:00"}]}}
            events = module.calendar_events(cfg, sub, dt.datetime(2026, 12, 1, tzinfo=TZ))
            self.assertEqual(len(events), 1)

    def test_calendar_events_empty_without_the_calendar_channel(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"chorvatsky_grob": {"types": ["bio"],
                                       "reminders": [{"days_before": 1, "at": "18:00"}]}}
            self.assertEqual(module.calendar_events(cfg, sub, dt.datetime(2026, 12, 1, tzinfo=TZ)), [])

    def test_calendar_events_respects_the_features_filter(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"chorvatsky_grob": {"types": ["bio"], "channels": ["calendar"],
                                       "reminders": [{"days_before": 1, "at": "18:00"}]}}
            now = dt.datetime(2026, 12, 1, tzinfo=TZ)
            self.assertEqual(module.calendar_events(cfg, sub, now, features=["zohor"]), [])
            self.assertEqual(len(module.calendar_events(cfg, sub, now, features=["chorvatsky_grob"])), 1)

    def test_calendar_events_skips_a_disabled_obec(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]["enabled"] = False
            sub = {"chorvatsky_grob": {"types": ["bio"], "channels": ["calendar"],
                                       "reminders": [{"days_before": 1, "at": "18:00"}]}}
            self.assertEqual(module.calendar_events(cfg, sub, dt.datetime(2026, 12, 1, tzinfo=TZ)), [])

    def test_calendar_events_skips_an_obec_not_in_the_subscription(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            self.assertEqual(module.calendar_events(cfg, None, dt.datetime(2026, 12, 1, tzinfo=TZ)), [])

    def test_calendar_events_passes_the_channel_through(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"chorvatsky_grob": {"types": ["bio"], "channels": ["invite"],
                                       "reminders": [{"days_before": 1, "at": "18:00"}]}}
            now = dt.datetime(2026, 12, 1, tzinfo=TZ)
            self.assertEqual(module.calendar_events(cfg, sub, now), [])  # default channel="calendar"
            self.assertEqual(len(module.calendar_events(cfg, sub, now, channel="invite")), 1)


class ModuleRunIntegrationTests(unittest.TestCase):
    """End-to-end tests of Module.run() with tables disabled and a stable PDF page,
    so only the reminder/missed-reminder logic is exercised."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.http_patch = mock.patch("notifier.modules.odpad.core.http_get", side_effect=fake_http_get())
        self.http_patch.start()
        self.addCleanup(self.http_patch.stop)

    def _cfg(self):
        return make_cfg(self.tmp.name, sheets_enabled=False)

    def test_run_sends_due_reminder_and_tracks_state(self):
        cfg = self._cfg()
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {}
        ctx = make_base_ctx(cfg, state, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertTrue(ok)
        self.assertIn("chorvatsky_grob: 1 reminder mail(s)", notes)
        self.assertEqual(len(mailer.sent), 1)
        self.assertEqual(mailer.sent[0][0], "jan@example.com")
        # the reminder goes out as text and HTML
        self.assertTrue(mailer.html[0].startswith("<!DOCTYPE html>"))
        self.assertIn("Nádoby vyložte večer pred vývozom.", mailer.html[0])

    def test_run_reports_send_error_as_not_ok(self):
        cfg = self._cfg()
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        mailer.fail = True
        state = {}
        ctx = make_base_ctx(cfg, state, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertFalse(ok)
        self.assertIn("chorvatsky_grob: 0 reminder mail(s)", notes)
        key = next(iter(state["features"]["chorvatsky_grob"]["send_errors"]))
        self.assertIn("SMTP 421", state["features"]["chorvatsky_grob"]["send_errors"][key])

    def test_run_is_not_ok_when_reminder_was_missed(self):
        cfg = self._cfg()
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {}
        ctx = make_base_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.Module().run(ctx)  # first run: establishes last_run_at
        ctx = make_base_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertFalse(ok)
        self.assertTrue(any("missed reminder" in n for n in notes))

    def test_run_without_subscribers_is_ok_and_notes_every_obec(self):
        cfg = self._cfg()
        mailer = FakeMailer()
        ctx = make_base_ctx(cfg, {}, dt.datetime(2026, 12, 1, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertTrue(ok)
        self.assertEqual(set(notes), {"chorvatsky_grob: no subscribers", "zohor: no subscribers"})

    def test_run_still_runs_the_obec_for_a_calendar_only_subscriber(self):
        """A calendar-only subscriber sends no reminder mail, but still counts as a
        subscriber: Module.run() does not skip the obec as "no subscribers", and the
        obec's tables are still refreshed."""
        cfg = self._cfg()  # sheets disabled, to keep this test independent of network access
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}],
                                                "channels": ["calendar"]})
        mailer = FakeMailer()
        ctx = make_base_ctx(cfg, {}, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertTrue(ok)
        self.assertNotIn("chorvatsky_grob: no subscribers", notes)
        self.assertIn("chorvatsky_grob: tables off", notes)  # refresh_tables() ran (obec was not skipped)
        self.assertEqual(mailer.sent, [])  # no reminder mail for the calendar-only subscriber

    def test_run_skips_a_disabled_obec_without_a_note(self):
        cfg = self._cfg()
        cfg["modules"]["odpad"]["features"]["zohor"]["enabled"] = False
        mailer = FakeMailer()
        ctx = make_base_ctx(cfg, {}, dt.datetime(2026, 12, 1, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertTrue(ok)
        self.assertEqual(notes, ["chorvatsky_grob: no subscribers"])


if __name__ == "__main__":
    unittest.main()


class PlaceAndLabelTests(unittest.TestCase):
    CAL = {"types": {"zko": "Zmesový", "plast": "Plast"}, "short_names": {"zko": "ZKO"},
           "zko": {"areas": {"a1": {"name": "Chorvátsky Grob – pôvodná časť"}, "a2": {"name": "Čierna Voda"}},
                   "frequencies": {"2w": "každé 2 týždne"}}}

    def test_place_of_adds_the_area_when_the_obec_has_more_areas(self):
        settings = {"obec": "chorvatsky_grob"}
        self.assertEqual(odpad.place_of(settings, self.CAL, {"zko": {"area": "a1"}}),
                         ("Chorvátsky Grob – pôvodná časť", odpad.PLACE_COLORS[0]))
        self.assertEqual(odpad.place_of(settings, self.CAL, {"zko": {"area": "a2"}}),
                         ("Chorvátsky Grob · Čierna Voda", odpad.PLACE_COLORS[1]))

    def test_place_of_without_an_area_or_with_one_area_is_the_obec(self):
        self.assertEqual(odpad.place_of({"obec": "chorvatsky_grob"}, self.CAL, {}),
                         ("Chorvátsky Grob", odpad.PLACE_COLORS[0]))
        cal = {"zko": {"areas": {"zohor": {"name": "Zohor"}}}}
        self.assertEqual(odpad.place_of({"obec": "zohor"}, cal, {"zko": {"area": "zohor"}}),
                         ("Zohor", odpad.PLACE_COLORS[3]))

    def test_short_label_uses_the_short_name_frequency_and_detail(self):
        self.assertEqual(odpad.short_label(self.CAL, {"zko": {"frequency": "2w"}}, "zko"), "ZKO · každé 2 týždne")
        self.assertEqual(odpad.short_label(self.CAL, {}, "zko"), "ZKO")
        self.assertEqual(odpad.short_label(self.CAL, {}, "plast", "vrecia"), "Plast: vrecia")


class UpcomingDetailTests(unittest.TestCase):
    SUB = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}

    def test_feature_upcoming_detail_gives_place_colour_and_source(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            settings = cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]
            rows = odpad.feature_upcoming_detail(settings, self.SUB, dt.date(2026, 12, 1), 60)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["date"], dt.date(2026, 12, 10))
        self.assertEqual(row["what"], "BIO")
        self.assertEqual(row["color"], odpad.TYPE_COLORS["bio"])
        self.assertTrue(row["place"].startswith("Chorvátsky Grob"))
        self.assertIn(row["place_color"], odpad.PLACE_COLORS)
        self.assertTrue(row["source"])

    def test_feature_upcoming_detail_is_empty_without_types_or_when_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            settings = cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]
            self.assertEqual(odpad.feature_upcoming_detail(settings, {"types": []}, dt.date(2026, 12, 1), 60), [])
            self.assertEqual(odpad.feature_upcoming_detail(settings, {"types": ["zko"]}, dt.date(2026, 12, 1), 60), [])

    def test_module_upcoming_detail_respects_features_and_disabled_obce(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"chorvatsky_grob": self.SUB, "unknown": self.SUB, "zohor": "bad"}
            self.assertEqual(len(module.upcoming_detail(cfg, sub, dt.date(2026, 12, 1), 60)), 1)
            self.assertEqual(module.upcoming_detail(cfg, sub, dt.date(2026, 12, 1), 60, features=["zohor"]), [])
            cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]["enabled"] = False
            self.assertEqual(module.upcoming_detail(cfg, sub, dt.date(2026, 12, 1), 60), [])


class OdpadTabsTests(unittest.TestCase):
    def test_form_html_has_a_tab_per_obec_and_opens_the_subscribed_one(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"zohor": {"types": ["plast"]}}
            html = module.form_html(cfg, sub, "m_odpad_", ["chorvatsky_grob", "zohor"])
        self.assertIn('id="tab_odpad_obec_chorvatsky_grob"', html)
        self.assertIn('id="tab_odpad_obec_zohor" value="zohor" checked', html)
        self.assertRegex(html, r'for="tab_odpad_obec_zohor" class="tab-l">Zohor <span class="tab-b tab-b-ok"')

    def test_settings_html_keeps_the_tab_from_the_form(self):
        settings = odpad.Module().default_settings()
        html = odpad.Module().settings_html(settings, {"tab_odpad_settings": "zohor"}, "m_odpad_")
        self.assertIn('id="tab_odpad_settings_zohor" value="zohor" checked', html)


# ------------------------------------------------------------- overrides

GROB = "chorvatsky_grob"


def ov(frm, to, types=("zko",), area="", note="", oid="x1"):
    return {"id": oid, "from": frm, "to": to, "types": list(types), "area": area, "note": note}


class OverrideScheduleTests(unittest.TestCase):
    """Schedule.items with the replacement dates (overrides) of the admin."""

    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)
        self.tables = {"2026|chgrob": {"url": "x", "csv": read_fixture("sheet_chgrob_2026_v1.csv")}}
        self.sub = {"zko": {"area": "chgrob", "frequency": "F52"}}

    def sched(self, *overrides):
        return odpad.Schedule(self.cal, self.tables, overrides=list(overrides))

    def test_moves_the_date_and_adds_a_note(self):
        items = self.sched(ov("2026-12-24", "2026-12-23")).items(self.sub, "zko", 2026)
        dates = [d for d, _ in items]
        self.assertIn(dt.date(2026, 12, 23), dates)
        self.assertNotIn(dt.date(2026, 12, 24), dates)
        self.assertEqual(dict(items)[dt.date(2026, 12, 23)], "náhradný termín za štvrtok 24.12.2026")

    def test_keeps_the_detail_of_the_original_date(self):
        sched = odpad.Schedule(self.cal, {}, overrides=[ov("2026-12-10", "2026-12-12", types=("bio",))])
        sched.base_items = lambda sub, wtype, year: [(dt.date(2026, 12, 10), "text")] if year == 2026 else []
        self.assertEqual(sched.items({}, "bio", 2026),
                         [(dt.date(2026, 12, 12), "text; náhradný termín za štvrtok 10.12.2026")])

    def test_without_overrides_items_equal_base_items(self):
        sched = self.sched()
        self.assertEqual(sched.items(self.sub, "zko", 2026), sched.base_items(self.sub, "zko", 2026))

    def test_other_area_is_not_moved(self):
        items = self.sched(ov("2026-12-24", "2026-12-23", area="cvoda")).items(self.sub, "zko", 2026)
        self.assertIn(dt.date(2026, 12, 24), [d for d, _ in items])

    def test_same_area_is_moved(self):
        items = self.sched(ov("2026-12-24", "2026-12-23", area="chgrob")).items(self.sub, "zko", 2026)
        self.assertNotIn(dt.date(2026, 12, 24), [d for d, _ in items])

    def test_subscription_without_area_gets_an_area_override(self):
        o = ov("2026-12-10", "2026-12-09", types=("bio",), area="cvoda")
        sched = odpad.Schedule(self.cal, {}, overrides=[o])
        self.assertEqual(sched.items({}, "bio", 2026), [(dt.date(2026, 12, 9), "náhradný termín za štvrtok 10.12.2026")])

    def test_other_type_is_not_moved(self):
        items = self.sched(ov("2026-12-24", "2026-12-23", types=("plast",))).items(self.sub, "zko", 2026)
        self.assertIn(dt.date(2026, 12, 24), [d for d, _ in items])

    def test_without_types_every_collection_on_the_day_moves(self):
        o = ov("2026-12-10", "2026-12-12", types=())
        sched = odpad.Schedule(self.cal, {}, overrides=[o])
        sched.base_items = lambda sub, wtype, year: [(dt.date(2026, 12, 10), "")] if year == 2026 else []
        for wtype in ("zko", "bio", "plast", "papier"):
            self.assertEqual([d for d, _ in sched.items(self.sub, wtype, 2026)], [dt.date(2026, 12, 12)], wtype)
        self.assertEqual([d for d, _ in sched.items(self.sub, "akcie", 2026)], [dt.date(2026, 12, 10)])

    def test_cancel_removes_the_date(self):
        items = self.sched(ov("2026-12-24", None)).items(self.sub, "zko", 2026)
        dates = [d for d, _ in items]
        self.assertNotIn(dt.date(2026, 12, 24), dates)
        self.assertNotIn(dt.date(2026, 12, 23), dates)

    def test_no_collection_on_the_original_date_adds_nothing(self):
        items = self.sched(ov("2026-12-25", "2026-12-27")).items(self.sub, "zko", 2026)
        self.assertNotIn(dt.date(2026, 12, 27), [d for d, _ in items])

    def test_replacement_on_an_existing_date_gives_no_duplicate(self):
        items = self.sched(ov("2026-12-24", "2026-12-17")).items(self.sub, "zko", 2026)
        self.assertEqual([d for d, _ in items].count(dt.date(2026, 12, 17)), 1)

    def test_replacement_in_the_next_year(self):
        sched = self.sched(ov("2026-12-31", "2027-01-02"))
        self.assertNotIn(dt.date(2026, 12, 31), [d for d, _ in sched.items(self.sub, "zko", 2026)])
        self.assertIn((dt.date(2027, 1, 2), "náhradný termín za štvrtok 31.12.2026"),
                      sched.items(self.sub, "zko", 2027))

    def test_replacement_in_the_previous_year(self):
        sched = self.sched(ov("2027-01-07", "2026-12-30"))
        self.assertIn(dt.date(2026, 12, 30), [d for d, _ in sched.items(self.sub, "zko", 2026)])
        self.assertNotIn(dt.date(2027, 1, 7), [d for d, _ in sched.items(self.sub, "zko", 2027)])

    def test_override_without_a_valid_from_is_ignored(self):
        sched = self.sched({"from": "bad", "to": "2026-12-23", "types": ["zko"], "area": ""})
        self.assertEqual(sched.overrides, [])

    def test_load_schedule_takes_the_overrides_of_the_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, sheets_enabled=False)
            fs = cfg["modules"]["odpad"]["features"][GROB]
            fs["overrides"] = [ov("2026-12-24", "2026-12-23")]
            sched = odpad.load_schedule(fs)
            self.assertEqual(len(sched.overrides), 1)

    def test_upcoming_shows_the_replacement_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_cfg(tmp, sheets_enabled=False)
            fs = cfg["modules"]["odpad"]["features"][GROB]
            fs["overrides"] = [ov("2026-12-24", "2026-12-23")]
            sub = {"types": ["zko"], "zko": {"area": "chgrob", "frequency": "F52"},
                   "reminders": [{"days_before": 1, "at": "18:00"}]}
            rows = odpad.feature_upcoming(fs, sub, dt.date(2026, 12, 20), 7)
            self.assertEqual([d for d, *_ in rows], [dt.date(2026, 12, 23)])
            self.assertIn("náhradný termín za štvrtok 24.12.2026", rows[0][1])


class OverrideValidationTests(unittest.TestCase):
    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def errs(self, **o):
        base = {"from": "2026-12-24", "to": "2026-12-23", "types": ["zko"], "area": "", "note": ""}
        base.update(o)
        return odpad.override_errors(self.cal, base, "t")

    def test_valid_move(self):
        self.assertEqual(self.errs(), [])

    def test_valid_cancel(self):
        self.assertEqual(self.errs(to=None, cancel=True), [])

    def test_missing_from(self):
        self.assertIn("pôvodný dátum", self.errs(**{"from": ""})[0])

    def test_bad_to(self):
        self.assertIn("náhradný dátum nemá tvar", self.errs(to="24.12.2026")[0])

    def test_neither_to_nor_cancel(self):
        self.assertIn("vývoz ruší", self.errs(to="")[0])

    def test_both_to_and_cancel(self):
        self.assertIn("iba zrušenie", self.errs(cancel=True)[0])

    def test_same_dates(self):
        self.assertIn("rovnaký", self.errs(to="2026-12-24")[0])

    def test_no_types_means_all_types(self):
        self.assertEqual(self.errs(types=[]), [])
        self.assertEqual(self.errs(types=None), [])
        self.assertIn("zoznam", self.errs(types="zko")[0])

    def test_unknown_type(self):
        self.assertIn("neznámy druh", self.errs(types=["seko"])[0])

    def test_unknown_area(self):
        self.assertIn("neznáma časť", self.errs(area="mars")[0])

    def test_long_note(self):
        self.assertIn("poznámka", self.errs(note="x" * 201)[0])
        self.assertIn("poznámka", self.errs(note=5)[0])

    def test_override_types_are_collection_types(self):
        self.assertEqual(odpad.override_types(self.cal), ["zko", "bio", "ku", "plast", "papier", "papier_1100l"])

    def test_parse_date(self):
        self.assertEqual(odpad.parse_date(" 2026-12-24 "), dt.date(2026, 12, 24))
        self.assertIsNone(odpad.parse_date(""))
        self.assertIsNone(odpad.parse_date(None))
        self.assertIsNone(odpad.parse_date("x"))

    def test_record_of_a_move_and_a_cancel(self):
        o = {"from": "2026-12-24", "to": "2026-12-23", "types": ["zko"], "note": " oznam "}
        self.assertEqual(odpad.override_record(o, "a"), ov("2026-12-24", "2026-12-23", note="oznam", oid="a"))
        o = {"from": "2026-12-24", "to": "", "cancel": True, "types": ["zko"], "area": "cvoda"}
        self.assertEqual(odpad.override_record(o, "b")["to"], None)
        self.assertEqual(odpad.override_record(o, "b")["area"], "cvoda")

    def test_conflicts(self):
        a = ov("2026-12-24", "2026-12-23", area="chgrob")
        self.assertEqual(odpad.override_conflicts([a, ov("2026-12-24", "2026-12-22", area="cvoda")]), [])
        self.assertEqual(odpad.override_conflicts([a, ov("2026-12-24", "2026-12-22", types=("plast",))]), [])
        self.assertEqual(len(odpad.override_conflicts([a, ov("2026-12-24", "2026-12-22")])), 1)
        self.assertEqual(len(odpad.override_conflicts([a, ov("2026-12-24", "2026-12-22", area="chgrob")])), 1)
        self.assertEqual(len(odpad.override_conflicts([a, ov("2026-12-24", "2026-12-22", types=())])), 1)

    def test_new_ids_differ(self):
        self.assertNotEqual(odpad.new_override_id(), odpad.new_override_id())

    def test_override_applies(self):
        o = ov("2026-12-24", "2026-12-23", area="chgrob")
        self.assertTrue(odpad.override_applies(o, {"zko": {"area": "chgrob"}}, "zko"))
        self.assertTrue(odpad.override_applies(o, {}, "zko"))
        self.assertFalse(odpad.override_applies(o, {"zko": {"area": "cvoda"}}, "zko"))
        self.assertFalse(odpad.override_applies(o, {"zko": {"area": "chgrob"}}, "plast"))
        every = ov("2026-12-24", "2026-12-23", types=())
        self.assertTrue(odpad.override_applies(every, {}, "plast"))
        self.assertTrue(odpad.override_applies(every, {}, "zko"))
        self.assertFalse(odpad.override_applies(every, {}, "seko"))
        self.assertFalse(odpad.override_applies(every, {}, "akcie"))


class OverrideFormTests(unittest.TestCase):
    P = "m_odpad_chorvatsky_grob_"

    def setUp(self):
        self.cal = core.load_json(MIN_CAL_FILE)

    def row(self, i, **v):
        return {f"{self.P}ov{i}_{k}": val for k, val in v.items()}

    def test_obec_calendar_uses_the_module_file_for_raw_settings(self):
        cal = odpad.obec_calendar(GROB, {})
        self.assertIn("cvoda", cal["zko"]["areas"])
        self.assertIs(odpad.obec_calendar(GROB, {"calendar_file": MIN_CAL_FILE}), odpad.load_calendar({"calendar_file": MIN_CAL_FILE}))
        self.assertIs(odpad.obec_calendar(GROB, {"calendar_file": "relative.json"}), cal)

    def test_html_is_a_table_with_closed_rows_and_an_add_button(self):
        settings = {"overrides": [ov("2026-12-24", "2026-12-23", note="oznam")]}
        html = odpad.overrides_html(self.cal, settings, {}, self.P, today=dt.date(2026, 12, 11))
        self.assertIn("Náhradné termíny", html)
        self.assertIn(f'name="{self.P}ov_count" value="1"', html)
        self.assertIn('<details class="ovr"><summary>', html)
        self.assertIn('<span data-label="Pôvodný">št 24. 12. 2026</span>', html)
        self.assertIn('<span data-label="Náhradný">→ st 23. 12. 2026</span>', html)
        self.assertIn('<span data-label="Druh">ZKO</span>', html)
        self.assertIn('<span data-label="Časť obce">Celá obec</span>', html)
        self.assertIn('value="2026-12-23"', html)
        self.assertIn(f'name="{self.P}ov0_t_zko" checked', html)
        self.assertIn(f'name="{self.P}ov0_del"', html)
        self.assertIn('value="x1"', html)
        self.assertIn(f'data-add-row="ovt-{self.P}" data-list="ovl-{self.P}" data-counter="{self.P}ov_count"', html)
        self.assertNotIn("Zatiaľ žiadny", html)

    def test_template_has_an_open_new_row_with_the_index_placeholder(self):
        html = odpad.overrides_html(self.cal, {}, {}, self.P)
        template = html.split(f'<template id="ovt-{self.P}">')[1].split("</template>")[0]
        self.assertIn('<details class="ovr" open>', template)
        self.assertIn("Nový náhradný termín", template)
        self.assertIn(f'name="{self.P}ov__I___from"', template)
        self.assertNotIn(f'{self.P}ov__I___del', template)
        self.assertIn("Zatiaľ žiadny náhradný termín.", html)
        self.assertIn(f'name="{self.P}ov_count" value="0"', html)

    def test_past_override_is_grey(self):
        html = odpad.overrides_html(self.cal, {"overrides": [ov("2026-11-05", "2026-11-06")]}, {},
                                    self.P, today=dt.date(2026, 12, 11))
        self.assertIn('<details class="ovr past">', html)

    def test_failed_save_keeps_new_rows_open_and_drops_empty_ones(self):
        form = {f"{self.P}ov_count": "3", **self.row(0, id="x1", **{"from": "2026-12-24", "to": "2026-12-23", "t_zko": "on"}),
                **self.row(1, **{"from": "2026-12-31", "to": "2026-12-31"}), **self.row(2, **{"from": ""})}
        html = odpad.overrides_html(self.cal, {"overrides": [ov("2026-12-24", "2026-12-23")]}, form, self.P)
        rows = html.split(f'<template id="ovt-{self.P}">')[0]
        self.assertIn(f'name="{self.P}ov_count" value="3"', html)
        self.assertEqual(rows.count("<details"), 2)
        self.assertIn('<details class="ovr"><summary>', rows)  # stored row without a change stays closed
        self.assertIn('<details class="ovr" open><summary><span data-label="Pôvodný">št 31. 12. 2026', rows)
        self.assertNotIn(f'name="{self.P}ov2_from"', rows)

    def test_failed_save_opens_a_changed_stored_row(self):
        form = {f"{self.P}ov_count": "1", **self.row(0, id="x1", **{"from": "2026-12-24", "to": "2026-12-22", "t_zko": "on"})}
        html = odpad.overrides_html(self.cal, {"overrides": [ov("2026-12-24", "2026-12-23")]}, form, self.P)
        self.assertIn('<details class="ovr" open>', html.split("<template")[0])

    def test_summary_texts(self):
        cal = self.cal
        self.assertEqual(odpad.override_summary(cal, ov("2026-12-24", None, types=("bio", "plast"), area="cvoda")),
                         ["št 24. 12. 2026", "zrušené", "BIO, Plast", "Cierna Voda", ""])
        self.assertEqual(odpad.override_summary(cal, {"from": "2026-12-24", "to": "", "cancel": False})[1], "–")
        self.assertEqual(odpad.override_summary(cal, {"from": "2026-12-24", "to": "", "cancel": True})[1], "zrušené")
        self.assertEqual(odpad.override_summary(cal, {})[0], "–")

    def test_short_day(self):
        self.assertEqual(odpad.short_day(dt.date(2026, 12, 27)), "ne 27. 12. 2026")

    def test_html_shows_a_cancel_as_checked(self):
        html = odpad.overrides_html(self.cal, {"overrides": [ov("2026-12-24", None)]}, {}, self.P)
        self.assertIn(f'name="{self.P}ov0_cancel" checked', html)

    def test_html_takes_the_values_of_a_submitted_form(self):
        form = {f"{self.P}ov_count": "2", **self.row(0, **{"from": "2026-12-31", "to": "2026-12-30", "t_plast": "on"})}
        html = odpad.overrides_html(self.cal, {}, form, self.P)
        self.assertIn('value="2026-12-31"', html)
        self.assertIn(f'name="{self.P}ov0_t_plast" checked', html)
        self.assertNotIn(f'name="{self.P}ov0_t_zko" checked', html)

    def test_parse_skips_empty_and_deleted_rows_and_keeps_the_id(self):
        form = {f"{self.P}ov_count": "3",
                **self.row(0, id="keep", **{"from": "2026-12-24", "to": "2026-12-23", "t_zko": "on", "area": "chgrob"}),
                **self.row(1, id="gone", **{"from": "2026-12-31", "to": "2026-12-30", "t_zko": "on", "del": "on"}),
                **self.row(2, **{"from": "", "to": "", "area": "", "note": " "})}
        errors = []
        out = odpad.overrides_parse(self.cal, form, self.P, "Grob", errors)
        self.assertEqual(errors, [])
        self.assertEqual(out, [ov("2026-12-24", "2026-12-23", area="chgrob", oid="keep")])

    def test_parse_gives_a_new_id_and_errors(self):
        form = {f"{self.P}ov_count": "2",
                **self.row(0, **{"from": "2026-12-24", "cancel": "on", "t_zko": "on"}),
                **self.row(1, **{"from": "2026-12-25", "to": "2026-12-25"})}
        errors = []
        out = odpad.overrides_parse(self.cal, form, self.P, "Grob", errors)
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["id"])
        self.assertIsNone(out[0]["to"])
        self.assertEqual(len(errors), 1)
        self.assertIn("Grob: náhradný termín 2026-12-25", errors[0])

    def test_parse_reports_conflicts(self):
        form = {f"{self.P}ov_count": "2",
                **self.row(0, **{"from": "2026-12-24", "to": "2026-12-23", "t_zko": "on"}),
                **self.row(1, **{"from": "2026-12-24", "to": "2026-12-22", "t_zko": "on"})}
        errors = []
        odpad.overrides_parse(self.cal, form, self.P, "Grob", errors)
        self.assertIn("dvakrát", errors[0])

    def base_form(self, **extra):
        return {f"{self.P}pdf_interval_hours": "24", f"{self.P}sheets_interval_days": "7", **extra}

    def test_settings_parse_without_rows_keeps_the_overrides(self):
        settings = {"overrides": [ov("2026-12-24", "2026-12-23")]}
        odpad.feature_settings_parse(self.base_form(), settings, self.P, "Grob", [], self.cal)
        self.assertEqual(len(settings["overrides"]), 1)

    def test_settings_parse_with_rows_replaces_the_overrides(self):
        settings = {"overrides": [ov("2026-12-24", "2026-12-23")]}
        form = self.base_form(**{f"{self.P}ov_count": "1", **self.row(0, id="x1", **{"from": "2026-12-24", "to": "2026-12-23", "t_zko": "on", "del": "on"})})
        odpad.feature_settings_parse(form, settings, self.P, "Grob", [], self.cal)
        self.assertEqual(settings["overrides"], [])

    def test_settings_parse_with_an_error_changes_nothing(self):
        settings = {"overrides": [ov("2026-12-24", "2026-12-23")]}
        form = self.base_form(**{f"{self.P}ov_count": "1", **self.row(0, **{"from": "x", "t_zko": "on"})})
        errors = []
        odpad.feature_settings_parse(form, settings, self.P, "Grob", errors, self.cal)
        self.assertTrue(errors)
        self.assertEqual(len(settings["overrides"]), 1)

    def test_module_settings_html_and_parse_have_the_override_rows(self):
        m = odpad.Module()
        settings = m.default_settings()
        html = m.settings_html(settings, {}, "m_odpad_")
        self.assertIn("m_odpad_zohor_ov_count", html)
        form = {f"m_odpad_{k}_{n}": v for k in odpad.OBCE
                for n, v in (("pdf_interval_hours", "24"), ("sheets_interval_days", "7"), ("ov_count", "1"))}
        form.update({"m_odpad_zohor_ov0_from": "2026-12-24", "m_odpad_zohor_ov0_to": "2026-12-23",
                     "m_odpad_zohor_ov0_t_plast": "on"})
        errors = []
        m.settings_parse(form, settings, "m_odpad_", errors)
        self.assertEqual(errors, [])
        self.assertEqual(settings["features"]["zohor"]["overrides"][0]["types"], ["plast"])
        self.assertEqual(settings["features"][GROB]["overrides"], [])


class OverrideApiTests(unittest.TestCase):
    def setUp(self):
        self.m = odpad.Module()
        self.settings = self.m.default_settings()

    def post(self, **body):
        return self.m.api("POST", ["overrides"], body, self.settings)

    def test_get_lists_all_municipalities(self):
        status, obj, changed = self.m.api("GET", ["overrides"], None, self.settings)
        self.assertEqual(status, "200 OK")
        self.assertEqual(obj, {"overrides": {GROB: [], "zohor": []}})
        self.assertFalse(changed)

    def test_post_adds_an_override(self):
        status, obj, changed = self.post(obec=GROB, **{"from": "2026-12-24", "to": "2026-12-23"},
                                         types=["zko"], area="chgrob", note="oznam")
        self.assertEqual(status, "201 Created")
        self.assertTrue(changed)
        self.assertEqual(obj["override"]["to"], "2026-12-23")
        self.assertEqual(self.settings["features"][GROB]["overrides"], [obj["override"]])

    def test_post_without_types_moves_everything(self):
        _, obj, _ = self.post(obec=GROB, **{"from": "2026-12-24", "to": "2026-12-23"})
        self.assertEqual(obj["override"]["types"], [])

    def test_post_cancel(self):
        _, obj, _ = self.post(obec=GROB, **{"from": "2026-12-24"}, cancel=True, types=["zko"])
        self.assertIsNone(obj["override"]["to"])

    def test_post_errors(self):
        for body, status in (({"obec": "mars"}, "400 Bad Request"),
                             ({"obec": GROB, "from": "x", "to": "2026-12-23", "types": ["zko"]}, "400 Bad Request")):
            with self.assertRaises(core.ApiError) as e:
                self.post(**body)
            self.assertEqual(e.exception.status, status)
        with self.assertRaises(core.ApiError) as e:
            self.m.api("POST", ["overrides"], ["not", "a", "dict"], self.settings)
        self.assertEqual(e.exception.status, "400 Bad Request")

    def test_post_conflict(self):
        self.post(obec=GROB, **{"from": "2026-12-24", "to": "2026-12-23"}, types=["zko"])
        with self.assertRaises(core.ApiError) as e:
            self.post(obec=GROB, **{"from": "2026-12-24", "to": "2026-12-22"}, types=["zko"])
        self.assertEqual(e.exception.status, "409 Conflict")
        self.assertEqual(len(self.settings["features"][GROB]["overrides"]), 1)

    def test_delete(self):
        _, obj, _ = self.post(obec="zohor", **{"from": "2026-12-24", "to": "2026-12-23"}, types=["plast"])
        oid = obj["override"]["id"]
        status, obj, changed = self.m.api("DELETE", ["overrides", oid], None, self.settings)
        self.assertEqual((status, obj, changed), ("200 OK", {"obec": "zohor", "deleted": oid}, True))
        self.assertEqual(self.settings["features"]["zohor"]["overrides"], [])
        with self.assertRaises(core.ApiError) as e:
            self.m.api("DELETE", ["overrides", oid], None, self.settings)
        self.assertEqual(e.exception.status, "404 Not Found")

    def test_unknown_path_and_method(self):
        for method, parts, status in (("GET", [], "404 Not Found"), ("GET", ["x"], "404 Not Found"),
                                      ("GET", ["overrides", "a", "b"], "404 Not Found"),
                                      ("PUT", ["overrides"], "405 Method Not Allowed"),
                                      ("DELETE", ["overrides"], "405 Method Not Allowed")):
            with self.assertRaises(core.ApiError) as e:
                self.m.api(method, parts, None, self.settings)
            self.assertEqual(e.exception.status, status, (method, parts))
