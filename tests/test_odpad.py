"""Unit tests for notifier/modules/odpad/__init__.py (the odpad module).

- Uses a small calendar fixture (tests/fixtures/calendar_data_min.json) instead of the
  real calendar_data.json, so the tests do not depend on real-world holiday dates.
- Uses two Google Sheets CSV fixtures (tests/fixtures/sheet_chgrob_2026_v1/v2.csv) that
  parse_sheet() accepts, built in the municipality's table format.
- No network call and no real SMTP happen: core.http_get and the mailer are mocked.
"""

import datetime as dt
import os
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from notifier import core
from notifier.modules import odpad
from tests._helpers import CALENDAR_FILE, FIXTURES, read_fixture

TZ = ZoneInfo("Europe/Bratislava")
MIN_CAL_FILE = os.path.join(FIXTURES, "calendar_data_min.json")


def make_cfg(tmpdir, sheets_enabled=True, calendar_file=MIN_CAL_FILE):
    """Build a resolved config with one odpad subscriber, using the minimal calendar."""
    raw = {
        "timezone": "Europe/Bratislava",
        "admin_email": "admin@example.com",
        "smtp": {"host": "smtp.invalid", "from": "n@example.com"},
        "kuma": {"push_url": ""},
        "modules": {"odpad": {
            "enabled": True,
            "calendar_file": calendar_file,
            "page_check": {"url": "https://example.invalid/kalendar", "interval_hours": 24},
            "sheets": {"enabled": sheets_enabled, "interval_days": 7},
        }},
        "recipients": [],
    }
    return core.resolve_config(raw, tmpdir)


def add_recipient(cfg, email, sub, enabled=True, rid=None, name=""):
    cfg["recipients"].append({"id": rid or email, "email": email, "name": name,
                              "enabled": enabled, "subscriptions": {"odpad": sub}})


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


def make_ctx(cfg, state, now, mailer, force=(), dry_run=False):
    return core.RunContext(cfg, "odpad", state, mailer, now, set(force), dry_run)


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


class LoadScheduleTests(unittest.TestCase):
    def test_disabled_sheets_gives_empty_tables(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d, sheets_enabled=False)
            sched = odpad.load_schedule(cfg["modules"]["odpad"])
            self.assertEqual(sched.tables, {})

    def test_reads_cache_file_when_enabled(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d, sheets_enabled=True)
            cache_file = cfg["modules"]["odpad"]["sheets"]["cache_file"]
            core.save_json(cache_file, {"tables": {"2026|chgrob": {
                "url": "x", "csv": read_fixture("sheet_chgrob_2026_v1.csv")}}})
            sched = odpad.load_schedule(cfg["modules"]["odpad"])
            self.assertIn(2026, sched.tables)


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


def html_item(date, wtype="plast", short="Plast", label="PKV – plasty", name="Ján",
              area="Čierna Voda", collection_at="05:00"):
    return {"date": date, "type": wtype, "short": short, "label": label,
            "recipient": {"email": "a@b.cd", "name": name}, "area": area,
            "collection_at": collection_at}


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
        return make_ctx(cfg, {"sent": {}}, now, FakeMailer())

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
        self.assertIn("last_run_at", state)

    def test_reminder_sent_in_time_is_not_missed(self):
        cfg = self._cfg_with_sub("jan@example.com",
                                  {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {"sent": {}}
        # the reminder for 2026-12-10 bio was sent successfully at 04:05
        sched = odpad.load_schedule(core.resolve_config(
            {"modules": {"odpad": cfg["modules"]["odpad"]}}, self.tmp.name)["modules"]["odpad"])
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 9, 23, 5, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)  # establishes last_run_at = 23:05
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 10, 4, 5, tzinfo=TZ), mailer)
        due = odpad.due_reminders(ctx, self.cal, sched)
        key = due["jan@example.com"][0]["key"]
        state["sent"][key] = ctx.now.isoformat()
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 10, 5, 5, tzinfo=TZ), mailer)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 0)
        self.assertEqual(mailer.sent, [])

    def test_smtp_error_is_reported_with_stored_message(self):
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["ku"], "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {"sent": {}, "send_errors": {}}
        sched = odpad.load_schedule(cfg["modules"]["odpad"])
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
                        state.setdefault("send_errors", {})[i["key"]] = f"odoslanie zlyhalo: {e}"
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
        state = {"sent": {}, "send_errors": {}}
        sched = odpad.load_schedule(cfg["modules"]["odpad"])
        # plast collection 2026-12-11; the app does not run again until long after the deadline.
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        missed = odpad.check_missed(ctx, self.cal, sched)
        self.assertEqual(missed, 1)
        self.assertIn(odpad.NO_RUN_REASON, mailer.sent[0][2])

    def test_missed_report_mentions_recipient_and_collection_time(self):
        cfg = self._cfg_with_sub("eva@example.com",
                                  {"types": ["plast"], "reminders": [{"days_before": 1, "at": "18:00"}],
                                   "collection_at": "06:00"})
        mailer = FakeMailer()
        state = {"sent": {}, "send_errors": {}}
        sched = odpad.load_schedule(cfg["modules"]["odpad"])
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        odpad.check_missed(ctx, self.cal, sched)
        body = mailer.sent[0][2]
        self.assertIn("eva@example.com", body)
        self.assertIn("06:00", body)


class FmtTsTests(unittest.TestCase):
    def test_empty_is_dash(self):
        self.assertEqual(odpad.fmt_ts(""), "–")
        self.assertEqual(odpad.fmt_ts(None), "–")

    def test_formats_iso_timestamp(self):
        self.assertEqual(odpad.fmt_ts("2026-12-10T18:05:00"), "2026-12-10 18:05")


# -------------------------------------------------------------------- module

class ModuleDefaultSettingsTests(unittest.TestCase):
    def test_default_settings_shape(self):
        settings = odpad.Module().default_settings()
        self.assertTrue(settings["enabled"])
        self.assertIn("page_check", settings)
        self.assertIn("sheets", settings)

    def test_resolve_settings_makes_paths_absolute(self):
        settings = odpad.Module().default_settings()
        odpad.Module().resolve_settings(settings, os.path.join(tempfile.gettempdir(), "data"))
        self.assertTrue(os.path.isabs(settings["calendar_file"]))
        self.assertTrue(os.path.isabs(settings["sheets"]["cache_file"]))
        self.assertEqual(settings["page_check"]["url"], odpad.PAGE_URL)

    def test_resolve_settings_keeps_custom_calendar_file(self):
        settings = odpad.Module().default_settings()
        settings["calendar_file"] = MIN_CAL_FILE
        odpad.Module().resolve_settings(settings, os.path.join(tempfile.gettempdir(), "data"))
        self.assertEqual(settings["calendar_file"], MIN_CAL_FILE)


class ModuleSubscriptionErrorsTests(unittest.TestCase):
    def setUp(self):
        self.module = odpad.Module()
        self.settings = {"calendar_file": MIN_CAL_FILE}

    def test_unknown_type(self):
        errors = self.module.subscription_errors({"types": ["nope"]}, self.settings, "who")
        self.assertTrue(any("neznámy typ" in e for e in errors))

    def test_zko_without_area(self):
        errors = self.module.subscription_errors({"types": ["zko"]}, self.settings, "who")
        self.assertTrue(any("oblasť" in e for e in errors))

    def test_zko_without_frequency(self):
        errors = self.module.subscription_errors(
            {"types": ["zko"], "zko": {"area": "chgrob"}}, self.settings, "who")
        self.assertTrue(any("frekvenciu" in e for e in errors))

    def test_missing_reminders(self):
        errors = self.module.subscription_errors({"types": ["bio"], "reminders": []}, self.settings, "who")
        self.assertTrue(any("pripomienka" in e for e in errors))

    def test_invalid_collection_at(self):
        errors = self.module.subscription_errors(
            {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}],
             "collection_at": "nope"}, self.settings, "who")
        self.assertTrue(any("neplatný čas vývozu" in e for e in errors))

    def test_reminder_on_collection_day_at_or_after_collection_time_is_an_error(self):
        errors = self.module.subscription_errors(
            {"types": ["bio"], "reminders": [{"days_before": 0, "at": "06:00"}],
             "collection_at": "05:00"}, self.settings, "who")
        self.assertTrue(any("nie je pred" in e and "Zmeňte" in e for e in errors))

    def test_reminder_before_collection_time_is_valid(self):
        errors = self.module.subscription_errors(
            {"types": ["bio"], "reminders": [{"days_before": 0, "at": "04:00"}],
             "collection_at": "05:00"}, self.settings, "who")
        self.assertEqual(errors, [])

    def test_reminders_by_type_unknown_type(self):
        errors = self.module.subscription_errors(
            {"types": [], "reminders_by_type": {"nope": [{"days_before": 1, "at": "18:00"}]}},
            self.settings, "who")
        self.assertTrue(any("reminders_by_type" in e for e in errors))

    def test_valid_subscription_has_no_errors(self):
        errors = self.module.subscription_errors(
            {"types": ["zko", "bio"], "zko": {"area": "chgrob", "frequency": "F26"},
             "reminders": [{"days_before": 1, "at": "18:00"}]}, self.settings, "who")
        self.assertEqual(errors, [])


class ModuleFormTests(unittest.TestCase):
    def setUp(self):
        self.module = odpad.Module()
        self.cfg = {"modules": {"odpad": {"calendar_file": MIN_CAL_FILE}}}

    def test_form_html_lists_types_and_default_collection_at(self):
        html = self.module.form_html(self.cfg, None, "m_odpad_")
        self.assertIn("m_odpad_type_bio", html)
        self.assertIn('value="05:00"', html)

    def test_form_parse_no_type_checked_returns_none(self):
        self.assertIsNone(self.module.form_parse({}, None, self.cfg, "m_odpad_"))

    def test_form_parse_builds_subscription(self):
        form = {"m_odpad_type_bio": "on", "m_odpad_zko_area": "", "m_odpad_rem_days_0": "1",
                "m_odpad_rem_at_0": "18:00", "m_odpad_collection_at": "06:30"}
        sub = self.module.form_parse(form, None, self.cfg, "m_odpad_")
        self.assertEqual(sub["types"], ["bio"])
        self.assertNotIn("zko", sub)
        self.assertEqual(sub["reminders"], [{"days_before": 1, "at": "18:00"}])
        self.assertEqual(sub["collection_at"], "06:30")

    def test_form_parse_defaults_collection_at_when_blank(self):
        form = {"m_odpad_type_bio": "on", "m_odpad_collection_at": ""}
        sub = self.module.form_parse(form, None, self.cfg, "m_odpad_")
        self.assertEqual(sub["collection_at"], odpad.DEFAULT_COLLECTION_AT)

    def test_form_parse_keeps_invalid_collection_at_for_validation(self):
        form = {"m_odpad_type_bio": "on", "m_odpad_collection_at": "nope"}
        sub = self.module.form_parse(form, None, self.cfg, "m_odpad_")
        self.assertEqual(sub["collection_at"], "nope")

    def test_form_parse_with_zko_area_and_frequency(self):
        form = {"m_odpad_type_zko": "on", "m_odpad_zko_area": "chgrob",
                "m_odpad_zko_frequency": "F26", "m_odpad_collection_at": "05:00"}
        sub = self.module.form_parse(form, None, self.cfg, "m_odpad_")
        self.assertEqual(sub["zko"], {"area": "chgrob", "frequency": "F26"})

    def test_settings_html_and_parse_round_trip(self):
        settings = {"page_check": {"interval_hours": 24}, "sheets": {"enabled": True, "interval_days": 7}}
        html = self.module.settings_html(settings, {}, "m_odpad_")
        self.assertIn("m_odpad_pdf_interval_hours", html)
        form = {"m_odpad_pdf_interval_hours": "12", "m_odpad_sheets_enabled": "on",
                "m_odpad_sheets_interval_days": "3"}
        errors = []
        self.module.settings_parse(form, settings, "m_odpad_", errors)
        self.assertEqual(errors, [])
        self.assertEqual(settings["page_check"]["interval_hours"], 12)
        self.assertEqual(settings["sheets"]["interval_days"], 3)

    def test_settings_parse_reports_out_of_range(self):
        settings = {}
        errors = []
        self.module.settings_parse({"m_odpad_pdf_interval_hours": "999"}, settings, "m_odpad_", errors)
        self.assertTrue(errors)

    def test_summary(self):
        self.assertEqual(self.module.summary({"types": ["bio", "plast"]}), "Odpad: bio, plast")

    def test_status_rows(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            rows = self.module.status_rows(cfg, {})
            labels = [label for label, _ in rows]
            self.assertIn("Posledná kontrola PDF", labels)
            self.assertIn("Lokálne tabuľky", labels)


class ModuleUpcomingTests(unittest.TestCase):
    def test_upcoming_lists_future_dates_within_range(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}
            rows = module.upcoming(cfg, sub, dt.date(2026, 12, 1), 60)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], dt.date(2026, 12, 10))

    def test_upcoming_empty_without_types(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            self.assertEqual(module.upcoming(cfg, {"types": []}, dt.date(2026, 12, 1), 60), [])

    def test_upcoming_empty_when_subscription_invalid(self):
        module = odpad.Module()
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(d)
            sub = {"types": ["zko"]}  # no area: invalid
            self.assertEqual(module.upcoming(cfg, sub, dt.date(2026, 12, 1), 60), [])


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
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertTrue(ok)
        self.assertIn("1 reminder mail(s)", notes)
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
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 9, 18, 5, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertFalse(ok)
        self.assertIn("0 reminder mail(s)", notes)
        key = next(iter(state["send_errors"]))
        self.assertIn("SMTP 421", state["send_errors"][key])

    def test_run_is_not_ok_when_reminder_was_missed(self):
        cfg = self._cfg()
        add_recipient(cfg, "jan@example.com", {"types": ["bio"],
                                                "reminders": [{"days_before": 1, "at": "18:00"}]})
        mailer = FakeMailer()
        state = {}
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 1, 10, 0, tzinfo=TZ), mailer)
        odpad.Module().run(ctx)  # first run: establishes last_run_at
        ctx = make_ctx(cfg, state, dt.datetime(2026, 12, 20, 9, 0, tzinfo=TZ), mailer)
        ok, notes = odpad.Module().run(ctx)
        self.assertFalse(ok)
        self.assertTrue(any("missed reminder" in n for n in notes))

    def test_run_disabled_module_is_not_called_by_main_but_run_itself_still_works(self):
        # the "enabled" flag is handled by __main__.run(), not by Module.run() itself
        cfg = self._cfg()
        mailer = FakeMailer()
        ok, notes = odpad.Module().run(make_ctx(cfg, {}, dt.datetime(2026, 12, 1, tzinfo=TZ), mailer))
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
