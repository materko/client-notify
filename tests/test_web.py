"""Unit tests for notifier/web.py (the web UI, driven directly through the WSGI app() callable).

- notifier/web.py reads its configuration (CONFIG, ADMIN_GROUP, USER_GROUP, ...) from
  environment variables at import time, so every test sets the env vars first and then
  reloads the module with importlib.reload().
- core.Mailer.send is mocked: no real SMTP connection is made.
- Every config.json lives in a tempfile.TemporaryDirectory.
"""

import datetime as dt
import hashlib
import importlib
import io
import json
import os
import tempfile
import unittest
import urllib.parse
from unittest import mock
from zoneinfo import ZoneInfo

from notifier import core

import notifier.web as web
from tests._helpers import FIXTURES

TZ = ZoneInfo("Europe/Bratislava")
MIN_CAL_FILE = os.path.join(FIXTURES, "calendar_data_min.json")


def reload_web(**env):
    """Set environment variables and reload notifier.web so its module-level constants
    (CONFIG, ADMIN_GROUP, USER_GROUP, TRUSTED_NETS, DATA_DIR, ...) pick them up."""
    for k in ("NOTIFIER_CONFIG", "NOTIFIER_ADMIN_GROUP", "NOTIFIER_USER_GROUP",
              "NOTIFIER_LISTEN", "NOTIFIER_TRUSTED_NETS"):
        os.environ.pop(k, None)
    os.environ.update(env)
    importlib.reload(web)
    return web


class WebTestCase(unittest.TestCase):
    """Base class: a fresh temp config dir and a reloaded web module per test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config_path = os.path.join(self.tmp.name, "config.json")
        self.web = reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_ADMIN_GROUP="admins",
                              NOTIFIER_USER_GROUP="")
        self.sent = []
        self.sent_html = []  # the html argument of every sent mail
        # core.Mailer.send is replaced by a plain Mock on the class: accessing it through an
        # instance does not bind self (Mock is not a descriptor), so the side effect takes
        # only the call's own arguments (to, subject, body, html), not self.
        patcher = mock.patch.object(core.Mailer, "send",
                                    side_effect=lambda to, s, b, html=None: (self.sent.append((to, s, b)), self.sent_html.append(html)))
        self.send_mock = patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, method, path, user="eva", groups="", form=None, query="", remote_addr="172.18.0.2", email=None):
        env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
               "HTTP_REMOTE_USER": user, "HTTP_REMOTE_GROUPS": groups,
               "HTTP_REMOTE_EMAIL": email if email is not None else (f"{user}@example.com" if user else ""),
               "HTTP_REMOTE_NAME": user.title() if user else "", "REMOTE_ADDR": remote_addr}
        if method == "POST":
            form = dict(form) if form is not None else {}
            form.setdefault("csrf", self.web.csrf_token(user))
            data = urllib.parse.urlencode(form).encode()
            env["CONTENT_LENGTH"] = str(len(data))
            env["wsgi.input"] = io.BytesIO(data)
        out = {}
        body = b"".join(self.web.app(env, lambda status, headers: out.update(
            status=status, headers=dict(headers))))
        return out["status"], out["headers"].get("Location", ""), body.decode("utf-8")

    def write_raw_config(self, raw):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False)

    def read_raw_config(self):
        with open(self.config_path, encoding="utf-8") as f:
            return json.load(f)


# -------------------------------------------------------------------- config

class ReadWriteConfigTests(WebTestCase):
    def test_read_raw_without_file_gives_default_config(self):
        raw = self.web.read_raw()
        self.assertEqual(raw["recipients"], [])
        self.assertIn("odpad", raw["modules"])

    def test_read_raw_assigns_ids_and_default_subscriptions(self):
        self.write_raw_config({"recipients": [{"email": "a@b.cd"}]})
        raw = self.web.read_raw()
        self.assertTrue(raw["recipients"][0]["id"])
        self.assertEqual(raw["recipients"][0]["subscriptions"], {})

    def test_write_raw_round_trips(self):
        raw = self.web.read_raw()
        raw["admin_email"] = "admin@example.com"
        self.web.write_raw(raw)
        self.assertEqual(self.read_raw_config()["admin_email"], "admin@example.com")

    def test_config_lock_is_usable_as_context_manager(self):
        with self.web.config_lock():
            pass  # must not raise (fcntl is None on Windows: see core.Lock)

    def test_resolved_fills_module_settings(self):
        cfg = self.web.resolved(self.web.read_raw())
        self.assertTrue(os.path.isabs(
            cfg["modules"]["odpad"]["features"]["chorvatsky_grob"]["calendar_file"]))

    def test_find_by_id_and_email(self):
        raw = {"recipients": [{"id": "x1", "email": "jan@example.com"}]}
        self.assertEqual(self.web.find(raw, rid="x1")["email"], "jan@example.com")
        self.assertEqual(self.web.find(raw, email="jan@example.com")["id"], "x1")
        self.assertIsNone(self.web.find(raw, rid="nope"))
        self.assertIsNone(self.web.find(raw, email="eva@example.com"))

    def test_find_by_email_ignores_case_and_spaces(self):
        raw = {"recipients": [{"id": "x1", "email": "Jan@Example.com"}]}
        self.assertEqual(self.web.find(raw, email=" jan@example.COM ")["id"], "x1")

    def test_find_with_empty_email_finds_nothing(self):
        raw = {"recipients": [{"id": "x1", "email": ""}]}
        self.assertIsNone(self.web.find(raw, email=""))

    def test_login_of(self):
        self.assertEqual(self.web.login_of({"login_email": "l@x.sk", "email": "n@x.sk"}), "l@x.sk")
        self.assertEqual(self.web.login_of({"email": "n@x.sk"}), "n@x.sk")  # older record
        self.assertEqual(self.web.login_of({}), "")

    def test_find_by_login_email_not_by_notification_email(self):
        raw = {"recipients": [{"id": "x1", "login_email": "jan@example.com", "email": "notify@example.com"}]}
        self.assertEqual(self.web.find(raw, email="JAN@example.com")["id"], "x1")
        self.assertIsNone(self.web.find(raw, email="notify@example.com"))

    def test_find_ignores_the_old_username_field(self):
        raw = {"recipients": [{"id": "x1", "username": "jan", "email": "jan@example.com"}]}
        self.assertIsNone(self.web.find(raw, email="jan"))

    def test_same_email(self):
        self.assertTrue(self.web.same_email("A@B.cd", "a@b.CD "))
        self.assertFalse(self.web.same_email("a@b.cd", "x@b.cd"))
        self.assertFalse(self.web.same_email("", ""))
        self.assertFalse(self.web.same_email(None, "a@b.cd"))

    def test_email_taken_skips_the_own_record(self):
        raw = {"recipients": [{"id": "x1", "email": "jan@example.com"}, {"id": "x2", "email": "eva@example.com"}]}
        self.assertEqual(self.web.email_taken(raw, "JAN@example.com")["id"], "x1")
        self.assertIsNone(self.web.email_taken(raw, "jan@example.com", "x1"))
        self.assertEqual(self.web.email_taken(raw, "jan@example.com", "x2")["id"], "x1")
        self.assertIsNone(self.web.email_taken(raw, "nobody@example.com"))

    def test_web_secret_created_once_and_reused(self):
        s1 = self.web.web_secret()
        s2 = self.web.web_secret()
        self.assertEqual(s1, s2)
        self.assertEqual(len(s1), 64)  # token_hex(32)

    def test_csrf_token_depends_on_user(self):
        t1 = self.web.csrf_token("jan")
        t2 = self.web.csrf_token("eva")
        t3 = self.web.csrf_token("jan")
        self.assertEqual(t1, t3)
        self.assertNotEqual(t1, t2)

    def test_enabled_modules_filters_disabled(self):
        cfg = self.web.resolved(self.web.read_raw())
        cfg["modules"]["odpad"]["enabled"] = False
        self.assertEqual(self.web.enabled_modules(cfg), [])

    def test_prefix(self):
        self.assertEqual(self.web.prefix("odpad"), "m_odpad_")


# ------------------------------------------------------------------ identity

class IdentityTests(WebTestCase):
    def test_parses_headers(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan", "HTTP_REMOTE_EMAIL": "jan@example.com",
                                   "HTTP_REMOTE_NAME": "Ján", "HTTP_REMOTE_GROUPS": "admins, odpad"})
        self.assertEqual(ident.user, "jan")
        self.assertEqual(ident.groups, ["admins", "odpad"])
        self.assertTrue(ident.admin)
        self.assertTrue(ident.allowed)

    def test_empty_user_group_allows_everyone(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "x", "HTTP_REMOTE_GROUPS": "nothing"})
        self.assertTrue(ident.allowed)

    def test_restricted_user_group_denies_outsiders(self):
        reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_ADMIN_GROUP="admins",
                   NOTIFIER_USER_GROUP="odpad")
        ident = self.web.Identity({"HTTP_REMOTE_USER": "x", "HTTP_REMOTE_GROUPS": "other"})
        self.assertFalse(ident.allowed)
        ident2 = self.web.Identity({"HTTP_REMOTE_USER": "x", "HTTP_REMOTE_GROUPS": "odpad"})
        self.assertTrue(ident2.allowed)


class TrustedTests(WebTestCase):
    def test_no_trusted_nets_means_everyone_trusted(self):
        self.assertTrue(self.web.trusted({"REMOTE_ADDR": "8.8.8.8"}))

    def test_trusted_nets_restrict_access(self):
        reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_TRUSTED_NETS="172.18.0.0/16")
        self.assertTrue(self.web.trusted({"REMOTE_ADDR": "172.18.0.5"}))
        self.assertFalse(self.web.trusted({"REMOTE_ADDR": "8.8.8.8"}))

    def test_invalid_remote_addr_is_not_trusted(self):
        reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_TRUSTED_NETS="172.18.0.0/16")
        self.assertFalse(self.web.trusted({"REMOTE_ADDR": "not-an-ip"}))


# ----------------------------------------------------------------------- html

class PageAndFormHtmlTests(WebTestCase):
    def test_page_shows_admin_links_only_for_admin(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "morky", "HTTP_REMOTE_GROUPS": "admins"})
        html = self.web.page(ident, "Title", "<p>body</p>", msg="hello", errors=["bad"])
        self.assertIn("Používatelia", html)
        self.assertIn("hello", html)
        self.assertIn("bad", html)

    def test_page_hides_admin_links_for_plain_user(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_GROUPS": ""})
        html = self.web.page(ident, "Title", "<p>body</p>")
        self.assertNotIn("Používatelia", html)

    def test_page_is_responsive_and_has_dark_mode(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_GROUPS": ""})
        html = self.web.page(ident, "Title", "<p>body</p>")
        self.assertIn('name="viewport"', html)
        self.assertIn("prefers-color-scheme:dark", html)
        self.assertIn("@media (max-width:640px)", html)
        self.assertIn("<main>", html)

    def test_page_marks_admin_badge_and_alert_roles(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "morky", "HTTP_REMOTE_GROUPS": "admins"})
        html = self.web.page(ident, "Title", "", msg="ok", errors=["bad"])
        self.assertIn("<b>admin</b>", html)
        self.assertIn('role="status"', html)
        self.assertIn('role="alert"', html)

    def test_recipient_form_has_action_bar_with_secondary_test_button(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_GROUPS": ""})
        html = self.web.recipient_form(ident, self.web.read_raw(), {"email": "a@b.cd"}, admin_view=False)
        self.assertIn('<div class="actions">', html)
        self.assertIn('class="secondary" formaction="/test-mail"', html)

    def test_users_table_has_labels_for_mobile_cards(self):
        self.write_raw_config({"recipients": [{"id": "u1", "email": "a@b.cd", "subscriptions": {}}]})
        status, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn('<table class="list users">', body)
        self.assertIn('data-label="E-mail"', body)
        self.assertIn('class="danger"', body)

    def test_add_user_form_keeps_hidden_input_outside_the_card(self):
        status, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertRegex(body, r'action="/admin/users/add"><input type="hidden"[^>]*><fieldset><legend>Nový používateľ</legend>')

    def test_upcoming_table_keeps_date_place_and_source_on_one_line(self):
        self.assertIn("@media (min-width:641px){td.nw{white-space:nowrap}}", self.web.CSS)
        item = {"date": dt.date(2026, 12, 10), "place": "Zohor", "place_color": "#7c3aed", "what": "Plast",
                "color": "#facc15", "source": "PDF", "module": "Vývoz odpadu"}
        with mock.patch.object(self.web, "upcoming_items", return_value=[item]), \
                mock.patch.object(self.web.core, "recipient_errors", return_value=[]):
            html = self.web.upcoming(self.web.read_raw(), {"subscriptions": {"odpad": {}}})
        self.assertIn('<td data-label="Dátum" class="nw">štvrtok 10.12.2026</td>', html)
        self.assertIn('<td data-label="Kde" class="nw"><span class="pill" style="--c:#7c3aed">Zohor</span></td>', html)
        self.assertIn('<span class="what"><span class="dot" style="--c:#facc15" aria-hidden="true"></span>Plast</span>', html)
        self.assertIn('<small class="muted">Vývoz odpadu</small>', html)
        self.assertIn('<td data-label="Zdroj" class="nw muted">PDF</td>', html)

    def test_upcoming_table_shows_the_module_when_the_place_is_empty(self):
        item = {"date": dt.date(2026, 12, 10), "place": "", "place_color": "", "what": "X",
                "color": "", "source": "", "module": "Modul"}
        with mock.patch.object(self.web, "upcoming_items", return_value=[item]), \
                mock.patch.object(self.web.core, "recipient_errors", return_value=[]):
            html = self.web.upcoming(self.web.read_raw(), {"subscriptions": {"odpad": {}}})
        self.assertIn('<span class="pill" style="--c:#637069">Modul</span>', html)
        self.assertNotIn('class="dot"', html)

    def test_css_clears_the_floated_legend_for_every_following_element(self):
        self.assertIn("legend~*{clear:both}", self.web.CSS)

    def test_admin_page_has_menu_toggle_before_nav(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "morky", "HTTP_REMOTE_GROUPS": "admins"})
        html = self.web.page(ident, "Title", "<p>body</p>")
        self.assertIn('<input type="checkbox" id="navt" class="navt" hidden>', html)
        self.assertIn('<label for="navt" class="navbtn" aria-label="Menu" title="Menu">☰</label>', html)
        who = html.index('<span class="who">')
        navt = html.index('id="navt"')
        nav = html.index('<nav class="nav"')
        self.assertLess(who, navt)
        self.assertLess(navt, nav)

    def test_non_admin_page_has_no_menu_toggle(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_GROUPS": ""})
        html = self.web.page(ident, "Title", "<p>body</p>")
        self.assertNotIn('id="navt"', html)
        self.assertNotIn('class="navbtn"', html)

    def test_css_navbtn_hidden_by_default_and_toggle_rules_in_mobile_block(self):
        css = self.web.CSS
        mobile_start = css.index("@media (max-width:640px){")
        self.assertIn(".navbtn{display:none}", css)
        self.assertLess(css.index(".navbtn{display:none}"), mobile_start)
        mobile = css[mobile_start:]
        self.assertIn(".navt:checked+.navbtn{background:var(--brand-soft);color:var(--brand)}", mobile)
        self.assertIn(".navt~.nav{display:none}.navt:checked~.nav{display:flex;padding:.3rem 0 .2rem;"
                      "border-top:1px solid var(--line)}", mobile)
        self.assertIn(".navbtn{order:3;display:grid;place-items:center;width:44px;height:44px;", mobile)
        self.assertIn(".navt~.nav a{padding:.75rem .8rem;border-radius:10px}", mobile)

    def test_css_nav_has_header_order_and_is_no_longer_masked_on_mobile(self):
        css = self.web.CSS
        self.assertIn(".nav{order:1;display:flex;gap:.3rem;overflow-x:auto;scrollbar-width:none}", css)
        self.assertIn(".who{order:2;margin-left:auto;color:var(--muted);font-size:.88rem;white-space:nowrap}", css)
        self.assertNotIn(".tab-bar,.nav{", css)
        self.assertIn(".tab-bar{-webkit-mask-image:linear-gradient(90deg,#000 80%,transparent);"
                      "mask-image:linear-gradient(90deg,#000 80%,transparent)}", css)


class NavLinksTests(WebTestCase):
    def ident(self, admin):
        return self.web.Identity({"HTTP_REMOTE_USER": "x", "HTTP_REMOTE_GROUPS": "admins" if admin else ""})

    def test_user_gets_only_own_settings_marked(self):
        html = self.web.nav_links(self.ident(False), "Moje nastavenia")
        self.assertEqual(html, '<a href="/" class="on" aria-current="page">Moje nastavenia</a>')

    def test_admin_users_page_marks_users_link(self):
        html = self.web.nav_links(self.ident(True), "Upraviť používateľa a@b.cd")
        self.assertIn('<a href="/admin/users" class="on" aria-current="page">Používatelia</a>', html)
        self.assertIn('<a href="/">Moje nastavenia</a>', html)
        self.assertIn('<a href="/admin/settings">Nastavenia</a>', html)

    def test_admin_settings_page_marks_settings_link(self):
        html = self.web.nav_links(self.ident(True), "Nastavenia")
        self.assertIn('<a href="/admin/settings" class="on" aria-current="page">Nastavenia</a>', html)
        self.assertEqual(html.count('class="on"'), 1)

    def test_error_page_marks_own_settings(self):
        html = self.web.nav_links(self.ident(True), "Chyba")
        self.assertIn('<a href="/" class="on" aria-current="page">', html)

    def test_admin_gets_a_logy_link(self):
        html = self.web.nav_links(self.ident(True), "Moje nastavenia")
        self.assertIn('<a href="/admin/logs">Logy</a>', html)

    def test_non_admin_has_no_logy_link(self):
        html = self.web.nav_links(self.ident(False), "Moje nastavenia")
        self.assertNotIn("Logy", html)

    def test_logy_page_marks_the_logy_link(self):
        html = self.web.nav_links(self.ident(True), "Logy")
        self.assertIn('<a href="/admin/logs" class="on" aria-current="page">Logy</a>', html)
        self.assertIn('<a href="/">Moje nastavenia</a>', html)


class PageAndFormHtmlMoreTests(WebTestCase):
    def test_recipient_form_admin_view_has_editable_email_and_no_username(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "morky", "HTTP_REMOTE_GROUPS": "admins"})
        raw = self.web.read_raw()
        html = self.web.recipient_form(ident, raw, {"id": "x", "email": "a@b.cd"}, admin_view=True)
        self.assertNotIn('name="username"', html)
        self.assertIn('<input type="email" name="login_email" required value="a@b.cd">', html)
        self.assertIn('<input type="email" name="email" required value="a@b.cd">', html)
        self.assertIn("Vývoz odpadu", html)  # the odpad module fieldset

    def test_recipient_form_user_view_shows_the_login_email_read_only(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_EMAIL": "Eva@Example.com",
                                   "HTTP_REMOTE_GROUPS": ""})
        raw = self.web.read_raw()
        html = self.web.recipient_form(ident, raw, {"id": "x", "login_email": "eva@example.com",
                                                    "email": "notify@example.com"}, admin_view=False)
        self.assertIn('<input type="email" disabled value="eva@example.com">', html)
        self.assertNotIn('<input type="email" readonly', html)
        self.assertIn("nedá sa zmeniť", html)
        self.assertNotIn('name="login_email"', html)
        self.assertIn('<input type="email" name="email" required value="notify@example.com">', html)

    def test_recipient_form_user_view_defaults_the_notification_email_to_the_login(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_EMAIL": "eva@example.com",
                                   "HTTP_REMOTE_GROUPS": ""})
        html = self.web.recipient_form(ident, self.web.read_raw(), {"id": "x"}, admin_view=False)
        self.assertIn('<input type="email" name="email" required value="eva@example.com">', html)

    def test_recipient_form_user_view_has_no_username_field(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_GROUPS": ""})
        raw = self.web.read_raw()
        html = self.web.recipient_form(ident, raw, {"id": "x", "email": "a@b.cd"}, admin_view=False)
        self.assertNotIn('name="username"', html)

    def test_upcoming_rows_and_upcoming_empty_without_subscription(self):
        raw = self.web.read_raw()
        r = {"email": "a@b.cd", "subscriptions": {}}
        self.assertEqual(self.web.upcoming_rows(self.web.resolved(raw), r, 30), [])
        self.assertEqual(self.web.upcoming(raw, r), "")

    def test_upcoming_shows_none_message_when_nothing_scheduled(self):
        raw = self.web.read_raw()
        r = {"email": "a@b.cd", "subscriptions": {"odpad": {"chorvatsky_grob": {
            "types": ["papier_1100l"], "reminders": [{"days_before": 1, "at": "18:00"}]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}
        html = self.web.upcoming(raw, r, days=1)
        self.assertIn("Žiadne termíny", html)


# ----------------------------------------------------------------------- forms

class RecipientFromFormTests(WebTestCase):
    def test_parses_contact_fields_and_subscription(self):
        cfg = self.web.resolved(self.web.read_raw())
        old = {"allowed": {"odpad": ["chorvatsky_grob"]}}
        form = {"email": "a@b.cd", "name": "Ann", "enabled": "on",
                "m_odpad_chorvatsky_grob_type_bio": "on",
                "m_odpad_chorvatsky_grob_collection_at": "05:00"}
        r = self.web.recipient_from_form(form, old, cfg, admin_view=False)
        self.assertEqual(r["email"], "a@b.cd")
        self.assertTrue(r["enabled"])
        self.assertEqual(r["subscriptions"]["odpad"]["chorvatsky_grob"]["types"], ["bio"])

    def test_admin_view_drops_the_old_username(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = self.web.recipient_from_form({"email": "a@b.cd", "username": "jan"}, {"username": "old"}, cfg,
                                         admin_view=True)
        self.assertNotIn("username", r)

    def test_form_email_is_lower_case(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = self.web.recipient_from_form({"email": " Jan@Example.COM ", "login_email": " L@X.sk"}, {}, cfg,
                                         admin_view=True)
        self.assertEqual((r["email"], r["login_email"]), ("jan@example.com", "l@x.sk"))

    def test_admin_form_without_login_keeps_the_old_login(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = self.web.recipient_from_form({"email": "n@x.sk"}, {"email": "old@x.sk"}, cfg, admin_view=True)
        self.assertEqual((r["login_email"], r["email"]), ("old@x.sk", "n@x.sk"))

    def test_user_form_ignores_the_login_email_field(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = self.web.recipient_from_form({"email": "n@x.sk", "login_email": "hack@x.sk"},
                                         {"login_email": "eva@x.sk"}, cfg, admin_view=False)
        self.assertEqual(r["login_email"], "eva@x.sk")

    def test_non_admin_view_ignores_username_field(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = self.web.recipient_from_form({"email": "a@b.cd", "username": "jan"}, {}, cfg, admin_view=False)
        self.assertNotIn("username", r)

    def test_unchecked_module_removes_subscription(self):
        cfg = self.web.resolved(self.web.read_raw())
        old = {"subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"]}}},
               "allowed": {"odpad": ["chorvatsky_grob"]}}
        r = self.web.recipient_from_form({"email": "a@b.cd"}, old, cfg, admin_view=False)
        self.assertEqual(r["subscriptions"], {})

    def test_write_secret_file_round_trip(self):
        path = os.path.join(self.tmp.name, "sub", "secret")
        self.web.write_secret_file(path, "hello")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "hello")


# -------------------------------------------------------------------- calendar

class UsesCalendarTests(WebTestCase):
    def test_true_when_a_subscription_has_the_calendar_channel(self):
        r = {"subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["calendar"]}}}}
        self.assertTrue(self.web.uses_calendar(r))

    def test_false_with_email_channel_only(self):
        r = {"subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["email"]}}}}
        self.assertFalse(self.web.uses_calendar(r))

    def test_false_without_any_subscription(self):
        self.assertFalse(self.web.uses_calendar({}))


class NewCalendarTokenTests(WebTestCase):
    def test_returns_a_fresh_random_token_each_time(self):
        t1, t2 = self.web.new_calendar_token(), self.web.new_calendar_token()
        self.assertNotEqual(t1, t2)
        self.assertTrue(t1)


class FindByTokenTests(WebTestCase):
    def test_finds_the_recipient_with_the_matching_token(self):
        raw = {"recipients": [{"id": "a", "calendar_token": "tok1"}, {"id": "b", "calendar_token": "tok2"}]}
        self.assertEqual(self.web.find_by_token(raw, "tok2")["id"], "b")

    def test_unknown_token_returns_none(self):
        raw = {"recipients": [{"id": "a", "calendar_token": "tok1"}]}
        self.assertIsNone(self.web.find_by_token(raw, "nope"))

    def test_recipient_without_a_token_never_matches_an_empty_guess(self):
        raw = {"recipients": [{"id": "a"}]}
        self.assertIsNone(self.web.find_by_token(raw, ""))


class CalendarUrlTests(WebTestCase):
    def test_uses_the_configured_web_url(self):
        cfg = {"web_url": "https://cn.example.com/"}
        url = self.web.calendar_url(cfg, None, {"calendar_token": "tok123"})
        self.assertEqual(url, "https://cn.example.com/cal/tok123.ics")

    def test_falls_back_to_the_identity_base_url_without_web_url(self):
        cfg = {"web_url": ""}
        ident = self.web.Identity({"HTTP_X_FORWARDED_PROTO": "https", "HTTP_HOST": "cn.example.com"})
        url = self.web.calendar_url(cfg, ident, {"calendar_token": "tok123"})
        self.assertEqual(url, "https://cn.example.com/cal/tok123.ics")


class CalendarEventsTests(WebTestCase):
    def _cfg(self):
        raw = self.web.read_raw()
        raw["modules"]["odpad"]["features"]["chorvatsky_grob"]["calendar_file"] = MIN_CAL_FILE
        return self.web.resolved(raw)

    def test_disabled_recipient_gives_no_events(self):
        cfg = self._cfg()
        r = {"id": "x", "email": "a@b.cd", "enabled": False,
             "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["calendar"],
                 "reminders": [{"days_before": 1, "at": "18:00"}]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}
        self.assertEqual(self.web.calendar_events(cfg, r, dt.datetime(2026, 12, 1, tzinfo=TZ)), [])

    def test_allowed_feature_events_get_a_recipient_specific_uid_suffix(self):
        cfg = self._cfg()
        r = {"id": "x1", "email": "jan@example.com", "enabled": True,
             "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["calendar"],
                 "reminders": [{"days_before": 1, "at": "18:00"}]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}
        events = self.web.calendar_events(cfg, r, dt.datetime(2026, 12, 1, tzinfo=TZ))
        self.assertEqual(len(events), 1)
        suffix = hashlib.sha256(core.recipient_key(r).encode()).hexdigest()[:12]
        self.assertTrue(events[0]["uid"].endswith(f"-{suffix}@{core.APP_NAME}"))

    def test_not_allowed_feature_is_skipped(self):
        cfg = self._cfg()
        r = {"id": "x1", "email": "jan@example.com", "enabled": True,
             "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["calendar"],
                 "reminders": [{"days_before": 1, "at": "18:00"}]}}},
             "allowed": {"odpad": []}}
        events = self.web.calendar_events(cfg, r, dt.datetime(2026, 12, 1, tzinfo=TZ))
        self.assertEqual(events, [])

    def test_disabled_module_is_skipped(self):
        cfg = self._cfg()
        cfg["modules"]["odpad"]["enabled"] = False
        r = {"id": "x1", "email": "jan@example.com", "enabled": True,
             "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["calendar"],
                 "reminders": [{"days_before": 1, "at": "18:00"}]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}
        events = self.web.calendar_events(cfg, r, dt.datetime(2026, 12, 1, tzinfo=TZ))
        self.assertEqual(events, [])


class CalendarFeedTests(WebTestCase):
    def test_unknown_token_raises_404(self):
        raw = self.web.read_raw()
        with self.assertRaises(self.web.Response) as cm:
            self.web.calendar_feed(raw, "nope")
        self.assertEqual(cm.exception.status, "404 Not Found")

    def test_known_token_returns_ics_text_naming_the_recipient(self):
        self.write_raw_config({"admin_email": "admin@example.com", "recipients": [
            {"id": "x1", "email": "jan@example.com", "name": "Ján", "enabled": True,
             "calendar_token": "tok123", "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["calendar"],
                 "reminders": [{"days_before": 1, "at": "18:00"}]}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}]})
        raw = self.web.read_raw()
        text = self.web.calendar_feed(raw, "tok123")
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        self.assertIn("Ján", text)


class CalendarHtmlTests(WebTestCase):
    def test_empty_without_the_calendar_channel(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan"})
        raw = self.web.read_raw()
        r = {"id": "x", "subscriptions": {
            "odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["email"]}}}}
        self.assertEqual(self.web.calendar_html(ident, raw, r, False), "")

    def test_empty_without_a_token_even_with_the_calendar_channel(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan"})
        raw = self.web.read_raw()
        r = {"id": "x", "subscriptions": {
            "odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["calendar"]}}}}
        self.assertEqual(self.web.calendar_html(ident, raw, r, False), "")

    def test_shows_the_link_the_webcal_link_and_the_new_link_form(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan"})
        raw = self.web.read_raw()
        raw["web_url"] = "https://cn.example.com/"
        r = {"id": "x1", "calendar_token": "tok123", "subscriptions": {
            "odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["calendar"]}}}}
        html = self.web.calendar_html(ident, raw, r, False)
        self.assertIn("https://cn.example.com/cal/tok123.ics", html)
        self.assertIn("webcal://cn.example.com/cal/tok123.ics", html)
        self.assertIn('<button type="submit" class="secondary" form="calnew">', html)
        self.assertNotIn("<form", html)  # the panel is inside the main form, forms must not nest

    def test_calendar_form_is_a_separate_form_with_a_confirm(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan"})
        html = self.web.calendar_form(ident, {"id": "x1"}, True)
        self.assertTrue(html.startswith('<form id="calnew" method="post" action="/calendar/new"'))
        self.assertIn("confirm(", html)
        self.assertIn('name="id" value="x1"', html)
        self.assertIn('name="admin_view" value="1"', html)
        self.assertIn('name="csrf"', html)


# ---------------------------------------------------------------------- push

class UsesPushTests(WebTestCase):
    def test_true_when_a_subscription_has_the_push_channel(self):
        r = {"subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["push"]}}}}
        self.assertTrue(self.web.uses_push(r))

    def test_false_with_email_channel_only(self):
        r = {"subscriptions": {"odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["email"]}}}}
        self.assertFalse(self.web.uses_push(r))

    def test_false_without_any_subscription(self):
        self.assertFalse(self.web.uses_push({}))
        self.assertFalse(self.web.uses_push(None))


class NewPushTopicTests(WebTestCase):
    def test_returns_a_fresh_random_topic_each_time(self):
        t1, t2 = self.web.new_push_topic(), self.web.new_push_topic()
        self.assertNotEqual(t1, t2)
        self.assertTrue(t1)

    def test_topic_has_the_cn_prefix_and_only_safe_characters(self):
        topic = self.web.new_push_topic()
        self.assertTrue(topic.startswith("cn-"))
        self.assertRegex(topic, r"^[A-Za-z0-9_-]+$")


class PushGuideTests(WebTestCase):
    def _cfg_and_r(self, server=None, name=""):
        raw = self.web.read_raw()
        if server:
            raw["ntfy"] = {"server": server}
        cfg = self.web.resolved(raw)
        r = {"id": "x1", "email": "jan@example.com", "name": name, "push_topic": "cn-secret123"}
        return cfg, r

    def test_contains_topic_server_and_app_links(self):
        cfg, r = self._cfg_and_r()
        subject, body = self.web.push_guide(cfg, r)
        self.assertIn("mobil", subject.lower())
        self.assertIn("cn-secret123", body)
        self.assertIn(core.NTFY_SERVER, body)
        for _, url in self.web.NTFY_APPS:
            self.assertIn(url, body)

    def test_default_server_note_says_no_change_needed(self):
        cfg, r = self._cfg_and_r()
        _, body = self.web.push_guide(cfg, r)
        self.assertIn("predvolený, netreba meniť", body)

    def test_non_default_server_note_asks_to_change_the_server(self):
        cfg, r = self._cfg_and_r(server="https://ntfy.example.com")
        _, body = self.web.push_guide(cfg, r)
        self.assertNotIn("predvolený, netreba meniť", body)
        self.assertIn("Use another server", body)
        self.assertIn("https://ntfy.example.com", body)

    def test_greeting_uses_the_name_when_present(self):
        cfg, r = self._cfg_and_r(name="Ján")
        _, body = self.web.push_guide(cfg, r)
        self.assertIn("Dobrý deň, Ján,", body)


class PushGuideHtmlTests(WebTestCase):
    def _cfg_and_r(self, server=None, name=""):
        raw = self.web.read_raw()
        if server:
            raw["ntfy"] = {"server": server}
        cfg = self.web.resolved(raw)
        r = {"id": "x1", "email": "jan@example.com", "name": name, "push_topic": "cn-secret123"}
        return cfg, r

    def test_contains_topic_apps_and_secret_note(self):
        cfg, r = self._cfg_and_r()
        html = self.web.push_guide_html(cfg, r)
        self.assertIn("cn-secret123", html)
        for _, u in self.web.NTFY_APPS:
            self.assertIn(u, html)
        self.assertIn("Téma je tajná.", html)

    def test_button_links_to_the_server_and_the_topic(self):
        cfg, r = self._cfg_and_r()
        html = self.web.push_guide_html(cfg, r)
        self.assertIn(f'href="{core.NTFY_SERVER}/cn-secret123"', html)
        self.assertIn(">Otvoriť tému v mobile<", html)

    def test_default_server_note_says_no_change_needed(self):
        cfg, r = self._cfg_and_r()
        html = self.web.push_guide_html(cfg, r)
        self.assertIn("Server ostáva predvolený, netreba ho meniť.", html)

    def test_non_default_server_note_asks_to_change_the_server(self):
        cfg, r = self._cfg_and_r(server="https://ntfy.example.com")
        html = self.web.push_guide_html(cfg, r)
        self.assertNotIn("Server ostáva predvolený", html)
        self.assertIn("Use another server", html)
        self.assertIn("https://ntfy.example.com", html)
        self.assertIn('href="https://ntfy.example.com/cn-secret123"', html)

    def test_escapes_the_name(self):
        cfg, r = self._cfg_and_r(name="<b>Ján</b>")
        html = self.web.push_guide_html(cfg, r)
        self.assertIn("&lt;b&gt;Ján&lt;/b&gt;", html)
        self.assertNotIn("<b>Ján</b>", html)


class TestMailHtmlTests(WebTestCase):
    def test_without_rows_shows_the_empty_message(self):
        cfg = self.web.resolved(self.web.read_raw())
        html = self.web.test_mail_html(cfg, {"name": ""}, [])
        self.assertIn("Na najbližších 14 dní nemáte žiadny termín.", html)

    def test_with_rows_lists_the_date_and_the_label(self):
        cfg = self.web.resolved(self.web.read_raw())
        rows = [(dt.date(2026, 12, 10), "Vývoz odpadu", "Bio", "tabuľka")]
        html = self.web.test_mail_html(cfg, {"name": ""}, rows)
        self.assertNotIn("nemáte žiadny termín", html)
        self.assertIn(core.fmt_date(dt.date(2026, 12, 10)), html)
        self.assertIn("Bio", html)
        self.assertIn("Vývoz odpadu", html)

    def test_button_uses_the_configured_web_url(self):
        raw = self.web.read_raw()
        raw["web_url"] = "https://cn.example.com/"
        cfg = self.web.resolved(raw)
        html = self.web.test_mail_html(cfg, {"name": ""}, [])
        self.assertIn('href="https://cn.example.com/"', html)
        self.assertIn(">Otvoriť nastavenia<", html)

    def test_button_left_out_without_a_web_url(self):
        cfg = self.web.resolved(self.web.read_raw())
        html = self.web.test_mail_html(cfg, {"name": ""}, [])
        self.assertNotIn(">Otvoriť nastavenia<", html)


class PushHtmlTests(WebTestCase):
    def test_empty_without_the_push_channel(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan"})
        raw = self.web.read_raw()
        r = {"id": "x", "subscriptions": {
            "odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["email"]}}}}
        self.assertEqual(self.web.push_html(ident, raw, r, False), "")

    def test_empty_without_a_topic_even_with_the_push_channel(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan"})
        raw = self.web.read_raw()
        r = {"id": "x", "subscriptions": {
            "odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["push"]}}}}
        self.assertEqual(self.web.push_html(ident, raw, r, False), "")

    def test_shows_topic_link_and_both_buttons(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan"})
        raw = self.web.read_raw()
        r = {"id": "x1", "push_topic": "cn-topic1", "subscriptions": {
            "odpad": {"chorvatsky_grob": {"types": ["bio"], "channels": ["push"]}}}}
        html = self.web.push_html(ident, raw, r, False)
        self.assertIn("cn-topic1", html)
        self.assertIn(f"{core.NTFY_SERVER}/cn-topic1", html)
        self.assertIn('<button type="submit" class="secondary" form="pushform">', html)
        self.assertIn('<button type="submit" class="secondary" form="pushform" formaction="/push/test">', html)
        self.assertNotIn("<form", html)  # the panel is inside the main form, forms must not nest


class PushFormTests(WebTestCase):
    def test_push_form_is_a_separate_form_with_the_right_fields(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "jan"})
        html = self.web.push_form(ident, {"id": "x1"}, True)
        self.assertTrue(html.startswith('<form id="pushform" method="post" action="/push/guide"'))
        self.assertIn('name="id" value="x1"', html)
        self.assertIn('name="admin_view" value="1"', html)
        self.assertIn('name="csrf"', html)


class SaveRecipientCalendarTokenTests(WebTestCase):
    def _seed(self):
        """An existing recipient already allowed to use chorvatsky_grob, no subscription yet."""
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "subscriptions": {},
             "allowed": {"odpad": ["chorvatsky_grob"]}}]})

    def test_creates_a_token_when_the_calendar_channel_is_subscribed(self):
        self._seed()
        status, _, _ = self.call("POST", "/save", user="eva", form={
            "id": "eva1", "email": "eva@example.com", "enabled": "on",
            "m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00",
            "m_odpad_chorvatsky_grob_ch_calendar": "on",
            "m_odpad_chorvatsky_grob_rem_days_0": "1", "m_odpad_chorvatsky_grob_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other")
        raw = self.read_raw_config()
        self.assertTrue(raw["recipients"][0].get("calendar_token"))

    def test_no_token_with_the_email_channel_only(self):
        self._seed()
        status, _, _ = self.call("POST", "/save", user="eva", form={
            "id": "eva1", "email": "eva@example.com", "enabled": "on",
            "m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00",
            "m_odpad_chorvatsky_grob_ch_email": "on",
            "m_odpad_chorvatsky_grob_rem_days_0": "1", "m_odpad_chorvatsky_grob_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other")
        raw = self.read_raw_config()
        self.assertNotIn("calendar_token", raw["recipients"][0])

    def test_keeps_an_existing_token_on_resave(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "eva", "email": "eva@example.com", "calendar_token": "oldtok",
             "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["calendar"],
                 "reminders": [{"days_before": 1, "at": "18:00"}], "collection_at": "05:00"}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}]})
        status, _, _ = self.call("POST", "/save", user="eva", form={
            "id": "jan1", "email": "eva@example.com", "enabled": "on",
            "m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00",
            "m_odpad_chorvatsky_grob_ch_calendar": "on",
            "m_odpad_chorvatsky_grob_rem_days_0": "1", "m_odpad_chorvatsky_grob_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.read_raw_config()["recipients"][0]["calendar_token"], "oldtok")


class SaveRecipientPushTopicTests(WebTestCase):
    def _seed(self):
        """An existing recipient already allowed to use chorvatsky_grob, no subscription yet."""
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "subscriptions": {},
             "allowed": {"odpad": ["chorvatsky_grob"]}}]})

    def test_creates_a_topic_when_the_push_channel_is_subscribed(self):
        self._seed()
        status, _, _ = self.call("POST", "/save", user="eva", form={
            "id": "eva1", "email": "eva@example.com", "enabled": "on",
            "m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00",
            "m_odpad_chorvatsky_grob_ch_push": "on",
            "m_odpad_chorvatsky_grob_rem_days_0": "1", "m_odpad_chorvatsky_grob_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other")
        raw = self.read_raw_config()
        self.assertTrue(raw["recipients"][0].get("push_topic"))

    def test_no_topic_with_the_email_channel_only(self):
        self._seed()
        status, _, _ = self.call("POST", "/save", user="eva", form={
            "id": "eva1", "email": "eva@example.com", "enabled": "on",
            "m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00",
            "m_odpad_chorvatsky_grob_ch_email": "on",
            "m_odpad_chorvatsky_grob_rem_days_0": "1", "m_odpad_chorvatsky_grob_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other")
        raw = self.read_raw_config()
        self.assertNotIn("push_topic", raw["recipients"][0])

    def test_keeps_an_existing_topic_on_resave(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-oldtopic",
             "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["push"],
                 "reminders": [{"days_before": 1, "at": "18:00"}], "collection_at": "05:00"}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}]})
        status, _, _ = self.call("POST", "/save", user="eva", form={
            "id": "jan1", "email": "eva@example.com", "enabled": "on",
            "m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00",
            "m_odpad_chorvatsky_grob_ch_push": "on",
            "m_odpad_chorvatsky_grob_rem_days_0": "1", "m_odpad_chorvatsky_grob_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.read_raw_config()["recipients"][0]["push_topic"], "cn-oldtopic")


class NewCalendarLinkRouteTests(WebTestCase):
    def test_own_record_gets_a_new_token(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "eva", "email": "eva@example.com", "calendar_token": "old"}]})
        status, _, _ = self.call("POST", "/calendar/new", user="eva", form={"id": "jan1"})
        self.assertEqual(status, "303 See Other")
        self.assertNotEqual(self.read_raw_config()["recipients"][0]["calendar_token"], "old")

    def test_admin_can_reset_any_record_with_admin_view(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "jan", "email": "jan@example.com", "calendar_token": "old"}]})
        status, _, _ = self.call("POST", "/calendar/new", user="morky", groups="admins",
                                 form={"id": "jan1", "admin_view": "1"})
        self.assertEqual(status, "303 See Other")
        self.assertNotEqual(self.read_raw_config()["recipients"][0]["calendar_token"], "old")

    def test_non_admin_cannot_reset_another_users_token(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "jan", "email": "jan@example.com", "calendar_token": "old"},
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "calendar_token": "evaold"}]})
        status, _, _ = self.call("POST", "/calendar/new", user="eva", form={"id": "jan1"})
        self.assertEqual(status, "404 Not Found")
        self.assertEqual(self.read_raw_config()["recipients"][0]["calendar_token"], "old")


class PushActionRouteTests(WebTestCase):
    def test_own_record_test_notification_succeeds(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-topic1"}]})
        with mock.patch.object(core.Pusher, "send") as push_send:
            status, loc, _ = self.call("POST", "/push/test", user="eva", form={"id": "eva1"})
        self.assertEqual(status, "303 See Other")
        push_send.assert_called_once()
        self.assertEqual(push_send.call_args[0][0], "cn-topic1")
        self.assertTrue(loc.startswith("/?tab=mobil"), loc)

    def test_own_record_guide_mail_succeeds(self):
        self.write_raw_config({"smtp": {"host": "smtp.invalid", "from": "n@example.com"}, "recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-topic1"}]})
        status, loc, _ = self.call("POST", "/push/guide", user="eva", form={"id": "eva1"})
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.sent[0][0], "eva@example.com")
        self.assertTrue(loc.startswith("/?tab=mobil"), loc)

    def test_own_record_guide_mail_sends_html_with_the_topic(self):
        self.write_raw_config({"smtp": {"host": "smtp.invalid", "from": "n@example.com"}, "recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-topic1"}]})
        status, _, _ = self.call("POST", "/push/guide", user="eva", form={"id": "eva1"})
        self.assertEqual(status, "303 See Other")
        self.assertIn("cn-topic1", self.sent_html[0])

    def test_admin_view_sends_guide_for_another_user(self):
        self.write_raw_config({"smtp": {"host": "smtp.invalid", "from": "n@example.com"}, "recipients": [
            {"id": "jan1", "username": "jan", "email": "jan@example.com", "push_topic": "cn-topic1"}]})
        status, loc, _ = self.call("POST", "/push/guide", user="morky", groups="admins",
                                   form={"id": "jan1", "admin_view": "1"})
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.sent[0][0], "jan@example.com")
        self.assertTrue(loc.startswith("/admin/user?id=jan1&tab=mobil"), loc)

    def test_404_for_an_unknown_id(self):
        status, _, _ = self.call("POST", "/push/test", user="eva", form={"id": "nope"})
        self.assertEqual(status, "404 Not Found")

    def test_404_for_another_users_id_without_admin_view(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "jan", "email": "jan@example.com", "push_topic": "cn-topic1"},
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-topic2"}]})
        status, _, _ = self.call("POST", "/push/test", user="eva", form={"id": "jan1"})
        self.assertEqual(status, "404 Not Found")

    def test_404_without_a_push_topic(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com"}]})
        status, _, _ = self.call("POST", "/push/test", user="eva", form={"id": "eva1"})
        self.assertEqual(status, "404 Not Found")

    def test_guide_requires_smtp_to_be_configured(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-topic1"}]})
        status, _, body = self.call("POST", "/push/guide", user="eva", form={"id": "eva1"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("SMTP", body)

    def test_502_when_the_push_send_fails(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-topic1"}]})
        with mock.patch.object(core.Pusher, "send", side_effect=OSError("ntfy down")):
            status, _, body = self.call("POST", "/push/test", user="eva", form={"id": "eva1"})
        self.assertEqual(status, "502 Bad Gateway")
        self.assertIn("Odoslanie zlyhalo", body)

    def test_502_when_the_guide_mail_fails(self):
        self.write_raw_config({"smtp": {"host": "smtp.invalid", "from": "n@example.com"}, "recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-topic1"}]})
        self.send_mock.side_effect = OSError("down")
        status, _, _ = self.call("POST", "/push/guide", user="eva", form={"id": "eva1"})
        self.assertEqual(status, "502 Bad Gateway")


class CalFeedRouteTests(WebTestCase):
    def test_get_ics_without_remote_user_succeeds(self):
        self.write_raw_config({"admin_email": "admin@example.com", "recipients": [
            {"id": "x1", "email": "jan@example.com", "name": "Ján", "enabled": True,
             "calendar_token": "tok123", "subscriptions": {}}]})
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/cal/tok123.ics", "REMOTE_ADDR": "172.18.0.2"}
        out = {}
        body = b"".join(self.web.app(env, lambda s, h: out.update(status=s, headers=dict(h))))
        self.assertEqual(out["status"], "200 OK")
        self.assertIn("text/calendar", out["headers"]["Content-Type"])
        self.assertIn(b"BEGIN:VCALENDAR", body)

    def test_unknown_token_is_404(self):
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/cal/nope.ics", "REMOTE_ADDR": "172.18.0.2"}
        out = {}
        self.web.app(env, lambda s, h: out.update(status=s))
        self.assertEqual(out["status"], "404 Not Found")

    def test_post_to_a_calendar_path_is_404(self):
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/cal/tok123.ics", "REMOTE_ADDR": "172.18.0.2",
               "CONTENT_LENGTH": "0", "wsgi.input": io.BytesIO(b"")}
        out = {}
        self.web.app(env, lambda s, h: out.update(status=s))
        self.assertEqual(out["status"], "404 Not Found")

    def test_path_without_the_ics_suffix_is_404(self):
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/cal/tok123", "REMOTE_ADDR": "172.18.0.2"}
        out = {}
        self.web.app(env, lambda s, h: out.update(status=s))
        self.assertEqual(out["status"], "404 Not Found")

    def test_untrusted_network_is_forbidden_for_the_calendar_path_too(self):
        reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_TRUSTED_NETS="10.0.0.0/8")
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/cal/tok123.ics", "REMOTE_ADDR": "172.18.0.2"}
        out = {}
        self.web.app(env, lambda s, h: out.update(status=s))
        self.assertEqual(out["status"], "403 Forbidden")


class LogPathTests(WebTestCase):
    def test_log_path_hides_the_calendar_token(self):
        self.assertEqual(self.web.log_path("/cal/secret123.ics"), "/cal/***")
        self.assertEqual(self.web.log_path("/admin/settings"), "/admin/settings")

    def test_request_log_does_not_contain_the_token(self):
        self.write_raw_config({"admin_email": "admin@example.com", "recipients": [
            {"id": "x1", "email": "jan@example.com", "calendar_token": "verysecrettoken123",
             "subscriptions": {}}]})
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/cal/verysecrettoken123.ics",
               "REMOTE_ADDR": "172.18.0.2"}
        with self.assertLogs(self.web.log, level="INFO") as cm:
            self.web.app(env, lambda s, h: None)
        joined = "\n".join(cm.output)
        self.assertNotIn("verysecrettoken123", joined)
        self.assertIn("/cal/***", joined)


class ResponseCtypeTests(WebTestCase):
    def test_response_stores_the_given_ctype(self):
        r = self.web.Response("200 OK", "body", ctype="text/calendar; charset=utf-8")
        self.assertEqual(r.ctype, "text/calendar; charset=utf-8")


# ---------------------------------------------------------------------- misc

class FmtTsTests(WebTestCase):
    def test_empty_is_dash(self):
        self.assertEqual(self.web.fmt_ts(""), "–")
        self.assertEqual(self.web.fmt_ts(None), "–")

    def test_formats_iso_timestamp(self):
        self.assertEqual(self.web.fmt_ts("2026-12-10T18:05:00"), "2026-12-10 18:05")


class ResponseAndRedirectTests(WebTestCase):
    def test_redirect_without_msg(self):
        with self.assertRaises(self.web.Response) as cm:
            self.web.redirect("/")
        self.assertEqual(cm.exception.status, "303 See Other")
        self.assertEqual(dict(cm.exception.headers)["Location"], "/")

    def test_redirect_appends_msg_as_query(self):
        with self.assertRaises(self.web.Response) as cm:
            self.web.redirect("/admin/user?id=1", "Uložené")
        loc = dict(cm.exception.headers)["Location"]
        self.assertIn("id=1", loc)
        self.assertIn("msg=", loc)

    def test_require_admin_passes_for_admin(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "m", "HTTP_REMOTE_GROUPS": "admins"})
        self.web.require_admin(ident)  # no raise

    def test_require_admin_rejects_non_admin(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "e", "HTTP_REMOTE_GROUPS": ""})
        with self.assertRaises(self.web.Response) as cm:
            self.web.require_admin(ident)
        self.assertEqual(cm.exception.status, "403 Forbidden")


# ------------------------------------------------------------------- own view

class OwnViewAndSaveTests(WebTestCase):
    def test_view_own_new_recipient_shows_note(self):
        status, _, body = self.call("GET", "/", user="eva")
        self.assertEqual(status, "200 OK")
        self.assertIn("Zatiaľ nemáte odber", body)

    def test_save_creates_recipient(self):
        status, loc, body = self.call("POST", "/save", user="eva", form={
            "email": "eva@example.com", "name": "Eva", "enabled": "on",
            "m_odpad_type_bio": "on", "m_odpad_collection_at": "05:00",
            "m_odpad_rem_days_0": "1", "m_odpad_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other", body)
        raw = self.read_raw_config()
        self.assertEqual(raw["recipients"][0]["email"], "eva@example.com")
        self.assertNotIn("username", raw["recipients"][0])

    def test_save_validation_error_shown(self):
        self.write_raw_config({"recipients": [{"id": "jan1", "email": "jan@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "jan1", "admin_view": "1", "email": "not-an-email", "enabled": "on"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("e-mail", body)

    def test_save_rejects_editing_other_recipient(self):
        self.write_raw_config({"recipients": [
            {"id": "other", "username": "morky", "email": "m@example.com", "subscriptions": {}}]})
        status, _, _ = self.call("POST", "/save", user="eva", form={
            "id": "other", "email": "eva@example.com", "enabled": "on"})
        self.assertEqual(status, "403 Forbidden")

    def test_save_admin_view_edits_other_recipient_by_id(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "jan", "email": "jan@example.com", "subscriptions": {}}]})
        status, loc, _ = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "jan1", "admin_view": "1", "email": "jan2@example.com",
            "enabled": "on"})
        self.assertEqual(status, "303 See Other")
        raw = self.read_raw_config()
        self.assertEqual(raw["recipients"][0]["email"], "jan2@example.com")

    def test_save_admin_view_missing_recipient_404(self):
        status, _, _ = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "nope", "admin_view": "1", "email": "a@b.cd", "enabled": "on"})
        self.assertEqual(status, "404 Not Found")

    def test_save_duplicate_email_is_rejected(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "email": "jan@example.com", "subscriptions": {}},
            {"id": "eva1", "email": "eva@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "eva1", "admin_view": "1", "login_email": "JAN@example.com", "email": "eva@example.com",
            "enabled": "on"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("už má iný používateľ", body)

    def test_save_same_notification_email_for_two_users_is_allowed(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "email": "jan@example.com", "subscriptions": {}},
            {"id": "eva1", "email": "eva@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "eva1", "admin_view": "1", "login_email": "eva@example.com", "email": "jan@example.com",
            "enabled": "on"})
        self.assertEqual(status, "303 See Other", body)

    def test_admin_save_changes_the_login_email(self):
        self.write_raw_config({"recipients": [{"id": "eva1", "email": "eva@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "eva1", "admin_view": "1", "login_email": "Eva2@example.com", "email": "eva@example.com",
            "enabled": "on"})
        self.assertEqual(status, "303 See Other", body)
        r = self.read_raw_config()["recipients"][0]
        self.assertEqual((r["login_email"], r["email"]), ("eva2@example.com", "eva@example.com"))

    def test_admin_save_with_invalid_login_email_is_rejected(self):
        self.write_raw_config({"recipients": [{"id": "eva1", "email": "eva@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "eva1", "admin_view": "1", "login_email": "nope", "email": "eva@example.com", "enabled": "on"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("e-mail prihlásenia chýba alebo nie je platný", body)

    def test_save_own_record_is_found_by_the_login_email(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "email": "Eva@Example.com", "name": "Eva", "subscriptions": {}}]})
        status, loc, body = self.call("POST", "/save", user="evka", form={
            "id": "eva1", "email": "eva@example.com", "name": "Eva K", "enabled": "on"},
            email="eva@example.com")
        self.assertEqual(status, "303 See Other", body)
        raw = self.read_raw_config()
        self.assertEqual(len(raw["recipients"]), 1)
        self.assertEqual(raw["recipients"][0]["name"], "Eva K")
        self.assertEqual(raw["recipients"][0]["email"], "eva@example.com")

    def test_save_own_record_changes_the_notification_email_and_keeps_the_login(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "email": "eva@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="eva", form={
            "id": "eva1", "email": "Other@example.com", "login_email": "hack@example.com", "enabled": "on"})
        self.assertEqual(status, "303 See Other", body)
        r = self.read_raw_config()["recipients"][0]
        self.assertEqual((r["login_email"], r["email"]), ("eva@example.com", "other@example.com"))
        status, _, body = self.call("GET", "/", user="eva")  # the next login still finds the record
        self.assertNotIn("Zatiaľ nemáte odber", body)
        self.assertIn('name="email" required value="other@example.com"', body)

    def test_save_own_record_with_empty_notification_email_uses_the_login(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "login_email": "eva@example.com", "email": "x@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="eva", form={"id": "eva1", "email": "", "enabled": "on"})
        self.assertEqual(status, "303 See Other", body)
        self.assertEqual(self.read_raw_config()["recipients"][0]["email"], "eva@example.com")

    def test_new_own_record_gets_the_login_email_and_the_notification_email(self):
        status, _, body = self.call("POST", "/save", user="eva", form={"email": "notify@example.com", "enabled": "on"})
        self.assertEqual(status, "303 See Other", body)
        r = self.read_raw_config()["recipients"][0]
        self.assertEqual((r["login_email"], r["email"]), ("eva@example.com", "notify@example.com"))

    def test_login_email_wins_over_an_equal_notification_email_of_another_record(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "login_email": "jan@example.com", "email": "eva@example.com", "name": "Jan", "subscriptions": {}}]})
        status, _, body = self.call("GET", "/", user="eva")
        self.assertIn("Zatiaľ nemáte odber", body)

    def test_save_own_record_drops_the_old_username(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="eva", form={"id": "eva1", "enabled": "on"})
        self.assertEqual(status, "303 See Other", body)
        self.assertNotIn("username", self.read_raw_config()["recipients"][0])

    def test_login_with_other_username_but_same_email_sees_the_record(self):
        self.write_raw_config({"recipients": [
            {"id": "w1", "email": "wolf@example.com", "name": "Wolf", "subscriptions": {}}]})
        status, _, body = self.call("GET", "/", user="wolfana", email="Wolf@Example.com")
        self.assertEqual(status, "200 OK")
        self.assertNotIn("Zatiaľ nemáte odber", body)
        self.assertIn('value="Wolf"', body)

    def test_login_with_the_old_username_but_other_email_sees_no_record(self):
        self.write_raw_config({"recipients": [
            {"id": "e1", "username": "eva", "email": "eva@gmail.com", "subscriptions": {}}]})
        status, _, body = self.call("GET", "/", user="eva", email="eva@example.com")
        self.assertEqual(status, "200 OK")
        self.assertIn("Zatiaľ nemáte odber", body)

    def test_login_without_email_is_unauthorized(self):
        status, _, body = self.call("GET", "/", user="eva", email="")
        self.assertEqual(status, "401 Unauthorized")
        self.assertIn("Remote-Email", body)

    def test_test_mail_route_sends_without_saving(self):
        self.write_raw_config({"admin_email": "admin@example.com",
                               "smtp": {"host": "smtp.invalid", "from": "n@example.com"},
                               "recipients": []})
        status, loc, _ = self.call("POST", "/test-mail", user="eva", form={
            "email": "eva@example.com", "enabled": "on"})
        self.assertEqual(status, "303 See Other")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "eva@example.com")
        self.assertEqual(self.read_raw_config()["recipients"], [])  # not saved

    def test_test_mail_route_sends_html(self):
        self.write_raw_config({"admin_email": "admin@example.com",
                               "smtp": {"host": "smtp.invalid", "from": "n@example.com"},
                               "recipients": []})
        status, _, _ = self.call("POST", "/test-mail", user="eva", form={
            "email": "eva@example.com", "enabled": "on"})
        self.assertEqual(status, "303 See Other")
        self.assertIn("Testovací e-mail", self.sent_html[0])

    def test_send_test_mail_without_smtp_configured(self):
        raw = self.web.read_raw()
        with self.assertRaises(self.web.Response) as cm:
            self.web.send_test_mail(raw, {"email": "a@b.cd", "subscriptions": {}})
        self.assertEqual(cm.exception.status, "400 Bad Request")

    def test_send_test_mail_failure_raises_502(self):
        self.write_raw_config({"admin_email": "admin@example.com",
                               "smtp": {"host": "smtp.invalid", "from": "n@example.com"},
                               "recipients": []})
        self.send_mock.side_effect = OSError("down")
        raw = self.web.read_raw()
        with self.assertRaises(self.web.Response) as cm:
            self.web.send_test_mail(raw, {"email": "a@b.cd", "subscriptions": {}})
        self.assertEqual(cm.exception.status, "502 Bad Gateway")


# ----------------------------------------------------------------- admin users

class AdminUsersTests(WebTestCase):
    def test_view_users_requires_admin(self):
        status, _, _ = self.call("GET", "/admin/users", user="eva")
        self.assertEqual(status, "403 Forbidden")

    def test_view_users_lists_recipients(self):
        self.write_raw_config({"recipients": [
            {"id": "j", "username": "jan", "email": "jan@example.com", "subscriptions": {}}]})
        status, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn("jan@example.com", body)

    def test_add_user_creates_recipient(self):
        status, loc, _ = self.call("POST", "/admin/users/add", user="morky", groups="admins", form={
            "login_email": "Jan@Example.com", "name": "Ján"})
        self.assertEqual(status, "303 See Other")
        raw = self.read_raw_config()
        self.assertEqual(raw["recipients"][0]["login_email"], "jan@example.com")
        self.assertEqual(raw["recipients"][0]["email"], "jan@example.com")  # empty = the login e-mail
        self.assertNotIn("username", raw["recipients"][0])

    def test_add_user_with_other_notification_email(self):
        status, _, body = self.call("POST", "/admin/users/add", user="morky", groups="admins", form={
            "login_email": "jan@example.com", "email": "Jan.Notify@Example.com"})
        self.assertEqual(status, "303 See Other", body)
        r = self.read_raw_config()["recipients"][0]
        self.assertEqual((r["login_email"], r["email"]), ("jan@example.com", "jan.notify@example.com"))

    def test_add_user_without_login_email_rejected(self):
        status, _, body = self.call("POST", "/admin/users/add", user="morky", groups="admins", form={
            "email": "jan@example.com"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("e-mail prihlásenia chýba", body)

    def test_add_form_has_login_and_notification_email(self):
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertIn('<input type="email" name="login_email" required>', body)
        self.assertIn('<input type="email" name="email">', body)

    def test_users_list_shows_a_different_notification_email(self):
        self.write_raw_config({"recipients": [
            {"id": "j", "login_email": "jan@example.com", "email": "jan.n@example.com", "subscriptions": {}},
            {"id": "e", "login_email": "eva@example.com", "email": "eva@example.com", "subscriptions": {}}]})
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertIn('class="u-mail">jan@example.com<br><span class="muted">upozornenia: jan.n@example.com</span>', body)
        self.assertIn('class="u-mail">eva@example.com</td>', body)

    def test_add_user_duplicate_email_rejected(self):
        self.write_raw_config({"recipients": [
            {"id": "j", "email": "jan@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/admin/users/add", user="morky", groups="admins", form={
            "login_email": "JAN@example.com"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("už existuje", body)

    def test_delete_user_removes_recipient(self):
        self.write_raw_config({"recipients": [
            {"id": "j", "username": "jan", "email": "jan@example.com", "subscriptions": {}}]})
        status, loc, _ = self.call("POST", "/admin/users/delete", user="morky", groups="admins",
                                   form={"id": "j"})
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.read_raw_config()["recipients"], [])

    def test_delete_user_missing_404(self):
        status, _, _ = self.call("POST", "/admin/users/delete", user="morky", groups="admins",
                                 form={"id": "nope"})
        self.assertEqual(status, "404 Not Found")

    def test_view_user_shows_switch_and_form(self):
        self.write_raw_config({"recipients": [
            {"id": "j", "username": "jan", "email": "jan@example.com", "subscriptions": {}}]})
        status, _, body = self.call("GET", "/admin/user", user="morky", groups="admins", query="id=j")
        self.assertEqual(status, "200 OK")
        self.assertIn("Prepnúť na používateľa", body)

    def test_view_user_missing_404(self):
        status, _, _ = self.call("GET", "/admin/user", user="morky", groups="admins", query="id=nope")
        self.assertEqual(status, "404 Not Found")

    def test_user_row_actions_cell_holds_edit_and_delete(self):
        self.write_raw_config({"recipients": [
            {"id": "j", "username": "jan", "email": "jan@example.com", "subscriptions": {}}]})
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertNotIn("u-login", body)
        row_start = body.index('<td data-label="E-mail" class="u-mail">jan@example.com</td>')
        row_html = body[row_start:body.index("</tr>", row_start)]
        self.assertIn('<td data-label="" class="act">', row_html)
        actions_start = row_html.index('<div class="row-actions">')
        actions_html = row_html[actions_start:row_html.index("</div>", actions_start)]
        self.assertIn(">Upraviť<", actions_html)
        self.assertIn(">Zmazať<", actions_html)

    def test_css_has_compact_desktop_rules_for_actions_cell(self):
        self.assertIn("td.act{width:1%;white-space:nowrap}", self.web.CSS)
        self.assertIn("td.act .row-actions{flex-wrap:nowrap;justify-content:flex-end}", self.web.CSS)
        self.assertIn(
            "@media (min-width:641px){table.list td,table.list th{padding:.45rem .8rem;vertical-align:middle}",
            self.web.CSS)

    def test_css_still_has_mobile_table_list_rules(self):
        self.assertIn("@media (max-width:640px){", self.web.CSS)
        self.assertIn("table.list thead,table.list tr.head{display:none}", self.web.CSS)
        self.assertIn('table.list td[data-label=""]::before{content:none}', self.web.CSS)

    def test_users_table_row_has_cell_classes_and_enabled_user_is_u_on(self):
        self.write_raw_config({"recipients": [
            {"id": "u1", "username": "jan", "email": "jan@example.com", "name": "Jan", "enabled": True,
             "subscriptions": {}}]})
        status, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn('<table class="list users">', body)
        self.assertNotIn('data-label="Login"', body)
        self.assertIn('<td data-label="E-mail" class="u-mail">jan@example.com</td>', body)
        self.assertIn('<td data-label="Meno" class="u-name">Jan</td>', body)
        self.assertIn('data-label="Odber" class="u-subs"', body)
        self.assertIn('<td data-label="Aktívny" class="u-on">áno</td>', body)
        self.assertNotIn('class="u-off"', body)

    def test_users_table_disabled_user_has_u_off_and_nie(self):
        self.write_raw_config({"recipients": [
            {"id": "u1", "username": "jan", "email": "jan@example.com", "enabled": False, "subscriptions": {}}]})
        status, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn('<td data-label="Aktívny" class="u-off">nie</td>', body)
        self.assertNotIn('class="u-on"', body)

    def test_css_disabled_input_looks_disabled(self):
        self.assertIn("input:disabled{background:var(--bg);color:var(--muted);cursor:not-allowed;opacity:1}", self.web.CSS)

    def test_css_mobile_users_table_rules_exist_in_the_mobile_block(self):
        css = self.web.CSS
        mobile = css[css.index("@media (max-width:640px){"):]
        self.assertIn("table.list.users tr.head{display:none}", mobile)
        self.assertIn("table.list.users tr{display:grid;grid-template-columns:minmax(0,1fr) auto;"
                      "gap:.1rem .8rem;padding:.6rem .9rem;align-items:center}", mobile)
        self.assertIn("table.list.users td{display:block;grid-column:1;padding:0;text-align:left;"
                      "overflow-wrap:anywhere}", mobile)
        self.assertIn("table.list.users td::before{content:none}", mobile)
        self.assertIn("table.list.users td:empty,table.list.users td.u-on{display:none}",
                      mobile)
        self.assertIn('table.list.users td.u-off::before{content:"Aktívny: "}', mobile)
        self.assertIn("table.list.users td.act{grid-column:2;grid-row:1/span 4}", mobile)
        self.assertIn("table.list.users .row-actions{flex-direction:column;gap:.3rem}", mobile)


class AddUserDetailsTests(WebTestCase):
    def test_add_user_details_is_open_when_there_are_no_recipients(self):
        status, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn('<details class="add" open>', body)

    def test_add_user_details_is_closed_when_recipients_exist(self):
        self.write_raw_config({"recipients": [
            {"id": "j", "username": "jan", "email": "jan@example.com", "subscriptions": {}}]})
        status, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn('<details class="add">', body)
        self.assertNotIn('<details class="add" open>', body)

    def test_add_user_form_appears_before_the_users_table(self):
        self.write_raw_config({"recipients": [
            {"id": "j", "username": "jan", "email": "jan@example.com", "subscriptions": {}}]})
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertLess(body.index('action="/admin/users/add"'), body.index('<div class="table-wrap">'))

    def test_add_user_submit_button_sits_in_add_act_not_actions(self):
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        form_start = body.index('action="/admin/users/add"')
        form_html = body[form_start:body.index("</details>", form_start)]
        self.assertIn('<div class="add-act"><button type="submit">Pridať</button></div>', form_html)
        self.assertNotIn('class="actions"', form_html)

    def test_css_has_rules_for_the_add_details_and_its_action_bar(self):
        self.assertIn("details.add", self.web.CSS)
        self.assertIn(".add-act", self.web.CSS)


# -------------------------------------------------------------- admin settings

class AdminSettingsTests(WebTestCase):
    def test_view_settings_requires_admin(self):
        status, _, _ = self.call("GET", "/admin/settings", user="eva")
        self.assertEqual(status, "403 Forbidden")

    def test_view_settings_shows_status_and_module_fieldset(self):
        status, _, body = self.call("GET", "/admin/settings", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn("Modul: Vývoz odpadu", body)
        self.assertIn("Posledný beh", body)

    def test_save_settings_success(self):
        status, loc, _ = self.call("POST", "/admin/settings", user="morky", groups="admins", form={
            "admin_email": "admin@example.com", "smtp_host": "smtp.example.com", "smtp_port": "587",
            "smtp_security": "starttls", "smtp_username": "", "smtp_password": "secret",
            "smtp_from": "U <u@example.com>", "m_odpad_enabled": "on",
            "m_odpad_chorvatsky_grob_pdf_interval_hours": "12",
            "m_odpad_chorvatsky_grob_sheets_enabled": "on",
            "m_odpad_chorvatsky_grob_sheets_interval_days": "5",
            "m_odpad_zohor_pdf_interval_hours": "24", "m_odpad_zohor_sheets_enabled": "on",
            "m_odpad_zohor_sheets_interval_days": "7"})
        self.assertEqual(status, "303 See Other")
        raw = self.read_raw_config()
        self.assertEqual(raw["admin_email"], "admin@example.com")
        self.assertEqual(raw["modules"]["odpad"]["features"]["chorvatsky_grob"]["sheets"]["interval_days"], 5)
        pw_path = os.path.join(self.tmp.name, "smtp_password")
        self.assertTrue(os.path.exists(pw_path))

    def test_save_settings_validation_errors(self):
        status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins", form={
            "admin_email": "not-an-email", "smtp_port": "999999", "smtp_security": "none",
            "m_odpad_pdf_interval_hours": "5", "m_odpad_sheets_interval_days": "5"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("E-mail admina", body)

    def test_save_settings_ignores_kuma_fields_and_keeps_the_push_url_of_the_config(self):
        raw = self.web.read_raw()
        raw["kuma"] = {"push_url": "https://kuma.invalid/push/abc"}
        self.write_raw_config(raw)
        status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins", form={
            "admin_email": "admin@example.com", "smtp_port": "587", "smtp_security": "starttls",
            "m_odpad_enabled": "on", **{f"m_odpad_{o}_{k}": v for o in ("chorvatsky_grob", "zohor")
                                        for k, v in (("pdf_interval_hours", "24"), ("sheets_interval_days", "7"))},
            "kuma_push_url": "not-a-url", "kuma_clear": "on"})
        self.assertEqual(status, "303 See Other", body)
        self.assertEqual(self.web.read_raw()["kuma"]["push_url"], "https://kuma.invalid/push/abc")

    def test_settings_page_has_no_monitoring_tab(self):
        _, _, body = self.call("GET", "/admin/settings", user="morky", groups="admins")
        self.assertNotIn('id="tab_settings_monitoring"', body)
        self.assertNotIn("kuma_push_url", body)
        self.assertNotIn("Uptime Kuma", body)

    def test_save_settings_stores_web_url(self):
        status, _, _ = self.call("POST", "/admin/settings", user="morky", groups="admins", form={
            "admin_email": "admin@example.com", "smtp_port": "587", "smtp_security": "starttls",
            "m_odpad_chorvatsky_grob_pdf_interval_hours": "5",
            "m_odpad_chorvatsky_grob_sheets_interval_days": "5",
            "m_odpad_zohor_pdf_interval_hours": "5", "m_odpad_zohor_sheets_interval_days": "5",
            "web_url": " https://cn.example.com/ "})
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.read_raw_config()["web_url"], "https://cn.example.com/")
        _, _, body = self.call("GET", "/admin/settings", user="morky", groups="admins")
        self.assertIn('name="web_url" value="https://cn.example.com/"', body)

    def test_save_settings_bad_web_url_rejected(self):
        status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins", form={
            "admin_email": "admin@example.com", "smtp_port": "587", "smtp_security": "starttls",
            "m_odpad_pdf_interval_hours": "5", "m_odpad_sheets_interval_days": "5",
            "web_url": "cn.example.com"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("Adresa Web UI", body)

    def test_save_settings_clears_password(self):
        pw_path = os.path.join(self.tmp.name, "smtp_password")
        os.makedirs(self.tmp.name, exist_ok=True)
        with open(pw_path, "w", encoding="utf-8") as f:
            f.write("old")
        status, _, _ = self.call("POST", "/admin/settings", user="morky", groups="admins", form={
            "admin_email": "admin@example.com", "smtp_port": "587", "smtp_security": "starttls",
            "m_odpad_chorvatsky_grob_pdf_interval_hours": "5",
            "m_odpad_chorvatsky_grob_sheets_interval_days": "5",
            "m_odpad_zohor_pdf_interval_hours": "5", "m_odpad_zohor_sheets_interval_days": "5",
            "smtp_password_clear": "on"})
        self.assertEqual(status, "303 See Other")
        self.assertFalse(os.path.exists(pw_path))

    def test_save_settings_removes_legacy_late_limit_hours(self):
        self.write_raw_config({"late_limit_hours": 12, "recipients": []})
        self.call("POST", "/admin/settings", user="morky", groups="admins", form={
            "admin_email": "admin@example.com", "smtp_port": "587", "smtp_security": "starttls",
            "m_odpad_chorvatsky_grob_pdf_interval_hours": "5",
            "m_odpad_chorvatsky_grob_sheets_interval_days": "5",
            "m_odpad_zohor_pdf_interval_hours": "5", "m_odpad_zohor_sheets_interval_days": "5"})
        self.assertNotIn("late_limit_hours", self.read_raw_config())

    def test_admin_test_mail_requires_admin_email(self):
        status, _, body = self.call("POST", "/admin/test-mail", user="morky", groups="admins")
        self.assertEqual(status, "400 Bad Request")

    def test_admin_test_mail_sends(self):
        self.write_raw_config({"admin_email": "admin@example.com",
                               "smtp": {"host": "smtp.invalid", "from": "n@example.com"},
                               "recipients": []})
        status, loc, _ = self.call("POST", "/admin/test-mail", user="morky", groups="admins")
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.sent[0][0], "admin@example.com")

    def test_admin_test_mail_failure_502(self):
        self.write_raw_config({"admin_email": "admin@example.com",
                               "smtp": {"host": "smtp.invalid", "from": "n@example.com"},
                               "recipients": []})
        self.send_mock.side_effect = OSError("down")
        status, _, _ = self.call("POST", "/admin/test-mail", user="morky", groups="admins")
        self.assertEqual(status, "502 Bad Gateway")


# -------------------------------------------------------------------- logy

class LogTimeTests(WebTestCase):
    def test_formats_an_isoformat_timestamp(self):
        self.assertEqual(self.web.log_time("2026-12-03T20:05:00+01:00"), "3.12.2026 20:05")

    def test_empty_value_gives_a_dash(self):
        self.assertEqual(self.web.log_time(""), "–")

    def test_none_gives_a_dash(self):
        self.assertEqual(self.web.log_time(None), "–")

    def test_text_that_is_not_a_timestamp_is_returned_as_is(self):
        self.assertEqual(self.web.log_time("not-a-date"), "not-a-date")


class ViewLogsTests(WebTestCase):
    def state_path(self):
        return os.path.join(self.tmp.name, "state.json")

    def write_history(self, history):
        core.save_json(self.state_path(), {"history": history})

    def test_requires_admin(self):
        status, _, _ = self.call("GET", "/admin/logs", user="eva")
        self.assertEqual(status, "403 Forbidden")

    def test_without_history_shows_the_empty_message(self):
        status, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn("Zatiaľ neodišla žiadna notifikácia.", body)

    def test_shows_the_newest_entry_first(self):
        self.write_history([
            {"at": "2026-12-01T10:00:00+01:00", "channel": "email", "to": "a@b.cd", "what": "Older", "ok": True},
            {"at": "2026-12-02T10:00:00+01:00", "channel": "email", "to": "a@b.cd", "what": "Newer", "ok": True},
        ])
        status, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertLess(body.index("Newer"), body.index("Older"))

    def test_limits_the_rows_to_log_rows(self):
        self.write_history([{"at": "2026-12-01T10:00:00+01:00", "channel": "email", "to": "a@b.cd",
                             "what": f"n{i}", "ok": True} for i in range(self.web.LOG_ROWS + 5)])
        status, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body.count("<tr><td"), self.web.LOG_ROWS)

    def test_shows_the_name_and_email_of_a_known_recipient(self):
        self.write_raw_config({"recipients": [{"id": "jan1", "email": "jan@example.com", "name": "Ján"}]})
        self.write_history([{"at": "2026-12-01T10:00:00+01:00", "channel": "email",
                             "to": "jan@example.com", "what": "Subject", "ok": True}])
        status, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertIn(">Ján<small class=\"muted\">jan@example.com</small></td>", body)

    def test_shows_just_the_address_for_an_unknown_recipient(self):
        self.write_history([{"at": "2026-12-01T10:00:00+01:00", "channel": "email",
                             "to": "stranger@x.cd", "what": "Subject", "ok": True}])
        status, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertIn('data-label="Komu">stranger@x.cd</td>', body)

    def test_shows_ok_state(self):
        self.write_history([{"at": "2026-12-01T10:00:00+01:00", "channel": "email",
                             "to": "a@b.cd", "what": "Subject", "ok": True}])
        status, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertIn('<span class="ok">odoslané</span>', body)

    def test_shows_failed_state_with_the_error(self):
        self.write_history([{"at": "2026-12-01T10:00:00+01:00", "channel": "email", "to": "a@b.cd",
                             "what": "Subject", "ok": False, "error": "OSError: boom"}])
        status, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertIn('<span class="bad">zlyhalo</span><small class="muted">OSError: boom</small>', body)


# --------------------------------------------------------------- mobil (ntfy)

class ViewSettingsMobilTests(WebTestCase):
    def test_mobil_tab_has_the_ntfy_server_input(self):
        status, _, body = self.call("GET", "/admin/settings", user="morky", groups="admins")
        self.assertEqual(status, "200 OK")
        self.assertIn('id="tab_settings_mobil"', body)
        self.assertIn('name="ntfy_server"', body)
        self.assertIn(core.NTFY_SERVER, body)


class SaveSettingsNtfyTests(WebTestCase):
    def _base_form(self, **extra):
        form = {"admin_email": "admin@example.com", "smtp_port": "587", "smtp_security": "starttls",
                "m_odpad_chorvatsky_grob_pdf_interval_hours": "5",
                "m_odpad_chorvatsky_grob_sheets_interval_days": "5",
                "m_odpad_zohor_pdf_interval_hours": "5", "m_odpad_zohor_sheets_interval_days": "5"}
        form.update(extra)
        return form

    def test_stores_the_ntfy_server(self):
        status, _, _ = self.call("POST", "/admin/settings", user="morky", groups="admins",
                                 form=self._base_form(ntfy_server="https://ntfy.example.com/"))
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.read_raw_config()["ntfy"]["server"], "https://ntfy.example.com")

    def test_rejects_a_server_without_http_prefix(self):
        status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins",
                                    form=self._base_form(ntfy_server="ntfy.example.com"))
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("Server ntfy", body)

    def test_writes_the_token_file(self):
        status, _, _ = self.call("POST", "/admin/settings", user="morky", groups="admins",
                                 form=self._base_form(ntfy_token="sekret"))
        self.assertEqual(status, "303 See Other")
        token_path = os.path.join(self.tmp.name, "ntfy_token")
        self.assertTrue(os.path.exists(token_path))
        with open(token_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "sekret")

    def test_clears_the_token_file(self):
        token_path = os.path.join(self.tmp.name, "ntfy_token")
        os.makedirs(self.tmp.name, exist_ok=True)
        with open(token_path, "w", encoding="utf-8") as f:
            f.write("old")
        status, _, _ = self.call("POST", "/admin/settings", user="morky", groups="admins",
                                 form=self._base_form(ntfy_token_clear="on"))
        self.assertEqual(status, "303 See Other")
        self.assertFalse(os.path.exists(token_path))

    def test_empty_server_falls_back_to_the_default(self):
        status, _, _ = self.call("POST", "/admin/settings", user="morky", groups="admins",
                                 form=self._base_form())
        self.assertEqual(status, "303 See Other")
        self.assertEqual(self.read_raw_config()["ntfy"]["server"], core.NTFY_SERVER)


# --------------------------------------------------------- odpad permissions

class AdminPermissionsTests(WebTestCase):
    """Covers the per-feature permission model: recipients[].allowed.<module>."""

    def test_non_admin_without_permission_sees_no_odpad_form(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_GROUPS": ""})
        raw = self.web.read_raw()
        html = self.web.recipient_form(ident, raw, {"id": "x", "email": "a@b.cd"}, admin_view=False)
        self.assertNotIn("Vývoz odpadu", html)
        self.assertIn("Admin vám zatiaľ nepovolil žiadne upozornenia.", html)

    def test_admin_view_save_sets_allowed_from_checkboxes(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "jan", "email": "jan@example.com", "subscriptions": {}}]})
        status, _, _ = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "jan1", "admin_view": "1", "username": "jan", "email": "jan@example.com",
            "enabled": "on", "allow_odpad": "on", "allow_odpad_chorvatsky_grob": "on"})
        self.assertEqual(status, "303 See Other")
        raw = self.read_raw_config()
        self.assertEqual(raw["recipients"][0]["allowed"]["odpad"], ["chorvatsky_grob"])

    def test_admin_view_save_ignores_inputs_of_a_not_allowed_obec(self):
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "jan", "email": "jan@example.com", "subscriptions": {},
             "allowed": {"odpad": []}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "jan1", "admin_view": "1", "username": "jan", "email": "jan@example.com",
            "enabled": "on", "m_odpad_chorvatsky_grob_type_bio": "on",
            "m_odpad_chorvatsky_grob_collection_at": "05:00"})
        self.assertEqual(status, "303 See Other", body)
        self.assertEqual(self.read_raw_config()["recipients"][0]["subscriptions"], {})

    def test_admin_view_save_removes_the_subscription_when_the_permission_goes(self):
        sub = {"types": ["bio"], "collection_at": "05:00", "reminders": [{"days_before": 1, "at": "18:00"}]}
        self.write_raw_config({"recipients": [
            {"id": "jan1", "username": "jan", "email": "jan@example.com",
             "subscriptions": {"odpad": {"chorvatsky_grob": sub, "zohor": {"types": ["plast"]}}},
             "allowed": {"odpad": ["chorvatsky_grob", "zohor"]}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "jan1", "admin_view": "1", "username": "jan", "email": "jan@example.com",
            "enabled": "on", "allow_odpad": "on", "allow_odpad_zohor": "on", "m_odpad_zohor_type_plast": "on",
            "m_odpad_zohor_collection_at": "05:00", "m_odpad_zohor_ch_email": "on",
            "m_odpad_zohor_rem_days_0": "1", "m_odpad_zohor_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other", body)
        r = self.read_raw_config()["recipients"][0]
        self.assertEqual(r["allowed"]["odpad"], ["zohor"])
        self.assertEqual(list(r["subscriptions"]["odpad"]), ["zohor"])

    def test_admin_view_shows_only_the_allowed_obec(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "morky", "HTTP_REMOTE_GROUPS": "admins"})
        raw = self.web.read_raw()
        r = {"id": "x", "email": "a@b.cd", "allowed": {"odpad": ["chorvatsky_grob"]}}
        html = self.web.recipient_form(ident, raw, r, admin_view=True)
        self.assertIn('id="tab_odpad_obec_chorvatsky_grob"', html)
        self.assertNotIn("m_odpad_zohor_", html)
        self.assertIn('name="allow_odpad_zohor"', html)  # the permission checkbox stays

    def test_admin_view_without_permissions_opens_the_permissions_tab_first(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "morky", "HTTP_REMOTE_GROUPS": "admins"})
        html = self.web.recipient_form(ident, self.web.read_raw(), {"id": "x", "email": "a@b.cd"}, admin_view=True)
        self.assertIn('id="tab_page_povolenia" value="povolenia" checked', html)
        self.assertLess(html.index('for="tab_page_povolenia"'), html.index('for="tab_page_kontakt"'))
        self.assertIn("Najprv zaškrtnite moduly a funkcionality v tabe Povolenia a uložte.", html)
        self.assertNotIn("m_odpad_chorvatsky_grob_", html)
        self.assertNotIn('id="tab_page_terminy"', html)
        self.assertNotIn('id="tab_page_odbery"', html)

    def test_admin_own_form_shows_only_the_allowed_obec_and_no_permissions_tab(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "morky", "HTTP_REMOTE_GROUPS": "admins"})
        r = {"id": "m1", "email": "a@b.cd", "allowed": {"odpad": ["zohor"]}}
        html = self.web.recipient_form(ident, self.web.read_raw(), r, admin_view=False)
        self.assertIn("m_odpad_zohor_", html)
        self.assertNotIn("m_odpad_chorvatsky_grob_", html)
        self.assertNotIn('id="tab_page_povolenia"', html)

    def test_admin_own_save_keeps_allowed_unchanged_and_ignores_a_not_allowed_obec(self):
        self.write_raw_config({"recipients": [
            {"id": "m1", "username": "morky", "email": "morky@example.com", "subscriptions": {},
             "allowed": {"odpad": ["zohor"]}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "m1", "email": "morky@example.com", "enabled": "on",
            "m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00",
            "m_odpad_zohor_type_plast": "on", "m_odpad_zohor_collection_at": "06:00",
            "m_odpad_zohor_ch_email": "on", "m_odpad_zohor_rem_days_0": "1", "m_odpad_zohor_rem_at_0": "18:00"})
        self.assertEqual(status, "303 See Other", body)
        r = self.read_raw_config()["recipients"][0]
        self.assertEqual(r["allowed"], {"odpad": ["zohor"]})
        self.assertEqual(list(r["subscriptions"]["odpad"]), ["zohor"])

    def test_admin_own_save_without_permissions_adds_no_allowed_and_no_subscription(self):
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "email": "morky@example.com", "enabled": "on",
            "m_odpad_chorvatsky_grob_type_bio": "on", "m_odpad_chorvatsky_grob_collection_at": "05:00"})
        self.assertEqual(status, "303 See Other", body)
        raw = self.read_raw_config()
        r = next(x for x in raw["recipients"] if x["email"] == "morky@example.com")
        self.assertNotIn("allowed", r)
        self.assertEqual(r["subscriptions"], {})

    def test_admin_own_note_without_permissions_links_to_the_permissions_tab_of_the_own_user(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "morky", "HTTP_REMOTE_GROUPS": "admins"})
        r = {"id": "m1", "email": "morky@example.com"}
        html = self.web.recipient_form(ident, self.web.read_raw(), r, admin_view=False)
        self.assertIn('href="/admin/user?id=m1&amp;tab=povolenia"', html)
        self.assertNotIn('id="tab_page_povolenia"', html)
        self.assertIn('id="tab_page_kontakt" value="kontakt" checked', html)

    def test_user_note_and_default_tab_without_permissions(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva", "HTTP_REMOTE_GROUPS": ""})
        raw = self.web.read_raw()
        html = self.web.recipient_form(ident, raw, {"id": "x", "email": "a@b.cd"}, admin_view=False)
        self.assertIn("Admin vám zatiaľ nepovolil žiadne upozornenia.", html)
        self.assertIn('id="tab_page_kontakt" value="kontakt" checked', html)
        self.assertNotIn('id="tab_page_povolenia"', html)


# ------------------------------------------------------------------------ app

class AppDispatchTests(WebTestCase):
    def test_healthz_bypasses_auth(self):
        status, _, body = self.call("GET", "/healthz", user="")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, "ok")

    def test_untrusted_network_is_forbidden(self):
        reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_TRUSTED_NETS="10.0.0.0/8")
        status, _, _ = self.call("GET", "/", user="eva", remote_addr="172.18.0.2")
        self.assertEqual(status, "403 Forbidden")

    def test_missing_user_is_unauthorized(self):
        status, _, _ = self.call("GET", "/", user="")
        self.assertEqual(status, "401 Unauthorized")

    def test_disallowed_group_is_forbidden(self):
        reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_USER_GROUP="odpad")
        status, _, _ = self.call("GET", "/", user="eva", groups="other")
        self.assertEqual(status, "403 Forbidden")

    def test_unknown_route_is_404(self):
        status, _, _ = self.call("GET", "/nope", user="eva")
        self.assertEqual(status, "404 Not Found")

    def test_post_too_large_payload_413(self):
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/save", "HTTP_REMOTE_USER": "eva",
               "HTTP_REMOTE_EMAIL": "eva@example.com", "HTTP_REMOTE_GROUPS": "", "CONTENT_LENGTH": str(200_000),
               "wsgi.input": io.BytesIO(b"x" * 200_000), "REMOTE_ADDR": "172.18.0.2"}
        out = {}
        body = b"".join(self.web.app(env, lambda s, h: out.update(status=s)))
        self.assertEqual(out["status"], "413 Payload Too Large")

    def test_post_bad_csrf_is_forbidden(self):
        env = {"REQUEST_METHOD": "POST", "PATH_INFO": "/save", "HTTP_REMOTE_USER": "eva",
               "HTTP_REMOTE_EMAIL": "eva@example.com", "HTTP_REMOTE_GROUPS": "", "REMOTE_ADDR": "172.18.0.2"}
        data = b"csrf=wrong"
        env["CONTENT_LENGTH"] = str(len(data))
        env["wsgi.input"] = io.BytesIO(data)
        out = {}
        self.web.app(env, lambda s, h: out.update(status=s))
        self.assertEqual(out["status"], "403 Forbidden")

    def test_security_headers_present(self):
        status, _, _ = self.call("GET", "/", user="eva")
        env = {"REQUEST_METHOD": "GET", "PATH_INFO": "/", "HTTP_REMOTE_USER": "eva",
               "HTTP_REMOTE_GROUPS": "", "REMOTE_ADDR": "172.18.0.2"}
        out = {}
        self.web.app(env, lambda s, h: out.update(headers=dict(h)))
        self.assertEqual(out["headers"]["X-Frame-Options"], "DENY")
        self.assertEqual(out["headers"]["X-Content-Type-Options"], "nosniff")

    def test_unhandled_exception_becomes_500(self):
        with mock.patch.object(self.web, "GET_ROUTES", {"/": mock.Mock(side_effect=RuntimeError("boom"))}):
            status, _, body = self.call("GET", "/", user="eva")
        self.assertEqual(status, "500 Internal Server Error")
        self.assertIn("Chyba servera", body)


class QuietHandlerAndMainTests(WebTestCase):
    def test_quiet_handler_log_message_is_a_noop(self):
        handler = object.__new__(self.web.QuietHandler)
        self.assertIsNone(self.web.QuietHandler.log_message(handler, "%s - %s", "GET /", "200"))

    def test_main_starts_server_and_serves_forever(self):
        reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_LISTEN="127.0.0.1:0")
        fake_httpd = mock.Mock()
        fake_httpd.serve_forever.side_effect = RuntimeError("stop the test")
        with mock.patch.object(self.web, "make_server", return_value=fake_httpd) as make_server:
            with self.assertRaises(RuntimeError):
                self.web.main()
        args, kwargs = make_server.call_args
        self.assertEqual(args[0], "127.0.0.1")
        self.assertEqual(args[1], 0)
        self.assertEqual(kwargs["app"] if "app" in kwargs else args[2], self.web.app)


if __name__ == "__main__":
    unittest.main()


class TabHelpersTests(WebTestCase):
    def test_with_tab_adds_the_tab_to_the_location(self):
        self.assertEqual(self.web.with_tab("/", "odbery"), "/?tab=odbery")
        self.assertEqual(self.web.with_tab("/admin/user?id=a1", "kalendar"), "/admin/user?id=a1&tab=kalendar")

    def test_with_tab_ignores_an_empty_or_unsafe_tab(self):
        self.assertEqual(self.web.with_tab("/", ""), "/")
        self.assertEqual(self.web.with_tab("/", None), "/")
        self.assertEqual(self.web.with_tab("/", "x&msg=hack"), "/")

    def test_error_tab_finds_the_tab_of_the_first_problem(self):
        self.assertEqual(self.web.error_tab(["Formulár (odpad): chýba typ"]), "odbery")
        self.assertEqual(self.web.error_tab(["a@b: e-mail chýba alebo nie je platný"]), "kontakt")

    def test_channels_used_lists_the_channels_of_all_subscriptions_in_order(self):
        r = {"subscriptions": {"odpad": {
            "zohor": {"types": ["plast"], "channels": ["calendar", "email"]},
            "chorvatsky_grob": {"types": ["bio"]},
            "empty": {"types": [], "channels": ["invite"]}}}}
        self.assertEqual(self.web.channels_used(r), ["E-mail", "Kalendár (odkaz)"])

    def test_channels_used_reads_a_module_without_features(self):
        self.assertEqual(self.web.channels_used({"subscriptions": {"x": {"types": ["a"], "channels": ["invite"]}}}),
                         ["Pozvánka do kalendára (e-mail)"])
        self.assertEqual(self.web.channels_used({}), [])

    def test_pill_escapes_and_uses_a_default_colour(self):
        self.assertEqual(self.web.pill("<b>", ""), '<span class="pill" style="--c:#637069">&lt;b&gt;</span>')
        self.assertIn("--c:#123456", self.web.pill("A", "#123456"))

    def test_dot_is_empty_without_a_colour(self):
        self.assertEqual(self.web.dot(""), "")
        self.assertEqual(self.web.dot("#fff"), '<span class="dot" style="--c:#fff" aria-hidden="true"></span>')


class SummaryAndItemsTests(WebTestCase):
    ITEM = {"date": dt.date.today() + dt.timedelta(days=1), "place": "Zohor", "place_color": "#7c3aed",
            "what": "Plast", "color": "#facc15", "source": "PDF", "module": "Vývoz odpadu"}

    def test_summary_is_empty_without_subscriptions_or_with_errors(self):
        cfg = self.web.resolved(self.web.read_raw())
        self.assertEqual(self.web.summary_html(cfg, {"subscriptions": {}}), "")
        with mock.patch.object(self.web.core, "recipient_errors", return_value=["x"]):
            self.assertEqual(self.web.summary_html(cfg, {"subscriptions": {"odpad": {}}}), "")

    def test_summary_shows_the_next_date_places_and_channels(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = {"subscriptions": {"odpad": {"zohor": {"types": ["plast"], "channels": ["email", "invite"]}}}}
        with mock.patch.object(self.web, "upcoming_items", return_value=[self.ITEM]), \
                mock.patch.object(self.web.core, "recipient_errors", return_value=[]):
            html = self.web.summary_html(cfg, r)
        self.assertIn("<b>Zajtra</b>", html)
        self.assertIn('<span class="pill" style="--c:#7c3aed">Zohor</span>', html)
        self.assertIn("Plast", html)
        self.assertIn("E-mail, Pozvánka do kalendára (e-mail)", html)
        self.assertEqual(html.count('class="card"'), 3)

    def test_summary_without_dates_shows_a_note_and_the_module_summary(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = {"subscriptions": {"odpad": {}}}
        with mock.patch.object(self.web, "upcoming_items", return_value=[]), \
                mock.patch.object(self.web.core, "recipient_errors", return_value=[]), \
                mock.patch.object(self.web.MODULES["odpad"], "summary", return_value="Súhrn"):
            html = self.web.summary_html(cfg, r)
        self.assertIn("Žiadny termín v najbližších 30 dňoch.", html)
        self.assertIn("Súhrn", html)
        self.assertIn("<p>–</p>", html)

    def test_upcoming_items_adds_the_module_title_and_sorts(self):
        cfg = self.web.resolved(self.web.read_raw())
        later = dict(self.ITEM, date=self.ITEM["date"] + dt.timedelta(days=3))
        rows = [{k: v for k, v in x.items() if k != "module"} for x in (later, self.ITEM)]
        with mock.patch.object(self.web.MODULES["odpad"], "upcoming_detail", return_value=rows) as ud:
            items = self.web.upcoming_items(cfg, {"subscriptions": {"odpad": {}, "unknown": {}}}, 30)
        self.assertEqual([i["date"] for i in items], [self.ITEM["date"], later["date"]])
        self.assertEqual(items[0]["module"], self.web.MODULES["odpad"].title)
        self.assertEqual(ud.call_args.args[3], 30)


class RecipientFormTabsTests(WebTestCase):
    def setUp(self):
        super().setUp()
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "subscriptions": {},
             "allowed": {"odpad": ["chorvatsky_grob"]}}]})

    def test_own_page_has_tabs_guard_and_opens_the_subscriptions_tab_first(self):
        status, _, body = self.call("GET", "/", user="eva")
        self.assertEqual(status, "200 OK")
        for key in ("terminy", "odbery", "kontakt"):
            self.assertIn(f'id="tab_page_{key}"', body)
        self.assertIn('id="tab_page_odbery" value="odbery" checked', body)
        self.assertNotIn('id="tab_page_povolenia"', body)
        self.assertIn('<form method="post" action="/save" data-guard>', body)
        self.assertIn("beforeunload", body)

    def test_the_tab_query_opens_that_tab(self):
        _, _, body = self.call("GET", "/", user="eva", query="tab=kontakt")
        self.assertIn('id="tab_page_kontakt" value="kontakt" checked', body)

    def test_admin_view_has_the_permissions_tab(self):
        _, _, body = self.call("GET", "/admin/user", user="morky", groups="admins", query="id=eva1")
        self.assertIn('id="tab_page_povolenia"', body)

    def test_an_error_opens_the_tab_with_the_error_badge(self):
        self.write_raw_config({"recipients": [{"id": "eva1", "email": "eva@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "eva1", "admin_view": "1", "email": "not-an-email", "enabled": "on"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn('id="tab_page_kontakt" value="kontakt" checked', body)
        self.assertRegex(body, r'for="tab_page_kontakt" class="tab-l">Kontakt <span class="tab-b tab-b-err"')

    def test_save_returns_to_the_same_tab(self):
        status, loc, _ = self.call("POST", "/save", user="eva", form={
            "id": "eva1", "email": "eva@example.com", "enabled": "on", "tab_page": "kontakt"})
        self.assertEqual(status, "303 See Other")
        self.assertTrue(loc.startswith("/?tab=kontakt&msg="), loc)

    def test_page_without_a_guarded_form_has_no_guard_script(self):
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertNotIn("beforeunload", body)

    def test_page_without_any_form_script_has_no_script(self):
        _, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertNotIn("<script>", body)
        self.assertNotIn('<dialog id="confirm"', body)

    def test_delete_user_asks_in_the_confirm_dialog(self):
        self.write_raw_config({"recipients": [{"id": "r1", "email": "eva@example.com", "name": "Eva", "subscriptions": {}}]})
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertIn('data-confirm="Naozaj chcete zmazať používateľa Eva?" data-detail="eva@example.com" '
                      'data-ok-label="Zmazať"', body)
        self.assertNotIn("onsubmit=\"return confirm('Zmazať", body)
        self.assertIn('<dialog id="confirm" class="confirm"', body)
        self.assertIn("Táto akcia sa nedá vrátiť.", body)
        self.assertIn(self.web.CONFIRM_JS, body)

    def test_delete_confirm_falls_back_to_the_email_without_a_name(self):
        self.write_raw_config({"recipients": [{"id": "r1", "email": "jan@example.com", "subscriptions": {}}]})
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertIn('data-confirm="Naozaj chcete zmazať používateľa jan@example.com?"', body)

    def test_confirm_script_sends_the_form_only_after_yes(self):
        js = self.web.CONFIRM_JS
        self.assertIn("e.preventDefault();f=t;", js)
        self.assertIn("if(d.returnValue==='yes'&&f)f.submit();", js)
        self.assertIn("if(!confirm(t.dataset.confirm))e.preventDefault();", js)  # fallback without <dialog>
        self.assertIn('<button value="no" class="secondary" autofocus>Zrušiť</button>', self.web.CONFIRM_HTML)
        self.assertIn("dialog.confirm::backdrop", self.web.CSS)

    def test_guard_script_opens_the_tab_of_an_invalid_field(self):
        self.assertIn("addEventListener('invalid'", self.web.GUARD_JS)
        self.assertIn("filter(([k])=>!k.startsWith('tab_'))", self.web.GUARD_JS)

    def test_css_shows_the_unsaved_changes_note(self):
        self.assertIn('.dirty .actions::before{content:"Máte neuložené zmeny"', self.web.CSS)


class RecipientFormMobilTabTests(WebTestCase):
    def test_mobil_tab_and_pushform_appear_with_a_push_subscription_and_topic(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-topic1",
             "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["push"],
                 "reminders": [{"days_before": 1, "at": "18:00"}], "collection_at": "05:00"}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}]})
        status, _, body = self.call("GET", "/", user="eva")
        self.assertEqual(status, "200 OK")
        self.assertIn('id="tab_page_mobil"', body)
        self.assertIn("cn-topic1", body)
        self.assertIn('<form id="pushform" method="post" action="/push/guide"', body)
        # the pushform stays outside the main /save form (forms must not nest)
        self.assertLess(body.index("</form>"), body.index('<form id="pushform"'))

    def test_no_mobil_tab_without_the_push_channel(self):
        self.write_raw_config({"recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com",
             "subscriptions": {"odpad": {"chorvatsky_grob": {
                 "types": ["bio"], "channels": ["email"],
                 "reminders": [{"days_before": 1, "at": "18:00"}], "collection_at": "05:00"}}},
             "allowed": {"odpad": ["chorvatsky_grob"]}}]})
        status, _, body = self.call("GET", "/", user="eva")
        self.assertEqual(status, "200 OK")
        self.assertNotIn('id="tab_page_mobil"', body)
        self.assertNotIn('<form id="pushform"', body)


class SettingsTabsTests(WebTestCase):
    def test_settings_page_has_tabs_and_opens_the_tab_from_the_query(self):
        status, _, body = self.call("GET", "/admin/settings", user="morky", groups="admins", query="tab=smtp")
        self.assertEqual(status, "200 OK")
        for key in ("stav", "vseobecne", "smtp", "moduly", "mobil"):
            self.assertIn(f'id="tab_settings_{key}"', body)
        self.assertIn('id="tab_settings_smtp" value="smtp" checked', body)
        self.assertIn('<form method="post" action="/admin/settings" data-guard>', body)

    def test_settings_save_returns_to_the_same_tab(self):
        status, loc, body = self.call("POST", "/admin/settings", user="morky", groups="admins", form={
            "admin_email": "admin@example.com", "smtp_port": "587", "tab_settings": "mobil",
            "m_odpad_enabled": "on", **{f"m_odpad_{o}_{k}": v for o in ("chorvatsky_grob", "zohor")
                                        for k, v in (("pdf_interval_hours", "24"), ("sheets_interval_days", "7"))}})
        self.assertEqual(status, "303 See Other", body)
        self.assertTrue(loc.startswith("/admin/settings?tab=mobil&msg="), loc)


class DropUnallowedTests(WebTestCase):
    def test_removes_not_allowed_features_and_empty_modules(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = {"allowed": {"odpad": ["zohor"]}, "subscriptions": {"odpad": {"zohor": {}, "chorvatsky_grob": {}}}}
        self.assertEqual(self.web.drop_unallowed(r, cfg), ["Vývoz odpadu – Chorvátsky Grob"])
        self.assertEqual(r["subscriptions"], {"odpad": {"zohor": {}}})
        r = {"subscriptions": {"odpad": {"zohor": {}}}}
        self.web.drop_unallowed(r, cfg)
        self.assertEqual(r["subscriptions"], {})

    def test_keeps_other_keys_and_unknown_shapes(self):
        cfg = self.web.resolved(self.web.read_raw())
        r = {"allowed": {}, "subscriptions": {"odpad": "bad", "x": {"a": 1}}}
        self.assertEqual(self.web.drop_unallowed(r, cfg), [])
        self.assertEqual(r["subscriptions"], {"odpad": "bad", "x": {"a": 1}})
        self.assertEqual(self.web.drop_unallowed({}, cfg), [])


class UserLabelTests(WebTestCase):
    def test_name_and_email_without_the_old_login(self):
        self.assertEqual(self.web.user_label({"name": "Ján", "email": "j@x.sk", "username": "jan"}),
                         "Ján · j@x.sk")

    def test_without_login_and_name(self):
        self.assertEqual(self.web.user_label({"name": "Jarka", "email": "j@x.sk", "username": ""}), "Jarka · j@x.sk")
        self.assertEqual(self.web.user_label({"email": "j@x.sk"}), "j@x.sk")
        self.assertEqual(self.web.user_label({"id": "a1"}), "a1")

    def test_label_shows_a_different_notification_email(self):
        self.assertEqual(self.web.user_label({"name": "Ján", "login_email": "j@x.sk", "email": "n@x.sk"}),
                         "Ján · j@x.sk · upozornenia n@x.sk")
        self.assertEqual(self.web.user_label({"login_email": "j@x.sk", "email": "J@x.sk"}), "j@x.sk")

    def test_switch_has_no_dashes_for_a_user_without_login(self):
        self.write_raw_config({"recipients": [{"id": "u1", "email": "a@b.cd", "name": "Jarka", "subscriptions": {}}]})
        _, _, body = self.call("GET", "/admin/user", user="morky", groups="admins", query="id=u1")
        self.assertIn('<option value="u1" selected>Jarka · a@b.cd</option>', body)


class AddUserPermissionsTests(WebTestCase):
    def test_add_form_has_the_module_and_feature_checkboxes(self):
        _, _, body = self.call("GET", "/admin/users", user="morky", groups="admins")
        self.assertIn("<legend>Moduly a funkcionality</legend>", body)
        self.assertIn('name="allow_odpad"', body)
        self.assertIn('name="allow_odpad_chorvatsky_grob"', body)
        self.assertIn('name="allow_odpad_zohor"', body)

    def test_add_with_a_feature_saves_it_and_opens_the_subscriptions_tab(self):
        status, loc, _ = self.call("POST", "/admin/users/add", user="morky", groups="admins", form={
            "login_email": "n@example.com", "name": "N", "allow_odpad": "on", "allow_odpad_chorvatsky_grob": "on"})
        self.assertEqual(status, "303 See Other")
        r = self.read_raw_config()["recipients"][0]
        self.assertEqual(r["allowed"], {"odpad": ["chorvatsky_grob"]})
        self.assertIn(f"/admin/user?id={r['id']}&tab=odbery&msg=", loc)

    def test_add_without_a_feature_opens_the_permissions_tab(self):
        status, loc, _ = self.call("POST", "/admin/users/add", user="morky", groups="admins", form={
            "login_email": "n@example.com"})
        self.assertEqual(status, "303 See Other")
        self.assertIn("&tab=povolenia&msg=", loc)
        self.assertEqual(self.read_raw_config()["recipients"][0]["allowed"], {})


class PlainModule(core.Module):
    key = "plain"
    title = "Bez funkcionalít"

    def form_html(self, cfg, sub, prefix, features=None):
        return f'<input name="{prefix}x">'

    def form_parse(self, form, old_sub, cfg, prefix, features=None):
        return {"x": 1} if f"{prefix}x" in form else None


class ModulePermissionTests(WebTestCase):
    def cfg(self):
        return self.web.resolved(self.web.read_raw())

    def test_allowed_from_form_needs_the_module_checkbox(self):
        cfg = self.cfg()
        self.assertEqual(self.web.allowed_from_form({"allow_odpad_zohor": "on"}, cfg), {})
        self.assertEqual(self.web.allowed_from_form({"allow_odpad": "on", "allow_odpad_zohor": "on"}, cfg),
                         {"odpad": ["zohor"]})

    def test_allowed_errors_for_a_module_without_a_feature(self):
        cfg = self.cfg()
        self.assertEqual(len(self.web.allowed_errors({"odpad": []}, cfg)), 1)
        self.assertEqual(self.web.allowed_errors({"odpad": ["zohor"]}, cfg), [])
        self.assertEqual(self.web.allowed_errors({}, cfg), [])

    def test_has_permissions(self):
        cfg = self.cfg()
        self.assertTrue(self.web.has_permissions({"allowed": {"odpad": ["zohor"]}}, cfg))
        self.assertFalse(self.web.has_permissions({"allowed": {"odpad": []}}, cfg))
        self.assertFalse(self.web.has_permissions({}, cfg))

    def test_allowed_html_has_the_module_checkbox_above_its_features(self):
        html = self.web.allowed_html(self.cfg(), {"allowed": {"odpad": ["zohor"]}})
        self.assertIn('<div class="perm"><label><input type="checkbox" name="allow_odpad" checked> Vývoz odpadu</label>', html)
        self.assertIn('<div class="perm-f">', html)
        self.assertLess(html.index('name="allow_odpad"'), html.index('name="allow_odpad_zohor"'))
        self.assertIn(".perm:has(>label input:not(:checked))>.perm-f{display:none}", self.web.CSS)

    def test_allowed_html_marks_a_disabled_module(self):
        raw = self.web.read_raw()
        raw["modules"]["odpad"]["enabled"] = False
        html = self.web.allowed_html(self.web.resolved(raw), {})
        self.assertIn("Vývoz odpadu (vypnutý)", html)

    def test_admin_save_with_the_module_but_no_feature_is_an_error(self):
        self.write_raw_config({"recipients": [{"id": "jan1", "email": "jan@example.com", "subscriptions": {}}]})
        status, _, body = self.call("POST", "/save", user="morky", groups="admins", form={
            "id": "jan1", "admin_view": "1", "email": "jan@example.com", "enabled": "on", "allow_odpad": "on"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("zaškrtnite aspoň jednu funkcionalitu", body)

    def test_add_user_with_the_module_but_no_feature_is_an_error(self):
        status, _, body = self.call("POST", "/admin/users/add", user="morky", groups="admins", form={
            "email": "n@example.com", "allow_odpad": "on"})
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("zaškrtnite aspoň jednu funkcionalitu", body)

    def test_module_without_features_needs_the_permission_in_the_form(self):
        plain = PlainModule()
        with mock.patch.dict(self.web.MODULES, {"plain": plain}):
            cfg = self.cfg()
            self.assertEqual([k for k, *_ in self.web.visible_modules(cfg, {}, admin=False)], [])
            self.assertEqual([k for k, *_ in self.web.visible_modules(cfg, {"allowed": {"plain": []}}, admin=False)],
                             ["plain"])
            self.assertEqual([k for k, *_ in self.web.visible_modules(cfg, {}, admin=True)], ["odpad", "plain"])
            self.assertEqual(self.web.allowed_from_form({"allow_plain": "on"}, cfg), {"plain": []})
            r = {"allowed": {}, "subscriptions": {"plain": {"x": 1}}}
            self.assertEqual(self.web.drop_unallowed(r, cfg), ["Bez funkcionalít"])
            self.assertEqual(r["subscriptions"], {})

    def test_admin_own_save_ignores_a_module_without_permission(self):
        plain = PlainModule()
        with mock.patch.dict(self.web.MODULES, {"plain": plain}):
            cfg = self.cfg()
            r = self.web.recipient_from_form({"email": "m@example.com", "m_plain_x": "on"}, {"id": "m"}, cfg,
                                             admin_view=False, admin=True)
        self.assertNotIn("allowed", r)
        self.assertEqual(r["subscriptions"], {})

    def test_admin_own_save_keeps_a_module_without_features_when_already_allowed(self):
        plain = PlainModule()
        with mock.patch.dict(self.web.MODULES, {"plain": plain}):
            cfg = self.cfg()
            old = {"id": "m", "allowed": {"plain": []}}
            r = self.web.recipient_from_form({"email": "m@example.com", "m_plain_x": "on"}, old, cfg,
                                             admin_view=False, admin=True)
        self.assertEqual(r["allowed"], {"plain": []})
        self.assertEqual(r["subscriptions"], {"plain": {"x": 1}})


class InviteSyncLaterTests(WebTestCase):
    SUB = {"types": ["bio"], "channels": ["invite"]}

    def smtp_raw(self, recipients=()):
        self.write_raw_config({"smtp": {"host": "smtp.invalid", "from": "n@example.com"},
                               "recipients": list(recipients)})

    def test_uses_invite(self):
        self.assertTrue(self.web.uses_invite({"subscriptions": {"odpad": {"zohor": self.SUB}}}))
        self.assertTrue(self.web.uses_invite({"subscriptions": {"x": self.SUB}}))
        self.assertFalse(self.web.uses_invite({"subscriptions": {"odpad": {"zohor": {"types": ["bio"]}}}}))
        self.assertFalse(self.web.uses_invite(None))

    def test_run_later_runs_the_function_in_a_thread_and_logs_an_error(self):
        done = []
        with mock.patch.object(self.web.threading, "Thread") as thread:
            self.web.run_later(done.append, 1)
            work = thread.call_args.kwargs["target"]
            self.assertTrue(thread.call_args.kwargs["daemon"])
            work()
        self.assertEqual(done, [1])
        with mock.patch.object(self.web.threading, "Thread") as thread, \
                self.assertLogs("notifier", "ERROR") as logs:
            self.web.run_later(lambda: 1 / 0)
            thread.call_args.kwargs["target"]()
        self.assertIn("background job", logs.output[0])

    def test_run_later_starts_a_real_thread(self):
        import threading
        ev = threading.Event()
        self.web.run_later(ev.set)
        self.assertTrue(ev.wait(5))

    def test_sync_invites_later_takes_only_recipients_with_the_invite_channel(self):
        self.smtp_raw()
        raw = self.web.read_raw()
        with mock.patch.object(self.web, "run_later") as later:
            self.web.sync_invites_later(raw, [{"id": "a", "subscriptions": {"x": self.SUB}},
                                              {"id": "b", "subscriptions": {}}, None])
        fn, cfg, keys = later.call_args.args
        self.assertIs(fn, self.web.invites.sync_now)
        self.assertEqual(keys, {"a"})

    def test_sync_invites_later_does_nothing_without_smtp_or_keys(self):
        raw = self.web.read_raw()
        with mock.patch.object(self.web, "run_later") as later:
            self.web.sync_invites_later(raw, [{"id": "a", "subscriptions": {"x": self.SUB}}])
            self.smtp_raw()
            self.web.sync_invites_later(self.web.read_raw(), [{"id": "b", "subscriptions": {}}])
        later.assert_not_called()

    def test_save_that_removes_the_invite_channel_syncs_at_once(self):
        self.smtp_raw([{"id": "eva1", "username": "eva", "email": "eva@example.com",
                        "subscriptions": {"odpad": {"chorvatsky_grob": dict(self.SUB, collection_at="05:00",
                                                                           reminders=[{"days_before": 1, "at": "18:00"}])}},
                        "allowed": {"odpad": ["chorvatsky_grob"]}}])
        with mock.patch.object(self.web, "run_later") as later:
            status, _, body = self.call("POST", "/save", user="eva", form={
                "id": "eva1", "email": "eva@example.com", "enabled": "on"})
        self.assertEqual(status, "303 See Other", body)
        self.assertEqual(later.call_args.args[2], {"eva1"})

    def test_delete_of_a_user_with_invites_syncs_at_once(self):
        self.smtp_raw([{"id": "u1", "email": "a@b.cd", "subscriptions": {"odpad": {"zohor": self.SUB}}}])
        with mock.patch.object(self.web, "run_later") as later:
            status, _, _ = self.call("POST", "/admin/users/delete", user="morky", groups="admins", form={"id": "u1"})
        self.assertEqual(status, "303 See Other")
        self.assertEqual(later.call_args.args[2], {"u1"})

    def test_settings_save_syncs_every_recipient_with_invites(self):
        self.smtp_raw([{"id": "u1", "email": "a@b.cd", "subscriptions": {"odpad": {"zohor": self.SUB}}},
                       {"id": "u2", "email": "c@d.ef", "subscriptions": {}}])
        form = {"admin_email": "admin@example.com", "smtp_port": "587", "smtp_host": "smtp.invalid",
                "smtp_from": "n@example.com",
                **{f"m_odpad_{o}_{k}": v for o in ("chorvatsky_grob", "zohor")
                   for k, v in (("pdf_interval_hours", "24"), ("sheets_interval_days", "7"))}}
        with mock.patch.object(self.web, "run_later") as later:
            status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins", form=form)
        self.assertEqual(status, "303 See Other", body)
        self.assertEqual(later.call_args.args[2], {"u1"})



class TestMailButtonTests(WebTestCase):
    """The test e-mail button sits in the Kontakt tab, the action bar has only Uložiť."""

    def test_channel_codes_takes_subscriptions_with_types(self):
        r = {"subscriptions": {"odpad": {"zohor": {"types": ["plast"], "channels": ["push"]},
                                         "chorvatsky_grob": {"types": [], "channels": ["invite"]}}}}
        self.assertEqual(self.web.channel_codes(r), {"push"})
        self.assertEqual(self.web.channel_codes(None), set())

    def test_button_is_in_the_contact_tab_and_the_bar_has_only_save(self):
        ident = self.web.Identity({"HTTP_REMOTE_USER": "eva"})
        html = self.web.recipient_form(ident, self.web.read_raw(), {"email": "a@b.cd"}, admin_view=False)
        contact = html[html.index('<section class="tab-p" data-tab="kontakt"'):]
        contact = contact[:contact.index("</section>")]
        self.assertIn('formaction="/test-mail">Poslať testovací e-mail</button>', contact)
        self.assertIn('<div class="actions"><button type="submit">Uložiť</button></div>', html)
        self.assertIn(".field-act{", self.web.CSS)

    def test_route_sends_only_the_e_mail_and_returns_to_the_contact_tab(self):
        self.write_raw_config({"smtp": {"host": "smtp.invalid", "from": "n@example.com"}, "recipients": [
            {"id": "eva1", "username": "eva", "email": "eva@example.com", "push_topic": "cn-abc",
             "subscriptions": {}, "allowed": {"odpad": ["zohor"]}}]})
        form = {"id": "eva1", "email": "eva@example.com", "enabled": "on", "tab_page": "kontakt",
                "m_odpad_zohor_type_plast": "on", "m_odpad_zohor_collection_at": "05:00",
                "m_odpad_zohor_ch_push": "on", "m_odpad_zohor_rem_days_0": "1", "m_odpad_zohor_rem_at_0": "18:00"}
        with mock.patch.object(core.Pusher, "send") as push:
            status, loc, body = self.call("POST", "/test-mail", user="eva", form=form)
        self.assertEqual(status, "303 See Other", body)
        push.assert_not_called()
        self.assertEqual(self.sent[0][0], "eva@example.com")
        self.assertTrue(loc.startswith("/?tab=kontakt&msg="), loc)


# ----------------------------------------------------------------------- API

TOKEN = "t" * 40


class ApiTests(WebTestCase):
    """The /api/ routes: the token in data/api_token replaces the Authelia login."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(self.web, "run_later", side_effect=lambda fn, *a: fn(*a))
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_token(self, value=TOKEN):
        with open(os.path.join(self.tmp.name, "api_token"), "w", encoding="utf-8") as f:
            f.write(value + "\n")

    def api(self, method, path, body=None, token=TOKEN, remote_addr="172.18.0.2", raw_body=None, auth=None):
        env = {"REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": "", "REMOTE_ADDR": remote_addr}
        if auth is not None:
            env["HTTP_AUTHORIZATION"] = auth
        elif token:
            env["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        data = raw_body if raw_body is not None else (json.dumps(body).encode() if body is not None else b"")
        env["CONTENT_LENGTH"] = str(len(data))
        env["wsgi.input"] = io.BytesIO(data)
        out = {}
        resp = b"".join(self.web.app(env, lambda status, headers: out.update(status=status, headers=dict(headers))))
        return out["status"], out["headers"], resp.decode("utf-8")

    def move(self, **extra):
        return {"obec": "chorvatsky_grob", "from": "2026-12-24", "to": "2026-12-23", "types": ["zko"],
                "area": "chgrob", **extra}

    def test_api_is_off_without_a_token_file(self):
        status, headers, body = self.api("GET", "/api/odpad/overrides")
        self.assertEqual(status, "404 Not Found")
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        self.assertEqual(json.loads(body), {"error": "API je vypnuté."})

    def test_missing_and_wrong_token_get_401(self):
        self.set_token()
        for kw in ({"token": None}, {"token": "x" * 40}, {"auth": "Basic abc"}, {"auth": "Bearer "}):
            status, headers, body = self.api("GET", "/api/odpad/overrides", **kw)
            self.assertEqual(status, "401 Unauthorized", kw)
            self.assertIn("Bearer", headers["WWW-Authenticate"])
            self.assertIn("error", json.loads(body))

    def test_untrusted_address_gets_403_before_the_token_check(self):
        self.web = reload_web(NOTIFIER_CONFIG=self.config_path, NOTIFIER_TRUSTED_NETS="172.18.0.0/16")
        self.set_token()
        status, _, _ = self.api("GET", "/api/odpad/overrides", remote_addr="8.8.8.8")
        self.assertEqual(status, "403 Forbidden")

    def test_get_with_the_token_needs_no_authelia_login(self):
        self.set_token()
        status, _, body = self.api("GET", "/api/odpad/overrides")
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["overrides"]["chorvatsky_grob"], [])

    def test_bearer_word_is_case_insensitive(self):
        self.set_token()
        status, _, _ = self.api("GET", "/api/odpad/overrides", auth=f"bearer {TOKEN}")
        self.assertEqual(status, "200 OK")

    def test_post_saves_the_config_and_writes_the_admin_log(self):
        self.set_token()
        status, _, body = self.api("POST", "/api/odpad/overrides", self.move())
        self.assertEqual(status, "201 Created", body)
        oid = json.loads(body)["override"]["id"]
        stored = self.read_raw_config()["modules"]["odpad"]["features"]["chorvatsky_grob"]["overrides"]
        self.assertEqual([o["id"] for o in stored], [oid])
        state = core.load_json(os.path.join(self.tmp.name, "state.json"))
        self.assertEqual(state["history"][-1]["channel"], "api")
        self.assertIn("POST /api/odpad/overrides", state["history"][-1]["what"])
        _, _, logs = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertIn(">API<", logs)

    def test_delete_removes_the_override(self):
        self.set_token()
        _, _, body = self.api("POST", "/api/odpad/overrides", self.move())
        oid = json.loads(body)["override"]["id"]
        status, _, body = self.api("DELETE", f"/api/odpad/overrides/{oid}")
        self.assertEqual(status, "200 OK", body)
        stored = self.read_raw_config()["modules"]["odpad"]["features"]["chorvatsky_grob"]["overrides"]
        self.assertEqual(stored, [])

    def test_errors_are_json_without_the_html_page(self):
        self.set_token()
        for args, status in ((("POST", "/api/odpad/overrides", self.move(types=["seko"])), "400 Bad Request"),
                             (("GET", "/api/nope"), "404 Not Found"),
                             (("GET", "/api/"), "404 Not Found"),
                             (("PUT", "/api/odpad/overrides", {}), "405 Method Not Allowed")):
            got, headers, body = self.api(*args)
            self.assertEqual(got, status, args)
            self.assertTrue(headers["Content-Type"].startswith("application/json"))
            self.assertIn("error", json.loads(body))
            self.assertNotIn("<!doctype", body)

    def test_invalid_json_and_large_body(self):
        self.set_token()
        status, _, body = self.api("POST", "/api/odpad/overrides", raw_body=b"{bad")
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("Neplatný JSON", json.loads(body)["error"])
        status, _, _ = self.api("POST", "/api/odpad/overrides", raw_body=b" " * 100_001)
        self.assertEqual(status, "413 Payload Too Large")

    def test_failed_request_changes_nothing(self):
        self.set_token()
        self.api("POST", "/api/odpad/overrides", self.move(to="x"))
        self.assertFalse(os.path.exists(self.config_path))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "state.json")))

    def test_client_ip(self):
        self.assertEqual(self.web.client_ip({"HTTP_X_REAL_IP": "1.2.3.4", "REMOTE_ADDR": "5"}), "1.2.3.4")
        self.assertEqual(self.web.client_ip({"HTTP_X_FORWARDED_FOR": "1.1.1.1, 2.2.2.2", "REMOTE_ADDR": "5"}), "1.1.1.1")
        self.assertEqual(self.web.client_ip({"REMOTE_ADDR": "5.5.5.5"}), "5.5.5.5")

    def test_api_token_reads_the_file(self):
        self.assertEqual(self.web.api_token(), "")
        self.set_token("abc")
        self.assertEqual(self.web.api_token(), "abc")

    def test_module_without_api_gets_404(self):
        self.set_token()
        with mock.patch.dict(self.web.MODULES, {"plain": core.Module()}):
            status, _, body = self.api("GET", "/api/plain/x")
        self.assertEqual(status, "404 Not Found")
        self.assertEqual(json.loads(body)["error"], "Modul nemá API.")


class ApiSettingsTests(WebTestCase):
    def form(self, **extra):
        form = {"admin_email": "admin@example.com", "smtp_port": "587", "smtp_security": "starttls",
                "m_odpad_chorvatsky_grob_pdf_interval_hours": "5",
                "m_odpad_chorvatsky_grob_sheets_interval_days": "5",
                "m_odpad_zohor_pdf_interval_hours": "5", "m_odpad_zohor_sheets_interval_days": "5"}
        form.update(extra)
        return form

    def token_path(self):
        return os.path.join(self.tmp.name, "api_token")

    def test_settings_page_has_the_api_tab_and_the_override_rows(self):
        _, _, body = self.call("GET", "/admin/settings", user="morky", groups="admins")
        self.assertIn("nie je uložený, API je vypnuté", body)
        self.assertIn("Náhradné termíny", body)
        self.assertIn("m_odpad_chorvatsky_grob_ov_count", body)
        self.assertIn("data-add-row", body)
        self.assertIn("<script>" + self.web.ADD_ROW_JS + "</script>", body)

    def test_page_without_add_row_has_no_add_row_script(self):
        _, _, body = self.call("GET", "/admin/logs", user="morky", groups="admins")
        self.assertNotIn(self.web.ADD_ROW_JS, body)

    def test_saves_and_clears_the_token(self):
        status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins",
                                    form=self.form(api_token=TOKEN))
        self.assertEqual(status, "303 See Other", body)
        with open(self.token_path(), encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), TOKEN)
        _, _, body = self.call("GET", "/admin/settings", user="morky", groups="admins")
        self.assertIn("Token API (uložený", body)
        self.call("POST", "/admin/settings", user="morky", groups="admins", form=self.form(api_token_clear="on"))
        self.assertFalse(os.path.exists(self.token_path()))

    def test_rejects_a_short_or_spaced_token(self):
        for bad in ("short", "a b" * 20, "ä" * 40):
            status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins",
                                        form=self.form(api_token=bad))
            self.assertEqual(status, "400 Bad Request", bad)
            self.assertIn("Token API musí mať", body)
        self.assertFalse(os.path.exists(self.token_path()))

    def test_saves_override_rows_from_the_settings_form(self):
        p = "m_odpad_chorvatsky_grob_"
        status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins", form=self.form(**{
            f"{p}ov_count": "1", f"{p}ov0_from": "2026-12-25", f"{p}ov0_to": "2026-12-27",
            f"{p}ov0_area": "cvoda", f"{p}ov0_t_zko": "on", f"{p}ov0_t_plast": "on"}))
        self.assertEqual(status, "303 See Other", body)
        stored = self.read_raw_config()["modules"]["odpad"]["features"]["chorvatsky_grob"]["overrides"]
        self.assertEqual([(o["from"], o["to"], o["area"], o["types"]) for o in stored],
                         [("2026-12-25", "2026-12-27", "cvoda", ["zko", "plast"])])

    def test_bad_override_row_shows_the_error(self):
        p = "m_odpad_chorvatsky_grob_"
        status, _, body = self.call("POST", "/admin/settings", user="morky", groups="admins", form=self.form(**{
            f"{p}ov_count": "1", f"{p}ov0_from": "2026-12-25", f"{p}ov0_to": "2026-12-25", f"{p}ov0_t_zko": "on"}))
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("rovnaký ako pôvodný", body)
