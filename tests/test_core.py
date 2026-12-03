"""Unit tests for notifier/core.py.

- Every public function, and every method of Lock, Mailer, RunContext and Module, has a test.
- No network call and no real SMTP happen: http_get and smtplib are mocked.
- Every file write happens inside a tempfile.TemporaryDirectory.
"""

import datetime as dt
import hashlib
import json
import logging
import os
import tempfile
import email.utils
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from notifier import core
from notifier.modules import odpad
from tests._helpers import base_raw_config, write_config
from tests.test_odpad import add_recipient, make_cfg

TZ = ZoneInfo("Europe/Bratislava")


# --------------------------------------------------------------------- texts

class TextHelpersTests(unittest.TestCase):
    def test_fmt_date(self):
        d = dt.date(2026, 12, 10)  # Thursday
        self.assertEqual(core.fmt_date(d), "štvrtok 10.12.2026")

    def test_when_words_today_tomorrow_day_after(self):
        today = dt.date(2026, 12, 10)
        self.assertEqual(core.when_words(today, today), "dnes")
        self.assertEqual(core.when_words(today + dt.timedelta(days=1), today), "zajtra")
        self.assertEqual(core.when_words(today + dt.timedelta(days=2), today), "pozajtra")

    def test_when_words_other_n(self):
        today = dt.date(2026, 12, 10)
        self.assertEqual(core.when_words(today + dt.timedelta(days=5), today), "o 5 dní")

    def test_valid_email(self):
        self.assertTrue(core.valid_email("a@b.cd"))
        self.assertFalse(core.valid_email("not-an-email"))
        self.assertFalse(core.valid_email(""))
        self.assertFalse(core.valid_email(None))


# --------------------------------------------------------------------- files

class FileHelpersTests(unittest.TestCase):
    def test_load_json(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"a": 1}, f)
            self.assertEqual(core.load_json(path), {"a": 1})

    def test_load_json_or_empty_missing(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(core.load_json_or_empty(os.path.join(d, "missing.json")), {})

    def test_load_json_or_empty_existing(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"b": 2}, f)
            self.assertEqual(core.load_json_or_empty(path), {"b": 2})

    def test_save_json_round_trip_and_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "state.json")
            core.save_json(path, {"z": [1, 2, "á"]})
            self.assertEqual(core.load_json(path), {"z": [1, 2, "á"]})
            # no leftover temp file from the atomic replace
            leftovers = [n for n in os.listdir(os.path.dirname(path)) if n.startswith(".tmp-")]
            self.assertEqual(leftovers, [])

    def test_resolve_absolute_and_relative_and_falsy(self):
        base = os.path.join(tempfile.gettempdir(), "base")
        self.assertEqual(core.resolve(base, ""), "")
        self.assertIsNone(core.resolve(base, None))
        self.assertEqual(core.resolve(base, "sub/file"), os.path.join(base, "sub/file"))
        abspath = os.path.abspath(os.path.join(tempfile.gettempdir(), "abs", "file"))
        self.assertEqual(core.resolve(base, abspath), abspath)


class LockTests(unittest.TestCase):
    def test_lock_is_a_noop_on_windows(self):
        """On Windows core.fcntl is None (see the top of core.py): the lock does nothing."""
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.lock")
            with core.Lock(path) as lock:
                self.assertIsNotNone(lock)
            # no lock file is created because fcntl is None
            self.assertFalse(os.path.exists(path))

    def test_lock_acquires_with_fake_fcntl(self):
        """Simulate a POSIX system to exercise the real flock() path."""
        fake_fcntl = mock.Mock(LOCK_EX=1, LOCK_NB=2)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "x.lock")
            with mock.patch.object(core, "fcntl", fake_fcntl):
                with core.Lock(path, wait=False) as lock:
                    self.assertTrue(os.path.exists(path))
            fake_fcntl.flock.assert_called_once_with(lock.f, 1 | 2)

    def test_lock_wait_true_uses_lock_ex_only(self):
        fake_fcntl = mock.Mock(LOCK_EX=1, LOCK_NB=2)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.lock")
            with mock.patch.object(core, "fcntl", fake_fcntl):
                with core.Lock(path, wait=True) as lock:
                    pass
            fake_fcntl.flock.assert_called_once_with(lock.f, 1 | 0)

    def test_lock_blocking_raises_system_exit(self):
        fake_fcntl = mock.Mock(LOCK_EX=1, LOCK_NB=2)
        fake_fcntl.flock.side_effect = BlockingIOError()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.lock")
            lock = core.Lock(path, wait=False)
            with mock.patch.object(core, "fcntl", fake_fcntl):
                with self.assertRaises(SystemExit):
                    lock.__enter__()
            lock.f.close()  # __enter__ raised, so __exit__ never ran: close it here


# ------------------------------------------------------------------- config

class ConfigTests(unittest.TestCase):
    def test_default_config_has_odpad_module(self):
        cfg = core.default_config()
        self.assertEqual(cfg["admin_email"], "")
        self.assertIn("odpad", cfg["modules"])
        self.assertEqual(cfg["recipients"], [])

    def test_load_config_resolves_paths(self):
        with tempfile.TemporaryDirectory() as d:
            path = write_config(d)
            cfg = core.load_config(path)
            self.assertEqual(cfg["_base_dir"], d)
            self.assertTrue(os.path.isabs(cfg["state_file"]))
            self.assertTrue(os.path.isabs(cfg["smtp"]["password_file"]))

    def test_resolve_config_fills_module_defaults_and_recipient_subscriptions(self):
        raw = {"recipients": [{"email": "a@b.cd"}]}
        cfg = core.resolve_config(raw, os.path.join(tempfile.gettempdir(), "base"))
        self.assertIn("odpad", cfg["modules"])
        feats = cfg["modules"]["odpad"]["features"]
        self.assertTrue(os.path.isabs(feats["chorvatsky_grob"]["calendar_file"]))
        self.assertTrue(os.path.isabs(feats["chorvatsky_grob"]["sheets"]["cache_file"]))
        self.assertIn("zohor", feats)
        self.assertEqual(cfg["recipients"][0]["subscriptions"], {})

    def test_resolve_config_migrates_old_flat_subscription(self):
        raw = {"recipients": [{"email": "a@b.cd", "subscriptions": {"odpad": {
            "types": ["bio"], "reminders": [{"days_before": 1, "at": "18:00"}]}}}]}
        cfg = core.resolve_config(raw, tempfile.gettempdir())
        sub = cfg["recipients"][0]["subscriptions"]["odpad"]
        self.assertIn("chorvatsky_grob", sub)
        self.assertEqual(cfg["recipients"][0]["allowed"]["odpad"], ["chorvatsky_grob"])

    def test_resolve_config_does_not_mutate_input(self):
        raw = {"recipients": []}
        core.resolve_config(raw, "/base")
        self.assertNotIn("_base_dir", raw)

    def test_resolve_config_ntfy_defaults_without_a_section(self):
        cfg = core.resolve_config({"recipients": []}, os.path.join(tempfile.gettempdir(), "base"))
        self.assertEqual(cfg["ntfy"]["server"], "https://ntfy.sh")
        self.assertEqual(cfg["ntfy"]["server"], core.NTFY_SERVER)
        self.assertTrue(os.path.isabs(cfg["ntfy"]["token_file"]))
        self.assertTrue(cfg["ntfy"]["token_file"].endswith("ntfy_token"))

    def test_resolve_config_ntfy_server_trailing_slash_is_stripped(self):
        raw = {"ntfy": {"server": "https://ntfy.example.com/"}, "recipients": []}
        cfg = core.resolve_config(raw, tempfile.gettempdir())
        self.assertEqual(cfg["ntfy"]["server"], "https://ntfy.example.com")

    def test_resolve_config_ntfy_empty_server_falls_back_to_default(self):
        raw = {"ntfy": {"server": ""}, "recipients": []}
        cfg = core.resolve_config(raw, tempfile.gettempdir())
        self.assertEqual(cfg["ntfy"]["server"], core.NTFY_SERVER)

    def test_resolve_config_ntfy_token_file_resolved_to_absolute(self):
        base = os.path.join(tempfile.gettempdir(), "base")
        raw = {"ntfy": {"token_file": "custom_token"}, "recipients": []}
        cfg = core.resolve_config(raw, base)
        self.assertEqual(cfg["ntfy"]["token_file"], os.path.join(base, "custom_token"))

    def test_check_reminders_missing(self):
        errors = []
        core.check_reminders("who", [], errors)
        self.assertEqual(len(errors), 1)
        self.assertIn("who", errors[0])

    def test_check_reminders_valid(self):
        errors = []
        core.check_reminders("who", [{"days_before": 1, "at": "18:00"}], errors)
        self.assertEqual(errors, [])

    def test_check_reminders_invalid_days_before(self):
        errors = []
        core.check_reminders("who", [{"days_before": "x", "at": "18:00"}], errors)
        self.assertEqual(len(errors), 1)

    def test_check_reminders_invalid_time(self):
        errors = []
        core.check_reminders("who", [{"days_before": 1, "at": "not-a-time"}], errors)
        self.assertEqual(len(errors), 1)

    def test_recipient_errors_bad_email(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        errors = core.recipient_errors({"email": "bad", "subscriptions": {}}, cfg)
        self.assertTrue(any("e-mail" in e for e in errors))

    def test_recipient_errors_unknown_module(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        errors = core.recipient_errors(
            {"email": "a@b.cd", "subscriptions": {"nope": {}}}, cfg)
        self.assertTrue(any("neznámy modul" in e for e in errors))

    def test_recipient_errors_delegates_to_module(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        r = cfg["recipients"][0]
        self.assertEqual(core.recipient_errors(r, cfg), [])

    def test_validate_missing_admin_email(self):
        cfg = core.resolve_config({"recipients": []}, tempfile.gettempdir())
        with self.assertRaises(SystemExit):
            core.validate(cfg)

    def test_validate_ok(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        core.validate(cfg)  # must not raise

    def test_setup_logging_sets_level_and_handler(self):
        cfg = {"logging": {"level": "WARNING", "syslog": False, "file": ""}}
        before = list(core.log.handlers)
        try:
            core.setup_logging(cfg)
            self.assertEqual(core.log.level, logging.WARNING)
        finally:
            core.log.handlers[:] = before

    def test_setup_logging_file_handler(self):
        with tempfile.TemporaryDirectory() as d:
            logfile = os.path.join(d, "sub", "app.log")
            cfg = {"logging": {"level": "INFO", "syslog": False, "file": logfile}}
            before = list(core.log.handlers)
            try:
                core.setup_logging(cfg)
                self.assertTrue(os.path.exists(logfile))
            finally:
                for h in core.log.handlers:
                    if h not in before:
                        h.close()
                core.log.handlers[:] = before

    def test_subscribers_filters_enabled_and_key(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        subs = core.subscribers(cfg, "odpad")
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0][0]["email"], "jan@example.com")
        self.assertEqual(core.subscribers(cfg, "other"), [])

    def test_subscribers_excludes_disabled_recipient(self):
        raw = base_raw_config()
        raw["recipients"][0]["enabled"] = False
        cfg = core.resolve_config(raw, tempfile.gettempdir())
        self.assertEqual(core.subscribers(cfg, "odpad"), [])

    def test_recipient_key_prefers_id(self):
        self.assertEqual(core.recipient_key({"id": "x", "email": "a@b.cd"}), "x")
        self.assertEqual(core.recipient_key({"email": "a@b.cd"}), "a@b.cd")


class CoreMigrateTests(unittest.TestCase):
    def test_delegates_to_every_module(self):
        raw = {"modules": {"odpad": {"page_check": {"url": "x"}, "sheets": {}, "calendar_file": "c.json"}},
               "recipients": []}
        core.migrate(raw)
        self.assertIn("features", raw["modules"]["odpad"])

    def test_returns_the_same_object(self):
        raw = {}
        self.assertIs(core.migrate(raw), raw)


class AllowedFeaturesTests(unittest.TestCase):
    """core.allowed_features() backs the per-feature permissions of the web UI."""

    def setUp(self):
        self.module = odpad.Module()
        self.settings = {"features": {
            "chorvatsky_grob": {"enabled": True}, "zohor": {"enabled": False}}}

    def test_module_without_features_returns_none(self):
        self.assertIsNone(core.allowed_features({}, "odpad", core.Module(), {}, admin=False))
        self.assertIsNone(core.allowed_features({}, "odpad", core.Module(), {}, admin=True))

    def test_admin_gets_every_enabled_feature_but_not_a_disabled_one(self):
        feats = core.allowed_features({}, "odpad", self.module, self.settings, admin=True)
        self.assertEqual(feats, ["chorvatsky_grob"])

    def test_user_without_grant_gets_nothing(self):
        r = {"allowed": {"odpad": []}}
        self.assertEqual(core.allowed_features(r, "odpad", self.module, self.settings, admin=False), [])

    def test_user_with_grant_gets_only_enabled_granted_features(self):
        r = {"allowed": {"odpad": ["chorvatsky_grob", "zohor"]}}
        feats = core.allowed_features(r, "odpad", self.module, self.settings, admin=False)
        self.assertEqual(feats, ["chorvatsky_grob"])  # zohor is disabled, excluded though granted


# ----------------------------------------------------------------- channels

class ChannelsTests(unittest.TestCase):
    """core.CHANNELS backs the calendar feed (see notifier/ics.py and notifier/web.py)."""

    def test_channels_known_set(self):
        self.assertEqual(set(core.CHANNELS), {"email", "push", "invite", "calendar"})
        self.assertEqual(core.DEFAULT_CHANNELS, ["email"])

    def test_channels_of_missing_key_defaults_to_email(self):
        self.assertEqual(core.channels_of({}), ["email"])

    def test_channels_of_non_list_defaults_to_email(self):
        self.assertEqual(core.channels_of({"channels": "email"}), ["email"])

    def test_channels_of_non_dict_defaults_to_email(self):
        self.assertEqual(core.channels_of("not-a-dict"), ["email"])

    def test_channels_of_returns_the_given_list(self):
        self.assertEqual(core.channels_of({"channels": ["calendar"]}), ["calendar"])
        self.assertEqual(core.channels_of({"channels": ["email", "calendar"]}), ["email", "calendar"])

    def test_check_channels_missing_key_is_not_an_error(self):
        errors = []
        core.check_channels("who", {}, errors)
        self.assertEqual(errors, [])

    def test_check_channels_empty_list_is_an_error(self):
        errors = []
        core.check_channels("who", {"channels": []}, errors)
        self.assertEqual(len(errors), 1)
        self.assertIn("vyberte aspoň jeden", errors[0])

    def test_check_channels_non_list_is_an_error(self):
        errors = []
        core.check_channels("who", {"channels": "email"}, errors)
        self.assertEqual(len(errors), 1)

    def test_check_channels_unknown_channel_is_an_error(self):
        errors = []
        core.check_channels("who", {"channels": ["email", "sms"]}, errors)
        self.assertTrue(any("neznámy spôsob upozornenia" in e for e in errors))

    def test_check_channels_valid_list_has_no_error(self):
        errors = []
        core.check_channels("who", {"channels": ["email", "calendar"]}, errors)
        self.assertEqual(errors, [])


# ---------------------------------------------------------- calendar events

class RecipientCalendarEventsTests(unittest.TestCase):
    """core.recipient_calendar_events() (moved from web.calendar_events) backs both the ICS
    feed (channel "calendar", see notifier/web.py) and the invitation mails (channel "invite",
    see notifier/invites.py)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(self.tmp.name)
        self.now = dt.datetime(2026, 12, 1, tzinfo=ZoneInfo("Europe/Bratislava"))

    def _sub(self, channel):
        return {"types": ["bio"], "channels": [channel], "reminders": [{"days_before": 1, "at": "18:00"}]}

    def test_disabled_recipient_gives_no_events(self):
        add_recipient(self.cfg, "a@b.cd", self._sub("calendar"), enabled=False)
        r = self.cfg["recipients"][0]
        self.assertEqual(core.recipient_calendar_events(self.cfg, r, self.now, "calendar"), [])

    def test_events_get_a_recipient_specific_uid_suffix(self):
        add_recipient(self.cfg, "a@b.cd", self._sub("calendar"))
        r = self.cfg["recipients"][0]
        events = core.recipient_calendar_events(self.cfg, r, self.now, "calendar")
        self.assertEqual(len(events), 1)
        suffix = hashlib.sha256(core.recipient_key(r).encode()).hexdigest()[:12]
        self.assertTrue(events[0]["uid"].endswith(f"-{suffix}@{core.APP_NAME}"))

    def test_only_allowed_features_are_included(self):
        add_recipient(self.cfg, "a@b.cd", self._sub("calendar"))
        self.cfg["recipients"][0]["allowed"]["odpad"] = []
        r = self.cfg["recipients"][0]
        self.assertEqual(core.recipient_calendar_events(self.cfg, r, self.now, "calendar"), [])

    def test_disabled_module_is_skipped(self):
        add_recipient(self.cfg, "a@b.cd", self._sub("calendar"))
        self.cfg["modules"]["odpad"]["enabled"] = False
        r = self.cfg["recipients"][0]
        self.assertEqual(core.recipient_calendar_events(self.cfg, r, self.now, "calendar"), [])

    def test_channel_selects_only_the_matching_subscription(self):
        add_recipient(self.cfg, "a@b.cd", self._sub("invite"))
        r = self.cfg["recipients"][0]
        self.assertEqual(core.recipient_calendar_events(self.cfg, r, self.now, "calendar"), [])
        self.assertEqual(len(core.recipient_calendar_events(self.cfg, r, self.now, "invite")), 1)

    def test_channel_is_passed_through_to_module_calendar_events(self):
        add_recipient(self.cfg, "a@b.cd", self._sub("invite"))
        r = self.cfg["recipients"][0]
        with mock.patch.object(odpad.Module, "calendar_events", return_value=[]) as cal:
            core.recipient_calendar_events(self.cfg, r, self.now, "invite")
        cal.assert_called_once()
        self.assertEqual(cal.call_args[0][-1], "invite")


# ---------------------------------------------------------------- schedules

class ScheduleHelperTests(unittest.TestCase):
    def test_is_due_no_last(self):
        self.assertTrue(core.is_due(None, dt.datetime.now(TZ), dt.timedelta(days=1)))

    def test_is_due_invalid_iso(self):
        self.assertTrue(core.is_due("not-a-date", dt.datetime.now(TZ), dt.timedelta(days=1)))

    def test_is_due_recent(self):
        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=TZ)
        last = (now - dt.timedelta(hours=1)).isoformat()
        self.assertFalse(core.is_due(last, now, dt.timedelta(days=1)))

    def test_is_due_old_enough(self):
        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=TZ)
        last = (now - dt.timedelta(days=2)).isoformat()
        self.assertTrue(core.is_due(last, now, dt.timedelta(days=1)))

    def test_is_due_tolerance_of_ten_minutes(self):
        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=TZ)
        last = (now - dt.timedelta(days=1) + dt.timedelta(minutes=5)).isoformat()
        self.assertTrue(core.is_due(last, now, dt.timedelta(days=1)))

    def test_is_due_naive_last_gets_now_tzinfo(self):
        now = dt.datetime(2026, 12, 10, 12, 0, tzinfo=TZ)
        last_naive = (now - dt.timedelta(hours=1)).replace(tzinfo=None).isoformat()
        self.assertFalse(core.is_due(last_naive, now, dt.timedelta(days=1)))

    def test_sorted_reminders_order(self):
        rems = [{"days_before": 1, "at": "18:00"}, {"days_before": 3, "at": "08:00"},
                {"days_before": 1, "at": "08:00"}]
        out = core.sorted_reminders(rems)
        self.assertEqual([(r["days_before"], r["at"]) for r in out],
                         [(3, "08:00"), (1, "08:00"), (1, "18:00")])

    def test_last_reminder_before(self):
        rems = core.sorted_reminders([{"days_before": 1, "at": "08:00"}, {"days_before": 0, "at": "18:00"}])
        d = dt.date(2026, 12, 10)
        # before the first reminder: nothing due
        moment = dt.datetime(2026, 12, 8, 23, 0, tzinfo=TZ)
        self.assertIsNone(core.last_reminder_before(d, rems, moment))
        # after the 1-day-before reminder, before the day-of reminder
        moment = dt.datetime(2026, 12, 9, 9, 0, tzinfo=TZ)
        self.assertEqual(core.last_reminder_before(d, rems, moment), 0)
        # after both reminders: the later row wins
        moment = dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ)
        self.assertEqual(core.last_reminder_before(d, rems, moment), 1)

    def test_due_reminder_before_deadline(self):
        rems = core.sorted_reminders([{"days_before": 1, "at": "08:00"}])
        d = dt.date(2026, 12, 10)
        deadline = dt.datetime(2026, 12, 10, 5, 0, tzinfo=TZ)
        now = dt.datetime(2026, 12, 9, 9, 0, tzinfo=TZ)
        self.assertEqual(core.due_reminder(d, rems, now, deadline), 0)

    def test_due_reminder_at_or_after_deadline_is_none(self):
        rems = core.sorted_reminders([{"days_before": 1, "at": "08:00"}])
        d = dt.date(2026, 12, 10)
        deadline = dt.datetime(2026, 12, 10, 5, 0, tzinfo=TZ)
        self.assertIsNone(core.due_reminder(d, rems, deadline, deadline))
        self.assertIsNone(core.due_reminder(d, rems, deadline + dt.timedelta(hours=1), deadline))


# --------------------------------------------------------------------- http

class HttpTests(unittest.TestCase):
    def test_http_get_sets_user_agent_and_returns_body(self):
        fake_resp = mock.Mock()
        fake_resp.read.return_value = b"hello"
        fake_resp.__enter__ = mock.Mock(return_value=fake_resp)
        fake_resp.__exit__ = mock.Mock(return_value=False)
        with mock.patch("notifier.core.urllib.request.urlopen", return_value=fake_resp) as urlopen:
            body = core.http_get("https://example.invalid/x", timeout=5)
        self.assertEqual(body, b"hello")
        req = urlopen.call_args[0][0]
        self.assertEqual(req.get_header("User-agent"), core.USER_AGENT)
        self.assertEqual(urlopen.call_args[1]["timeout"], 5)

    def test_kuma_push_without_url_does_nothing(self):
        with mock.patch("notifier.core.http_get") as http_get:
            core.kuma_push({"kuma": {"push_url": ""}}, True, "ok", 12.3)
        http_get.assert_not_called()

    def test_kuma_push_builds_query(self):
        with mock.patch("notifier.core.http_get") as http_get:
            core.kuma_push({"kuma": {"push_url": "https://kuma.invalid/push/abc"}},
                           False, "x" * 300, 1234.5)
        url = http_get.call_args[0][0]
        self.assertTrue(url.startswith("https://kuma.invalid/push/abc?"))
        self.assertIn("status=down", url)
        self.assertIn("ping=1234", url)
        # the message is cut to 200 characters before being quoted
        self.assertNotIn("x" * 250, url)

    def test_kuma_push_swallows_errors(self):
        with mock.patch("notifier.core.http_get", side_effect=OSError("boom")):
            core.kuma_push({"kuma": {"push_url": "https://kuma.invalid/push/abc"}}, True, "ok", 1)
        # no exception escapes kuma_push


# --------------------------------------------------------------------- mail

class MailerTests(unittest.TestCase):
    def test_init_stores_smtp_section_and_dry_run(self):
        cfg = {"smtp": {"from": "a@b.cd"}}
        m = core.Mailer(cfg, dry_run=True)
        self.assertEqual(m.cfg, cfg["smtp"])
        self.assertTrue(m.dry_run)

    def test_password_from_env(self):
        m = core.Mailer({"smtp": {"password_file": ""}})
        with mock.patch.dict(os.environ, {"NOTIFIER_SMTP_PASSWORD": "envpw"}):
            self.assertEqual(m._password(), "envpw")

    def test_password_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "pw")
            with open(path, "w", encoding="utf-8") as f:
                f.write("filepw\n")
            m = core.Mailer({"smtp": {"password_file": path}})
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("NOTIFIER_SMTP_PASSWORD", None)
                self.assertEqual(m._password(), "filepw")

    def test_password_fallback_to_inline(self):
        m = core.Mailer({"smtp": {"password_file": "", "password": "inline"}})
        os.environ.pop("NOTIFIER_SMTP_PASSWORD", None)
        self.assertEqual(m._password(), "inline")

    def test_send_dry_run_prints_and_skips_smtp(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid"}}
        m = core.Mailer(cfg, dry_run=True)
        with mock.patch("notifier.core.smtplib.SMTP") as smtp_cls:
            m.send("to@b.cd", "subj", "body")
        smtp_cls.assert_not_called()

    def test_send_starttls_logs_in_and_sends(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid", "port": 587,
                        "security": "starttls", "username": "user", "password": "pw"}}
        m = core.Mailer(cfg)
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP", return_value=smtp) as smtp_cls:
            m.send("to@b.cd", "subj", "body")
        smtp_cls.assert_called_once_with("smtp.invalid", 587, timeout=30)
        smtp.starttls.assert_called_once()
        smtp.login.assert_called_once_with("user", "pw")
        smtp.send_message.assert_called_once()

    def test_send_with_html_is_multipart_alternative(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid", "port": 25, "security": "none"}}
        m = core.Mailer(cfg)
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP", return_value=smtp):
            m.send("to@b.cd", "subj", "plain body", html="<p>html body</p>")
        msg = smtp.send_message.call_args[0][0]
        self.assertEqual(msg.get_content_type(), "multipart/alternative")
        parts = list(msg.iter_parts())
        self.assertEqual([p.get_content_type() for p in parts], ["text/plain", "text/html"])
        self.assertIn("plain body", parts[0].get_content())
        self.assertIn("<p>html body</p>", parts[1].get_content())

    def test_send_sets_date_and_message_id_headers(self):
        cfg = {"smtp": {"from": "Upozornenia <a@b.cd>", "host": "smtp.invalid", "port": 25, "security": "none"}}
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP", return_value=smtp):
            core.Mailer(cfg).send("to@b.cd", "subj", "plain body")
        msg = smtp.send_message.call_args[0][0]
        self.assertIsNotNone(email.utils.parsedate_to_datetime(msg["Date"]))
        self.assertTrue(msg["Message-ID"].endswith("@b.cd>"), msg["Message-ID"])

    def test_send_without_html_is_text_only(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid", "port": 25, "security": "none"}}
        m = core.Mailer(cfg)
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP", return_value=smtp):
            m.send("to@b.cd", "subj", "plain body")
        self.assertEqual(smtp.send_message.call_args[0][0].get_content_type(), "text/plain")

    def test_send_dry_run_mentions_html_part(self):
        m = core.Mailer({"smtp": {"from": "a@b.cd"}}, dry_run=True)
        with mock.patch("builtins.print") as p:
            m.send("to@b.cd", "subj", "body", html="<p>12345</p>")
        self.assertIn("[HTML časť: 12 znakov]", p.call_args[0][0])

    def test_send_ssl_security_skips_starttls(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid", "port": 465, "security": "ssl"}}
        m = core.Mailer(cfg)
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP_SSL", return_value=smtp) as smtp_cls:
            m.send("to@b.cd", "subj", "body")
        smtp_cls.assert_called_once_with("smtp.invalid", 465, timeout=30)
        smtp.starttls.assert_not_called()
        smtp.login.assert_not_called()

    def test_send_with_calendar_adds_a_text_calendar_part(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid", "port": 25, "security": "none"}}
        m = core.Mailer(cfg)
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP", return_value=smtp):
            m.send("to@b.cd", "subj", "plain body", calendar=("REQUEST", "BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n"))
        msg = smtp.send_message.call_args[0][0]
        self.assertEqual(msg.get_content_type(), "multipart/alternative")
        parts = list(msg.iter_parts())
        self.assertEqual([p.get_content_type() for p in parts], ["text/plain", "text/calendar"])
        self.assertEqual(parts[1].get_param("method"), "REQUEST")
        self.assertIn("BEGIN:VCALENDAR", parts[1].get_content())

    def test_send_with_html_and_calendar_has_three_parts(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid", "port": 25, "security": "none"}}
        m = core.Mailer(cfg)
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP", return_value=smtp):
            m.send("to@b.cd", "subj", "plain body", html="<p>h</p>", calendar=("CANCEL", "BEGIN:VCALENDAR\r\n"))
        parts = list(smtp.send_message.call_args[0][0].iter_parts())
        self.assertEqual([p.get_content_type() for p in parts], ["text/plain", "text/html", "text/calendar"])
        self.assertEqual(parts[2].get_param("method"), "CANCEL")

    def test_send_dry_run_mentions_the_calendar_method(self):
        m = core.Mailer({"smtp": {"from": "a@b.cd"}}, dry_run=True)
        with mock.patch("builtins.print") as p:
            m.send("to@b.cd", "subj", "body", calendar=("REQUEST", "ics text"))
        self.assertIn("[Kalendár: REQUEST]", p.call_args[0][0])

    def test_send_dry_run_mentions_both_html_and_calendar(self):
        m = core.Mailer({"smtp": {"from": "a@b.cd"}}, dry_run=True)
        with mock.patch("builtins.print") as p:
            m.send("to@b.cd", "subj", "body", html="<p>12345</p>", calendar=("CANCEL", "ics"))
        out = p.call_args[0][0]
        self.assertIn("[HTML časť: 12 znakov]", out)
        self.assertIn("[Kalendár: CANCEL]", out)

    def test_send_without_calendar_has_no_calendar_part(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid", "port": 25, "security": "none"}}
        m = core.Mailer(cfg)
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP", return_value=smtp):
            m.send("to@b.cd", "subj", "body")
        msg = smtp.send_message.call_args[0][0]
        self.assertEqual(msg.get_content_type(), "text/plain")

    def test_send_security_none_skips_login_without_username(self):
        cfg = {"smtp": {"from": "a@b.cd", "host": "smtp.invalid", "port": 25, "security": "none"}}
        m = core.Mailer(cfg)
        smtp = mock.MagicMock()
        smtp.__enter__.return_value = smtp
        with mock.patch("notifier.core.smtplib.SMTP", return_value=smtp):
            m.send("to@b.cd", "subj", "body")
        smtp.starttls.assert_not_called()
        smtp.login.assert_not_called()
        smtp.send_message.assert_called_once()


# --------------------------------------------------------------------- push

class PusherTests(unittest.TestCase):
    def test_init_stores_ntfy_section_and_dry_run(self):
        cfg = {"ntfy": {"server": "https://ntfy.invalid", "token_file": ""}}
        p = core.Pusher(cfg, dry_run=True)
        self.assertEqual(p.cfg, cfg["ntfy"])
        self.assertTrue(p.dry_run)

    def test_init_without_ntfy_section_is_safe(self):
        p = core.Pusher({})
        self.assertEqual(p.cfg, {})
        self.assertFalse(p.dry_run)

    def test_server_returns_configured_server_without_trailing_slash(self):
        p = core.Pusher({"ntfy": {"server": "https://ntfy.invalid/"}})
        self.assertEqual(p.server(), "https://ntfy.invalid")

    def test_server_falls_back_to_default_without_config(self):
        p = core.Pusher({})
        self.assertEqual(p.server(), core.NTFY_SERVER)

    def test_server_falls_back_to_default_on_empty_string(self):
        p = core.Pusher({"ntfy": {"server": ""}})
        self.assertEqual(p.server(), core.NTFY_SERVER)

    def test_token_without_token_file_is_empty(self):
        p = core.Pusher({"ntfy": {"token_file": ""}})
        self.assertEqual(p._token(), "")

    def test_token_file_missing_on_disk_is_empty(self):
        with tempfile.TemporaryDirectory() as d:
            p = core.Pusher({"ntfy": {"token_file": os.path.join(d, "missing")}})
            self.assertEqual(p._token(), "")

    def test_token_read_and_stripped_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ntfy_token")
            with open(path, "w", encoding="utf-8") as f:
                f.write("sekrettoken\n")
            p = core.Pusher({"ntfy": {"token_file": path}})
            self.assertEqual(p._token(), "sekrettoken")

    def test_send_dry_run_prints_and_does_not_call_the_network(self):
        p = core.Pusher({"ntfy": {"server": "https://ntfy.invalid"}}, dry_run=True)
        with mock.patch("notifier.core.urllib.request.urlopen") as urlopen, \
                mock.patch("builtins.print") as prnt:
            p.send("cn-abcdef1234", "Title", "Message body")
        urlopen.assert_not_called()
        out = prnt.call_args[0][0]
        self.assertIn("Title", out)
        self.assertIn("Message body", out)
        self.assertIn("cn-abc***", out)  # only the first 6 characters of the secret topic are shown
        self.assertNotIn("cn-abcdef1234", out)

    def _fake_response(self):
        resp = mock.Mock()
        resp.read.return_value = b""
        resp.__enter__ = mock.Mock(return_value=resp)
        resp.__exit__ = mock.Mock(return_value=False)
        return resp

    def test_send_builds_a_post_json_request_to_the_server_root(self):
        p = core.Pusher({"ntfy": {"server": "https://ntfy.invalid", "token_file": ""}})
        with mock.patch("notifier.core.urllib.request.urlopen", return_value=self._fake_response()) as urlopen:
            p.send("cn-topic1", "Title", "Message", click="https://cn.example.com/", tags=["a", "b"])
        req = urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://ntfy.invalid")
        self.assertEqual(req.get_method(), "POST")
        data = json.loads(req.data)
        self.assertEqual(data, {"topic": "cn-topic1", "title": "Title", "message": "Message",
                                "tags": ["a", "b"], "click": "https://cn.example.com/"})
        self.assertEqual(req.get_header("Content-type"), "application/json")
        self.assertEqual(req.get_header("User-agent"), core.USER_AGENT)
        self.assertEqual(urlopen.call_args[1]["timeout"], 30)

    def test_send_without_click_omits_the_click_key(self):
        p = core.Pusher({"ntfy": {"server": "https://ntfy.invalid", "token_file": ""}})
        with mock.patch("notifier.core.urllib.request.urlopen", return_value=self._fake_response()) as urlopen:
            p.send("cn-topic1", "Title", "Message")
        data = json.loads(urlopen.call_args[0][0].data)
        self.assertNotIn("click", data)

    def test_send_without_token_has_no_authorization_header(self):
        p = core.Pusher({"ntfy": {"server": "https://ntfy.invalid", "token_file": ""}})
        with mock.patch("notifier.core.urllib.request.urlopen", return_value=self._fake_response()) as urlopen:
            p.send("cn-topic1", "Title", "Message")
        self.assertIsNone(urlopen.call_args[0][0].get_header("Authorization"))

    def test_send_with_token_adds_bearer_header(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "ntfy_token")
            with open(path, "w", encoding="utf-8") as f:
                f.write("mytoken")
            p = core.Pusher({"ntfy": {"server": "https://ntfy.invalid", "token_file": path}})
            with mock.patch("notifier.core.urllib.request.urlopen", return_value=self._fake_response()) as urlopen:
                p.send("cn-topic1", "Title", "Message")
            self.assertEqual(urlopen.call_args[0][0].get_header("Authorization"), "Bearer mytoken")


# ---------------------------------------------------------------- run/module

class RunContextTests(unittest.TestCase):
    def test_init_builds_subscribers_and_admin_email(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        ctx = core.RunContext(cfg, "odpad", {}, mailer=mock.Mock(), now=dt.datetime.now(TZ),
                              force=set(), dry_run=False)
        self.assertEqual(ctx.key, "odpad")
        self.assertEqual(ctx.admin_email, "admin@example.com")
        self.assertEqual(len(ctx.subscribers), 1)
        self.assertEqual(ctx.today, ctx.now.date())
        self.assertEqual(ctx.web_url, "")
        self.assertIsInstance(ctx.pusher, core.Pusher)
        self.assertEqual(ctx.pusher.cfg, cfg["ntfy"])

    def test_init_pusher_follows_dry_run(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        ctx = core.RunContext(cfg, "odpad", {}, mailer=mock.Mock(), now=dt.datetime.now(TZ),
                              force=set(), dry_run=True)
        self.assertTrue(ctx.pusher.dry_run)

    def test_init_reads_web_url(self):
        raw = base_raw_config()
        raw["web_url"] = " https://cn.example.com/ "
        cfg = core.resolve_config(raw, tempfile.gettempdir())
        ctx = core.RunContext(cfg, "odpad", {}, mailer=mock.Mock(), now=dt.datetime.now(TZ),
                              force=set(), dry_run=False)
        self.assertEqual(ctx.web_url, "https://cn.example.com/")

    def test_admin_mail_prefixes_subject(self):
        mailer = mock.Mock()
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        ctx = core.RunContext(cfg, "odpad", {}, mailer=mailer, now=dt.datetime.now(TZ),
                              force=set(), dry_run=False)
        ctx.admin_mail("Subject", "Body")
        mailer.send.assert_called_once_with("admin@example.com", f"[{core.APP_NAME}] Subject", "Body")

    def test_history_defaults_to_an_empty_list(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        ctx = core.RunContext(cfg, "odpad", {}, mailer=mock.Mock(), now=dt.datetime.now(TZ),
                              force=set(), dry_run=False)
        self.assertEqual(ctx.history, [])

    def test_history_uses_the_list_given_to_the_constructor(self):
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        given = []
        ctx = core.RunContext(cfg, "odpad", {}, mailer=mock.Mock(), now=dt.datetime.now(TZ),
                              force=set(), dry_run=False, history=given)
        self.assertIs(ctx.history, given)

    def test_admin_mail_records_a_sent_mail_in_the_history(self):
        mailer = mock.Mock()
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        now = dt.datetime(2026, 12, 3, 20, 5, tzinfo=TZ)
        ctx = core.RunContext(cfg, "odpad", {}, mailer=mailer, now=now, force=set(), dry_run=False)
        ctx.admin_mail("Subject", "Body")
        self.assertEqual(ctx.history, [{"at": now.isoformat(timespec="seconds"), "channel": "admin",
                                        "to": "admin@example.com", "what": "Subject", "ok": True}])

    def test_admin_mail_records_and_reraises_a_failure(self):
        mailer = mock.Mock(send=mock.Mock(side_effect=OSError("boom")))
        cfg = core.resolve_config(base_raw_config(), tempfile.gettempdir())
        now = dt.datetime(2026, 12, 3, 20, 5, tzinfo=TZ)
        ctx = core.RunContext(cfg, "odpad", {}, mailer=mailer, now=now, force=set(), dry_run=False)
        with self.assertRaises(OSError):
            ctx.admin_mail("Subject", "Body")
        self.assertEqual(len(ctx.history), 1)
        entry = ctx.history[0]
        self.assertFalse(entry["ok"])
        self.assertEqual(entry["error"], "OSError: boom")


class RecordAndTrimHistoryTests(unittest.TestCase):
    def test_record_appends_an_entry_with_every_field(self):
        history = []
        now = dt.datetime(2026, 12, 3, 20, 5, tzinfo=TZ)
        core.record(history, now, "email", "a@b.cd", "Subject")
        self.assertEqual(history, [{"at": now.isoformat(timespec="seconds"), "channel": "email",
                                    "to": "a@b.cd", "what": "Subject", "ok": True}])

    def test_record_with_none_history_is_a_no_op(self):
        core.record(None, dt.datetime.now(TZ), "email", "a@b.cd", "Subject")  # must not raise

    def test_record_an_exception_error_as_type_colon_message(self):
        history = []
        core.record(history, dt.datetime.now(TZ), "email", "a@b.cd", "Subject", False, OSError("boom"))
        self.assertEqual(history[0]["ok"], False)
        self.assertEqual(history[0]["error"], "OSError: boom")

    def test_record_a_string_error_kept_as_is(self):
        history = []
        core.record(history, dt.datetime.now(TZ), "email", "a@b.cd", "Subject", False, "plain text")
        self.assertEqual(history[0]["error"], "plain text")

    def test_record_cuts_the_error_to_300_characters(self):
        history = []
        core.record(history, dt.datetime.now(TZ), "email", "a@b.cd", "Subject", False, OSError("x" * 400))
        self.assertEqual(len(history[0]["error"]), 300)

    def test_record_without_an_error_has_no_error_key(self):
        history = []
        core.record(history, dt.datetime.now(TZ), "email", "a@b.cd", "Subject")
        self.assertNotIn("error", history[0])

    def test_trim_history_keeps_only_the_last_history_max_records(self):
        state = {"history": [{"i": i} for i in range(core.HISTORY_MAX + 5)]}
        core.trim_history(state)
        self.assertEqual(len(state["history"]), core.HISTORY_MAX)
        self.assertEqual(state["history"][0], {"i": 5})
        self.assertEqual(state["history"][-1], {"i": core.HISTORY_MAX + 4})

    def test_trim_history_leaves_a_short_history_unchanged(self):
        state = {"history": [{"i": 1}]}
        core.trim_history(state)
        self.assertEqual(state["history"], [{"i": 1}])

    def test_trim_history_without_a_history_key_does_nothing(self):
        state = {}
        core.trim_history(state)
        self.assertEqual(state, {})


class ModuleBaseTests(unittest.TestCase):
    """The base Module class gives every module a safe no-op default."""

    def setUp(self):
        self.m = core.Module()
        self.m.title = "Test"

    def test_default_settings(self):
        self.assertEqual(self.m.default_settings(), {"enabled": True})

    def test_resolve_settings_is_noop(self):
        self.assertIsNone(self.m.resolve_settings({}, "/data"))

    def test_subscription_errors_empty(self):
        self.assertEqual(self.m.subscription_errors({}, {}, "who"), [])

    def test_run_returns_ok_and_no_notes(self):
        self.assertEqual(self.m.run(None), (True, []))

    def test_upcoming_empty(self):
        self.assertEqual(self.m.upcoming({}, {}, dt.date.today(), 30), [])

    def test_upcoming_detail_default_takes_upcoming_without_place_and_colours(self):
        d = dt.date(2026, 12, 10)
        with mock.patch.object(self.m, "upcoming", return_value=[(d, "Label", "PDF")]) as up:
            rows = self.m.upcoming_detail({}, {}, dt.date(2026, 12, 1), 30, ["f"])
        self.assertEqual(rows, [{"date": d, "place": "", "place_color": "", "what": "Label",
                                 "color": "", "source": "PDF"}])
        up.assert_called_once_with({}, {}, dt.date(2026, 12, 1), 30, ["f"])

    def test_calendar_events_empty(self):
        self.assertEqual(self.m.calendar_events({}, {}, dt.datetime.now(TZ)), [])
        self.assertEqual(self.m.calendar_events({}, {}, dt.datetime.now(TZ), features=["x"]), [])

    def test_summary_is_title(self):
        self.assertEqual(self.m.summary({}), "Test")

    def test_form_html_empty(self):
        self.assertEqual(self.m.form_html({}, {}, "p_"), "")

    def test_form_parse_returns_none(self):
        self.assertIsNone(self.m.form_parse({}, {}, {}, "p_"))

    def test_settings_html_empty(self):
        self.assertEqual(self.m.settings_html({}, {}, "p_"), "")

    def test_settings_parse_appends_nothing(self):
        errors = []
        self.m.settings_parse({}, {}, "p_", errors)
        self.assertEqual(errors, [])

    def test_status_rows_empty(self):
        self.assertEqual(self.m.status_rows({}, {}), [])


if __name__ == "__main__":
    unittest.main()


class ModuleAllowedTests(unittest.TestCase):
    class Plain(core.Module):
        key = "plain"

    class WithFeatures(core.Module):
        key = "feat"

        def features(self, settings):
            return [("a", "A", True)]

    def test_module_with_features_needs_an_allowed_feature(self):
        m = self.WithFeatures()
        self.assertTrue(core.module_allowed({"allowed": {"feat": ["a"]}}, "feat", m, {}))
        self.assertFalse(core.module_allowed({"allowed": {"feat": []}}, "feat", m, {}))
        self.assertFalse(core.module_allowed({}, "feat", m, {}))

    def test_module_without_features_needs_its_key(self):
        m = self.Plain()
        self.assertTrue(core.module_allowed({"allowed": {"plain": []}}, "plain", m, {}))
        self.assertFalse(core.module_allowed({"allowed": {}}, "plain", m, {}))

    def test_subscribers_of_a_module_without_features_need_the_permission(self):
        m = self.Plain()
        cfg = {"modules": {"plain": {}}, "recipients": [
            {"email": "a@b.cd", "subscriptions": {"plain": {}}, "allowed": {"plain": []}},
            {"email": "c@d.ef", "subscriptions": {"plain": {}}}]}
        with mock.patch.dict("notifier.modules.MODULES", {"plain": m}):
            subs = core.subscribers(cfg, "plain")
        self.assertEqual([r["email"] for r, _ in subs], ["a@b.cd"])

    def test_calendar_events_skip_a_module_without_permission(self):
        m = self.Plain()
        ev = {"uid": "u", "start": dt.datetime(2026, 12, 2, tzinfo=TZ), "minutes": 1, "summary": "S"}
        cfg = {"modules": {"plain": {}}}
        with mock.patch.dict("notifier.modules.MODULES", {"plain": m}, clear=True), \
                mock.patch.object(m, "calendar_events", return_value=[ev]):
            r = {"id": "x", "subscriptions": {"plain": {}}}
            self.assertEqual(core.recipient_calendar_events(cfg, r, dt.datetime.now(TZ), "invite"), [])
            r["allowed"] = {"plain": []}
            self.assertEqual(len(core.recipient_calendar_events(cfg, r, dt.datetime.now(TZ), "invite")), 1)
