"""Unit tests for notifier/__main__.py (the hourly run entry point).

- core.Mailer.send and core.http_get are mocked: no real SMTP or network call happens.
- Every config.json and state.json lives in a tempfile.TemporaryDirectory.
"""

import contextlib
import datetime as dt
import io
import json
import os
import tempfile
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from notifier import core
from notifier import __main__ as cli
from tests._helpers import base_raw_config, write_config


def fake_http_get(url, timeout=30):
    if url.endswith(".pdf"):
        return b"pdf-bytes"
    if "push" in url:
        return b"ok"
    return b'<a href="/cal.pdf">kalendar</a>'


class Args:
    """A stand-in for argparse.Namespace with the attributes run()/main() read."""

    def __init__(self, **kw):
        self.now = kw.get("now")
        self.dry_run = kw.get("dry_run", False)
        self.test_mail = kw.get("test_mail", False)
        self.module = kw.get("module")
        self.force = kw.get("force")


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.http_patch = mock.patch("notifier.core.http_get", side_effect=fake_http_get)
        self.http_patch.start()
        self.addCleanup(self.http_patch.stop)
        self.sent = []
        self.mail_patch = mock.patch.object(
            core.Mailer, "send",
            side_effect=lambda to, s, b, html=None, calendar=None: self.sent.append((to, s, b)))
        self.mail_patch.start()
        self.addCleanup(self.mail_patch.stop)

    def _cfg(self, raw=None):
        path = write_config(self.tmp.name, raw)
        cfg = core.load_config(path)
        core.validate(cfg)
        return cfg

    def test_run_calls_enabled_module_and_writes_state(self):
        cfg = self._cfg()
        rc = cli.run(cfg, Args(now="2026-12-09T10:00"))
        self.assertEqual(rc, 0)
        state = core.load_json(cfg["state_file"])
        self.assertIn("last_run", state)
        self.assertIn("odpad", state["modules"])

    def test_run_skips_disabled_module(self):
        raw = base_raw_config()
        raw["modules"]["odpad"]["enabled"] = False
        cfg = self._cfg(raw)
        rc = cli.run(cfg, Args(now="2026-12-09T10:00"))
        self.assertEqual(rc, 0)
        state = core.load_json(cfg["state_file"])
        self.assertNotIn("odpad", state.get("modules", {}))

    def test_run_module_filter_runs_only_selected(self):
        cfg = self._cfg()
        rc = cli.run(cfg, Args(now="2026-12-09T10:00", module=["nonexistent"]))
        self.assertEqual(rc, 0)
        state = core.load_json(cfg["state_file"])
        self.assertNotIn("odpad", state.get("modules", {}))

    def test_run_force_parses_module_dot_word(self):
        cfg = self._cfg()
        captured = {}
        real_run = cli.MODULES["odpad"].run

        def spy_run(ctx):
            captured["force"] = set(ctx.force)
            return real_run(ctx)

        with mock.patch.dict(cli.MODULES, {"odpad": mock.Mock(run=spy_run,
                                                               key="odpad")}, clear=False):
            cli.run(cfg, Args(now="2026-12-09T10:00", force=["odpad.page", "odpad.tables"]))
        self.assertEqual(captured["force"], {"page", "tables"})

    def test_run_dry_run_does_not_write_state_or_push_kuma(self):
        cfg = self._cfg()
        before = core.load_json_or_empty(cfg["state_file"])
        with mock.patch("notifier.core.kuma_push") as kuma_push:
            cli.run(cfg, Args(now="2026-12-09T10:00", dry_run=True))
        kuma_push.assert_not_called()
        self.assertEqual(core.load_json_or_empty(cfg["state_file"]), before)

    def test_run_module_exception_is_caught_and_marks_not_ok(self):
        cfg = self._cfg()
        with mock.patch.dict(cli.MODULES, {"odpad": mock.Mock(
                run=mock.Mock(side_effect=RuntimeError("boom")), key="odpad")}, clear=False):
            rc = cli.run(cfg, Args(now="2026-12-09T10:00"))
        self.assertEqual(rc, 1)

    def test_run_test_mail_sends_and_returns_without_running_modules(self):
        cfg = self._cfg()
        rc = cli.run(cfg, Args(now="2026-12-09T10:00", test_mail=True))
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], cfg["admin_email"])
        state = core.load_json_or_empty(cfg["state_file"])
        self.assertEqual(state, {})  # no module ran, nothing written

    def test_run_pushes_kuma_with_ok_status(self):
        cfg = self._cfg()
        with mock.patch("notifier.core.kuma_push") as kuma_push:
            cli.run(cfg, Args(now="2026-12-09T10:00"))
        kuma_push.assert_called_once()
        args = kuma_push.call_args[0]
        self.assertTrue(args[1])  # ok flag
        self.assertTrue(args[2].startswith("OK:"))

    def test_run_calls_invites_sync_after_the_modules(self):
        cfg = self._cfg()
        with mock.patch("notifier.__main__.invites.sync",
                        return_value=(True, ["0 new, 0 changed, 0 cancelled"])) as sync:
            with mock.patch("notifier.core.kuma_push") as kuma_push:
                rc = cli.run(cfg, Args(now="2026-12-09T10:00"))
        self.assertEqual(rc, 0)
        sync.assert_called_once()
        args = sync.call_args[0]
        self.assertIs(args[0], cfg)
        self.assertEqual(args[3], dt.datetime(2026, 12, 9, 10, 0, tzinfo=ZoneInfo(cfg["timezone"])))
        self.assertIn("invites: 0 new, 0 changed, 0 cancelled", kuma_push.call_args[0][2])

    def test_run_with_a_module_filter_skips_invites_sync(self):
        cfg = self._cfg()
        with mock.patch("notifier.__main__.invites.sync") as sync:
            cli.run(cfg, Args(now="2026-12-09T10:00", module=["odpad"]))
        sync.assert_not_called()

    def test_run_invites_exception_is_caught_and_marks_not_ok(self):
        cfg = self._cfg()
        with mock.patch("notifier.__main__.invites.sync", side_effect=RuntimeError("boom")):
            with mock.patch("notifier.core.kuma_push") as kuma_push:
                rc = cli.run(cfg, Args(now="2026-12-09T10:00"))
        self.assertEqual(rc, 1)
        self.assertIn("invites: error: boom", kuma_push.call_args[0][2])

    def test_run_passes_the_shared_history_list_to_the_module_context(self):
        cfg = self._cfg()
        captured = {}
        real_run = cli.MODULES["odpad"].run

        def spy_run(ctx):
            result = real_run(ctx)  # the real module records its own admin_mail of a failed table refresh
            captured["history"] = list(ctx.history)
            return result

        with mock.patch.dict(cli.MODULES, {"odpad": mock.Mock(run=spy_run, key="odpad")}, clear=False):
            cli.run(cfg, Args(now="2026-12-09T10:00"))
        state = core.load_json(cfg["state_file"])
        self.assertEqual(captured["history"], state["history"])  # the same list ends up in state.json
        self.assertTrue(state["history"])

    def test_run_keeps_the_history_recorded_during_the_run(self):
        cfg = self._cfg()

        def spy_run(ctx):
            ctx.admin_mail("Subject", "Body")
            return True, []

        with mock.patch.dict(cli.MODULES, {"odpad": mock.Mock(run=spy_run, key="odpad")}, clear=False):
            cli.run(cfg, Args(now="2026-12-09T10:00"))
        state = core.load_json(cfg["state_file"])
        self.assertEqual(len(state["history"]), 1)
        self.assertEqual(state["history"][0]["channel"], "admin")
        self.assertTrue(state["history"][0]["ok"])

    def test_run_trims_history_down_to_history_max(self):
        cfg = self._cfg()
        core.save_json(cfg["state_file"], {"history": [{"i": i} for i in range(core.HISTORY_MAX + 10)]})
        with mock.patch.dict(cli.MODULES, {"odpad": mock.Mock(run=mock.Mock(return_value=(True, [])),
                                                               key="odpad")}, clear=False):
            cli.run(cfg, Args(now="2026-12-09T10:00"))
        state = core.load_json(cfg["state_file"])
        self.assertEqual(len(state["history"]), core.HISTORY_MAX)
        self.assertEqual(state["history"][-1], {"i": core.HISTORY_MAX + 9})

    def test_run_pushes_kuma_with_down_status_on_failure(self):
        cfg = self._cfg()
        with mock.patch.dict(cli.MODULES, {"odpad": mock.Mock(
                run=mock.Mock(return_value=(False, ["fail"])), key="odpad")}, clear=False):
            with mock.patch("notifier.core.kuma_push") as kuma_push:
                rc = cli.run(cfg, Args(now="2026-12-09T10:00"))
        self.assertEqual(rc, 1)
        self.assertFalse(kuma_push.call_args[0][1])
        self.assertTrue(kuma_push.call_args[0][2].startswith("ERROR:"))


class ListDatesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = write_config(self.tmp.name)
        self.cfg = core.load_config(path)

    def test_lists_dates_for_known_recipient(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.list_dates(self.cfg, "jan@example.com", 60)
        self.assertEqual(rc, 0)
        self.assertIn("F26", buf.getvalue())

    def test_unknown_recipient_errors_on_stderr(self):
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            rc = cli.list_dates(self.cfg, "nope@example.com", 60)
        self.assertEqual(rc, 1)
        self.assertIn("No recipient", buf.getvalue())


class MainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.http_patch = mock.patch("notifier.core.http_get", side_effect=fake_http_get)
        self.http_patch.start()
        self.addCleanup(self.http_patch.stop)
        self.mail_patch = mock.patch.object(core.Mailer, "send")
        self.mail_patch.start()
        self.addCleanup(self.mail_patch.stop)
        # main() calls core.setup_logging(), which appends a handler to the shared logger
        # on every call: restore the handler list so tests do not pile up duplicate handlers.
        handlers_before = list(core.log.handlers)
        self.addCleanup(lambda: core.log.handlers.__setitem__(slice(None), handlers_before))

    def _argv(self, *extra):
        path = write_config(self.tmp.name)
        return ["notifier", "-c", path, *extra]

    def test_missing_config_file_returns_2(self):
        with mock.patch("sys.argv", ["notifier", "-c", os.path.join(self.tmp.name, "nope.json")]):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                rc = cli.main()
        self.assertEqual(rc, 2)
        self.assertIn("does not exist", buf.getvalue())

    def test_list_option_prints_and_returns(self):
        with mock.patch("sys.argv", self._argv("--list", "jan@example.com")):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main()
        self.assertEqual(rc, 0)
        self.assertIn("F26", buf.getvalue())

    def test_normal_run_returns_0(self):
        with mock.patch("sys.argv", self._argv("--now", "2026-12-09T10:00")):
            rc = cli.main()
        self.assertEqual(rc, 0)

    def test_invalid_config_validation_raises_system_exit(self):
        raw = base_raw_config()
        raw["admin_email"] = ""
        path = write_config(self.tmp.name, raw)
        with mock.patch("sys.argv", ["notifier", "-c", path]):
            with self.assertRaises(SystemExit):
                cli.main()

    def test_unexpected_exception_pushes_kuma_down_and_returns_1(self):
        with mock.patch("sys.argv", self._argv("--now", "2026-12-09T10:00")):
            with mock.patch("notifier.__main__.run", side_effect=RuntimeError("boom")):
                with mock.patch("notifier.core.kuma_push") as kuma_push:
                    rc = cli.main()
        self.assertEqual(rc, 1)
        kuma_push.assert_called_once()
        self.assertFalse(kuma_push.call_args[0][1])

    def test_dry_run_exception_does_not_push_kuma(self):
        with mock.patch("sys.argv", self._argv("--now", "2026-12-09T10:00", "--dry-run")):
            with mock.patch("notifier.__main__.run", side_effect=RuntimeError("boom")):
                with mock.patch("notifier.core.kuma_push") as kuma_push:
                    rc = cli.main()
        self.assertEqual(rc, 1)
        kuma_push.assert_not_called()


if __name__ == "__main__":
    unittest.main()
