"""Unit tests for notifier/invites.py (calendar invitations by e-mail, channel "invite").

- Builds on the odpad fixtures and helpers in tests/test_odpad.py (make_cfg, add_recipient)
  with tests/fixtures/calendar_data_min.json, so events fall on known 2026 dates.
- No network call and no real SMTP happen: a FakeMailer double records every send() call.
- A fixed "now" (Europe/Bratislava) keeps every date computation deterministic.
"""

import copy
import datetime as dt
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from notifier import core, invites
from tests.test_odpad import add_recipient, make_cfg

TZ = ZoneInfo("Europe/Bratislava")
NOW = dt.datetime(2026, 12, 1, tzinfo=TZ)

DEFAULT_SUB = {"types": ["bio"], "channels": ["invite"], "reminders": [{"days_before": 1, "at": "18:00"}]}


def make_invite_cfg(tmpdir, email="jan@example.com", sub=None, enabled=True, rid="jan"):
    """Build a resolved config with one recipient subscribed to the invite channel."""
    cfg = make_cfg(tmpdir)
    add_recipient(cfg, email, sub if sub is not None else dict(DEFAULT_SUB), enabled=enabled, rid=rid)
    return cfg


def unfold(ics_text):
    """Undo RFC 5545 line folding, so a test can look for one logical content line."""
    return ics_text.replace("\r\n ", "")


class FakeMailer:
    """A mailer double: records sent mail, can be told to fail for chosen addresses."""

    def __init__(self):
        self.calls = []  # (to, subject, body, html, calendar)
        self.fail_to = set()

    def send(self, to, subject, body, html=None, calendar=None):
        if to in self.fail_to:
            raise OSError("SMTP 421 service not available")
        self.calls.append((to, subject, body, html, calendar))


# ----------------------------------------------------------------- event_hash

class EventHashTests(unittest.TestCase):
    def test_same_event_gives_the_same_hash(self):
        ev = {"start": dt.datetime(2026, 12, 9, 18, 0, tzinfo=TZ), "minutes": 1, "summary": "S",
              "description": "d", "url": "u"}
        self.assertEqual(invites.event_hash(ev), invites.event_hash(dict(ev)))

    def test_changed_start_changes_the_hash(self):
        ev1 = {"start": dt.datetime(2026, 12, 9, 18, 0, tzinfo=TZ), "summary": "S"}
        ev2 = {"start": dt.datetime(2026, 12, 9, 8, 0, tzinfo=TZ), "summary": "S"}
        self.assertNotEqual(invites.event_hash(ev1), invites.event_hash(ev2))

    def test_changed_summary_changes_the_hash(self):
        ev1 = {"start": dt.datetime(2026, 12, 9, 18, 0, tzinfo=TZ), "summary": "S"}
        ev2 = {"start": dt.datetime(2026, 12, 9, 18, 0, tzinfo=TZ), "summary": "T"}
        self.assertNotEqual(invites.event_hash(ev1), invites.event_hash(ev2))


# --------------------------------------------------------------- wanted_events

class WantedEventsTests(unittest.TestCase):
    def test_only_events_within_the_invite_window(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            wanted = invites.wanted_events(cfg, cfg["recipients"][0], NOW)
        self.assertEqual(len(wanted), 1)
        start = next(iter(wanted.values()))["start"]
        self.assertTrue(NOW < start <= NOW + dt.timedelta(days=invites.INVITE_DAYS))

    def test_boundary_events_are_excluded_inclusive_of_the_far_end(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            r = cfg["recipients"][0]
            events = [
                {"uid": "now", "start": NOW, "summary": "x"},
                {"uid": "edge", "start": NOW + dt.timedelta(days=invites.INVITE_DAYS), "summary": "y"},
                {"uid": "past-edge", "start": NOW + dt.timedelta(days=invites.INVITE_DAYS, seconds=1),
                 "summary": "z"},
            ]
            with mock.patch("notifier.core.recipient_calendar_events", return_value=events):
                wanted = invites.wanted_events(cfg, r, NOW)
        self.assertEqual(set(wanted), {"edge"})


# -------------------------------------------------------------------- message

class MessageTests(unittest.TestCase):
    def setUp(self):
        self.ev = {"start": dt.datetime(2026, 12, 10, 18, 30, tzinfo=TZ), "summary": "Vývoz odpadu"}

    def test_new_request_subject_and_body(self):
        subject, body = invites.message("REQUEST", self.ev, update=False)
        self.assertTrue(subject.startswith("Do kalendára:"))
        self.assertIn("Vývoz odpadu", subject)
        self.assertIn("18:30", subject)
        self.assertIn("udalosť pre váš kalendár", body)

    def test_update_request_subject_and_body(self):
        subject, body = invites.message("REQUEST", self.ev, update=True)
        self.assertTrue(subject.startswith("Zmena:"))
        self.assertIn("sa zmenila", body)

    def test_cancel_subject_and_body(self):
        subject, body = invites.message("CANCEL", self.ev, update=False)
        self.assertTrue(subject.startswith("Zrušené:"))
        self.assertIn("už neplatí", body)

    def test_description_is_included_when_present(self):
        ev = dict(self.ev, description="Detail text")
        _, body = invites.message("REQUEST", ev, update=False)
        self.assertIn("Detail text", body)

    def test_description_is_absent_when_missing(self):
        _, body = invites.message("REQUEST", self.ev, update=False)
        self.assertNotIn("Detail text", body)


# ----------------------------------------------------------------------- send

class SendTests(unittest.TestCase):
    def test_send_passes_a_calendar_part_built_by_ics_invite(self):
        mailer = FakeMailer()
        ev = {"uid": "u1@x", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "S"}
        invites.send(mailer, "REQUEST", ev, "a@b.cd", 0, "org@b.cd", False, NOW)
        self.assertEqual(len(mailer.calls), 1)
        to, subject, body, html, calendar = mailer.calls[0]
        self.assertEqual(to, "a@b.cd")
        self.assertIsNone(html)
        self.assertEqual(calendar[0], "REQUEST")
        text = unfold(calendar[1])
        self.assertIn("ORGANIZER;CN=client-notify:mailto:org@b.cd", text)
        self.assertIn("ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=FALSE:mailto:a@b.cd", text)

    def test_a_failing_mailer_propagates_the_exception(self):
        mailer = FakeMailer()
        mailer.fail_to.add("a@b.cd")
        ev = {"uid": "u1@x", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "S"}
        with self.assertRaises(OSError):
            invites.send(mailer, "REQUEST", ev, "a@b.cd", 0, "org@b.cd", False, NOW)

    def test_a_sent_invite_is_recorded_in_the_history(self):
        mailer = FakeMailer()
        ev = {"uid": "u1@x", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "S"}
        history = []
        invites.send(mailer, "REQUEST", ev, "a@b.cd", 0, "org@b.cd", False, NOW, history)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["channel"], "invite")
        self.assertEqual(history[0]["to"], "a@b.cd")
        self.assertTrue(history[0]["ok"])

    def test_a_failing_invite_is_recorded_in_the_history_and_still_raises(self):
        mailer = FakeMailer()
        mailer.fail_to.add("a@b.cd")
        ev = {"uid": "u1@x", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "S"}
        history = []
        with self.assertRaises(OSError):
            invites.send(mailer, "REQUEST", ev, "a@b.cd", 0, "org@b.cd", False, NOW, history)
        self.assertEqual(len(history), 1)
        self.assertFalse(history[0]["ok"])
        self.assertIn("SMTP 421 service not available", history[0]["error"])

    def test_without_a_history_nothing_is_recorded(self):
        mailer = FakeMailer()
        ev = {"uid": "u1@x", "start": dt.datetime(2026, 12, 10, 18, 0, tzinfo=TZ), "summary": "S"}
        invites.send(mailer, "REQUEST", ev, "a@b.cd", 0, "org@b.cd", False, NOW)  # history=None, must not raise


# ------------------------------------------------------------------ cancel_future

class CancelFutureTests(unittest.TestCase):
    def test_cancels_only_future_sent_events(self):
        mailer = FakeMailer()
        rec = {"email": "a@b.cd", "events": {
            "future": {"seq": 0, "hash": "h", "status": "sent",
                       "start": (NOW + dt.timedelta(days=1)).isoformat(), "minutes": 1, "summary": "F"},
            "past": {"seq": 0, "hash": "h", "status": "sent",
                     "start": (NOW - dt.timedelta(days=1)).isoformat(), "minutes": 1, "summary": "P"},
            "already_cancelled": {"seq": 1, "hash": "h", "status": "cancelled",
                                   "start": (NOW + dt.timedelta(days=1)).isoformat(), "minutes": 1, "summary": "C"},
        }}
        count, ok = invites.cancel_future(mailer, rec, "org@b.cd", NOW)
        self.assertEqual(count, 1)
        self.assertTrue(ok)
        self.assertEqual(rec["events"]["future"]["status"], "cancelled")
        self.assertEqual(rec["events"]["future"]["seq"], 1)
        self.assertEqual(rec["events"]["past"]["status"], "sent")  # past event untouched
        self.assertEqual(len(mailer.calls), 1)
        self.assertEqual(mailer.calls[0][0], "a@b.cd")
        self.assertEqual(mailer.calls[0][4][0], "CANCEL")

    def test_cancelled_events_are_recorded_as_invite_entries_in_the_history(self):
        mailer = FakeMailer()
        rec = {"email": "a@b.cd", "events": {
            "future": {"seq": 0, "hash": "h", "status": "sent",
                       "start": (NOW + dt.timedelta(days=1)).isoformat(), "minutes": 1, "summary": "F"}}}
        history = []
        invites.cancel_future(mailer, rec, "org@b.cd", NOW, history=history)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["channel"], "invite")
        self.assertEqual(history[0]["to"], "a@b.cd")
        self.assertTrue(history[0]["ok"])

    def test_the_only_filter_restricts_which_uids_are_cancelled(self):
        mailer = FakeMailer()
        rec = {"email": "a@b.cd", "events": {
            "x": {"seq": 0, "hash": "h", "status": "sent",
                  "start": (NOW + dt.timedelta(days=1)).isoformat(), "minutes": 1, "summary": "X"},
            "y": {"seq": 0, "hash": "h", "status": "sent",
                  "start": (NOW + dt.timedelta(days=1)).isoformat(), "minutes": 1, "summary": "Y"},
        }}
        count, ok = invites.cancel_future(mailer, rec, "org@b.cd", NOW, only={"x"})
        self.assertEqual(count, 1)
        self.assertEqual(rec["events"]["x"]["status"], "cancelled")
        self.assertEqual(rec["events"]["y"]["status"], "sent")

    def test_a_failed_send_returns_false_and_leaves_the_record_unchanged(self):
        mailer = FakeMailer()
        mailer.fail_to.add("a@b.cd")
        rec = {"email": "a@b.cd", "events": {
            "x": {"seq": 0, "hash": "h", "status": "sent",
                  "start": (NOW + dt.timedelta(days=1)).isoformat(), "minutes": 1, "summary": "X"}}}
        count, ok = invites.cancel_future(mailer, rec, "org@b.cd", NOW)
        self.assertEqual(count, 0)
        self.assertFalse(ok)
        self.assertEqual(rec["events"]["x"]["status"], "sent")  # unchanged, retried next run

    def test_a_failed_cancel_is_recorded_as_a_failed_invite_entry(self):
        mailer = FakeMailer()
        mailer.fail_to.add("a@b.cd")
        rec = {"email": "a@b.cd", "events": {
            "x": {"seq": 0, "hash": "h", "status": "sent",
                  "start": (NOW + dt.timedelta(days=1)).isoformat(), "minutes": 1, "summary": "X"}}}
        history = []
        invites.cancel_future(mailer, rec, "org@b.cd", NOW, history=history)
        self.assertEqual(len(history), 1)
        self.assertFalse(history[0]["ok"])
        self.assertIn("SMTP 421 service not available", history[0]["error"])


# ------------------------------------------------------------------------ sync

class SyncTests(unittest.TestCase):
    def test_first_run_sends_a_request_with_sequence_zero(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok)
        self.assertEqual(notes, ["1 new, 0 changed, 0 cancelled"])
        self.assertEqual(len(mailer.calls), 1)
        to, subject, body, html, calendar = mailer.calls[0]
        self.assertEqual(to, "jan@example.com")
        self.assertTrue(subject.startswith("Do kalendára:"))
        self.assertEqual(calendar[0], "REQUEST")
        self.assertIn("SEQUENCE:0", calendar[1])
        events = state["invites"]["jan"]["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(next(iter(events.values()))["seq"], 0)
        self.assertEqual(next(iter(events.values()))["status"], "sent")

    def test_sync_records_the_sent_invite_in_the_state_history(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
        self.assertEqual(len(state["history"]), 1)
        self.assertEqual(state["history"][0]["channel"], "invite")
        self.assertEqual(state["history"][0]["to"], "jan@example.com")
        self.assertTrue(state["history"][0]["ok"])

    def test_sync_records_a_failed_invite_in_the_state_history(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            mailer.fail_to.add("jan@example.com")
            invites.sync(cfg, state, mailer, NOW)
        self.assertEqual(len(state["history"]), 1)
        self.assertFalse(state["history"][0]["ok"])

    def test_second_run_with_no_change_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok)
        self.assertEqual(notes, ["0 new, 0 changed, 0 cancelled"])
        self.assertEqual(mailer.calls, [])

    def test_changed_reminder_time_sends_an_update_with_the_same_uid(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            uids_before = set(state["invites"]["jan"]["events"])
            # same days_before, different "at": the uid stays the same, only the start time moves
            cfg["recipients"][0]["subscriptions"]["odpad"]["chorvatsky_grob"]["reminders"] = [
                {"days_before": 1, "at": "09:00"}]
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok)
        self.assertEqual(notes, ["0 new, 1 changed, 0 cancelled"])
        self.assertEqual(len(mailer.calls), 1)
        subject, calendar = mailer.calls[0][1], mailer.calls[0][4]
        self.assertTrue(subject.startswith("Zmena:"))
        self.assertIn("SEQUENCE:1", calendar[1])
        self.assertEqual(set(state["invites"]["jan"]["events"]), uids_before)  # uid stays the same

    def test_removed_type_sends_a_cancel(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            uid = next(iter(state["invites"]["jan"]["events"]))
            cfg["recipients"][0]["subscriptions"]["odpad"]["chorvatsky_grob"]["types"] = []
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok)
        self.assertEqual(notes, ["0 new, 0 changed, 1 cancelled"])
        self.assertEqual(mailer.calls[0][4][0], "CANCEL")
        self.assertEqual(state["invites"]["jan"]["events"][uid]["status"], "cancelled")
        self.assertEqual(state["invites"]["jan"]["events"][uid]["seq"], 1)

    def test_re_added_after_a_cancel_sends_a_request_with_a_higher_sequence(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)  # seq 0, sent
            sub = cfg["recipients"][0]["subscriptions"]["odpad"]["chorvatsky_grob"]
            sub["types"] = []
            invites.sync(cfg, state, mailer, NOW)  # seq 1, cancelled
            uid = next(iter(state["invites"]["jan"]["events"]))
            self.assertEqual(state["invites"]["jan"]["events"][uid]["seq"], 1)
            sub["types"] = ["bio"]
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok)
        self.assertEqual(notes, ["1 new, 0 changed, 0 cancelled"])
        self.assertEqual(mailer.calls[0][4][0], "REQUEST")
        self.assertIn("SEQUENCE:2", mailer.calls[0][4][1])
        self.assertEqual(state["invites"]["jan"]["events"][uid]["seq"], 2)
        self.assertEqual(state["invites"]["jan"]["events"][uid]["status"], "sent")

    def test_channel_removed_cancels_future_events(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            uid = next(iter(state["invites"]["jan"]["events"]))
            cfg["recipients"][0]["subscriptions"]["odpad"]["chorvatsky_grob"]["channels"] = ["email"]
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok)
        self.assertEqual(notes, ["0 new, 0 changed, 1 cancelled"])
        self.assertEqual(mailer.calls[0][4][0], "CANCEL")
        # the event is still in the future, so the cancelled record stays until it ages out
        self.assertEqual(state["invites"]["jan"]["events"][uid]["status"], "cancelled")

    def test_permission_removed_cancels_future_events(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            cfg["recipients"][0]["allowed"]["odpad"] = []
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertEqual(notes, ["0 new, 0 changed, 1 cancelled"])
        self.assertEqual(mailer.calls[0][4][0], "CANCEL")

    def test_disabled_recipient_cancels_future_events(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            cfg["recipients"][0]["enabled"] = False
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertEqual(notes, ["0 new, 0 changed, 1 cancelled"])
        self.assertEqual(mailer.calls[0][4][0], "CANCEL")

    def test_recipient_deleted_from_config_cancels_to_the_stored_email(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            cfg["recipients"] = []
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok)
        self.assertEqual(notes, ["0 new, 0 changed, 1 cancelled"])
        self.assertEqual(mailer.calls[0][0], "jan@example.com")
        self.assertEqual(mailer.calls[0][4][0], "CANCEL")
        # the event is still in the future, so the cancelled record stays until it ages out
        self.assertIn("jan", state["invites"])
        uid = next(iter(state["invites"]["jan"]["events"]))
        self.assertEqual(state["invites"]["jan"]["events"][uid]["status"], "cancelled")

    def test_email_changed_cancels_the_old_address_then_invites_the_new_one(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            cfg["recipients"][0]["email"] = "new@example.com"
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok)
        tos_methods = [(c[0], c[4][0]) for c in mailer.calls]
        self.assertIn(("jan@example.com", "CANCEL"), tos_methods)
        self.assertIn(("new@example.com", "REQUEST"), tos_methods)
        self.assertEqual(state["invites"]["jan"]["email"], "new@example.com")

    def test_email_changed_and_the_cancel_to_the_old_address_fails(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            cfg["recipients"][0]["email"] = "new@example.com"
            mailer.fail_to.add("jan@example.com")
            mailer.calls.clear()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertFalse(ok)
        self.assertEqual(mailer.calls, [])  # the new address never gets a REQUEST this run
        self.assertEqual(state["invites"]["jan"]["email"], "jan@example.com")  # unchanged, retried next run

    def test_past_events_within_keep_days_are_not_cancelled_and_stay_in_state(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {"invites": {"jan": {"email": "jan@example.com", "events": {
                "past-uid": {"seq": 0, "hash": "x", "status": "sent",
                             "start": (NOW - dt.timedelta(days=1)).isoformat(),
                             "minutes": 1, "summary": "Old event"}}}}}
            mailer = FakeMailer()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertEqual(notes, ["1 new, 0 changed, 0 cancelled"])  # only the new bio event is sent
        self.assertIn("past-uid", state["invites"]["jan"]["events"])
        self.assertFalse(any(c[4] and c[4][0] == "CANCEL" for c in mailer.calls))

    def test_past_events_older_than_keep_days_are_dropped_without_a_cancel(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {"invites": {"jan": {"email": "jan@example.com", "events": {
                "past-uid": {"seq": 0, "hash": "x", "status": "sent",
                             "start": (NOW - dt.timedelta(days=invites.KEEP_PAST_DAYS + 3)).isoformat(),
                             "minutes": 1, "summary": "Old event"}}}}}
            mailer = FakeMailer()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertNotIn("past-uid", state["invites"]["jan"]["events"])
        self.assertFalse(any(c[4] and c[4][0] == "CANCEL" for c in mailer.calls))

    def test_a_recipient_record_with_no_events_is_not_kept_in_state(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d, sub={"types": ["bio"], "channels": ["email"],  # no invite channel
                                          "reminders": [{"days_before": 1, "at": "18:00"}]})
            state = {}
            mailer = FakeMailer()
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertEqual(notes, ["0 new, 0 changed, 0 cancelled"])
        self.assertNotIn("jan", state.get("invites", {}))

    def test_a_failing_first_send_keeps_the_state_unchanged_for_a_retry(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            mailer.fail_to.add("jan@example.com")
            ok, notes = invites.sync(cfg, state, mailer, NOW)
            self.assertFalse(ok)
            self.assertNotIn("jan", state.get("invites", {}))
            mailer.fail_to.discard("jan@example.com")
            ok2, notes2 = invites.sync(cfg, state, mailer, NOW)
        self.assertTrue(ok2)
        self.assertIn("jan", state["invites"])

    def test_a_failing_update_leaves_the_previous_record_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            before = copy.deepcopy(state["invites"])
            cfg["recipients"][0]["subscriptions"]["odpad"]["chorvatsky_grob"]["reminders"] = [
                {"days_before": 1, "at": "09:00"}]
            mailer.fail_to.add("jan@example.com")
            ok, notes = invites.sync(cfg, state, mailer, NOW)
        self.assertFalse(ok)
        self.assertEqual(state["invites"], before)

    def test_organizer_uses_the_smtp_from_address(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            cfg["smtp"]["from"] = "Notifier <n@example.com>"
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
        self.assertIn("mailto:n@example.com", mailer.calls[0][4][1])

    def test_organizer_falls_back_to_the_admin_email(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            cfg["smtp"]["from"] = ""
            state = {}
            mailer = FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
        self.assertIn(f"mailto:{cfg['admin_email']}", mailer.calls[0][4][1])


if __name__ == "__main__":
    unittest.main()


class SyncOnlyAndNowTests(unittest.TestCase):
    def test_only_limits_the_sync_to_the_given_keys(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            add_recipient(cfg, "eva@example.com", dict(DEFAULT_SUB), rid="eva")
            mailer, state = FakeMailer(), {}
            invites.sync(cfg, state, mailer, NOW, only={"eva"})
        self.assertEqual(set(state["invites"]), {"eva"})
        self.assertTrue(mailer.calls)
        self.assertEqual({c[0] for c in mailer.calls}, {"eva@example.com"})

    def test_only_cancels_for_a_deleted_recipient(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            state, mailer = {}, FakeMailer()
            invites.sync(cfg, state, mailer, NOW)
            cfg["recipients"] = []
            mailer2 = FakeMailer()
            ok, notes = invites.sync(cfg, state, mailer2, NOW, only={"jan"})
        self.assertTrue(ok)
        self.assertTrue(mailer2.calls)
        self.assertTrue(all(c[4][0] == "CANCEL" for c in mailer2.calls))
        self.assertTrue(all(e["status"] == "cancelled" for e in state["invites"]["jan"]["events"].values()))

    def test_sync_now_takes_the_lock_and_saves_the_state(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            mailer = FakeMailer()
            with mock.patch.object(invites.core, "Mailer", return_value=mailer), \
                    mock.patch.object(invites.core, "Lock", wraps=invites.core.Lock) as lock:
                ok, notes = invites.sync_now(cfg, ["jan"], NOW)
            state = core.load_json(cfg["state_file"])
        self.assertTrue(ok)
        lock.assert_called_once_with(cfg["state_file"] + ".lock", wait=True)
        self.assertIn("jan", state["invites"])
        self.assertTrue(notes[0].endswith("0 cancelled"))

    def test_sync_now_trims_the_history_to_history_max(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            core.save_json(cfg["state_file"], {"history": [{"i": i} for i in range(core.HISTORY_MAX + 3)]})
            with mock.patch.object(invites.core, "Mailer", return_value=FakeMailer()):
                invites.sync_now(cfg, ["jan"], NOW)  # also appends one "invite" history entry
            state = core.load_json(cfg["state_file"])
        self.assertEqual(len(state["history"]), core.HISTORY_MAX)
        self.assertEqual(state["history"][-1]["channel"], "invite")

    def test_sync_now_without_now_uses_the_current_time(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_invite_cfg(d)
            with mock.patch.object(invites.core, "Mailer", return_value=FakeMailer()):
                ok, _ = invites.sync_now(cfg, ["nobody"])
            self.assertTrue(ok)
            self.assertEqual(core.load_json(cfg["state_file"]), {"invites": {}, "history": []})
