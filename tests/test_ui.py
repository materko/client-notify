"""Unit tests for notifier/ui.py (HTML helpers for the web UI and module forms)."""

import unittest

from notifier import ui


class EscTests(unittest.TestCase):
    def test_none_becomes_empty_string(self):
        self.assertEqual(ui.esc(None), "")

    def test_escapes_html_and_quotes(self):
        self.assertEqual(ui.esc('<a>&"\''), "&lt;a&gt;&amp;&quot;&#x27;")

    def test_non_string_is_stringified(self):
        self.assertEqual(ui.esc(5), "5")


class HiddenTests(unittest.TestCase):
    def test_renders_hidden_input_with_escaped_value(self):
        html = ui.hidden("csrf", 'a"b')
        self.assertEqual(html, '<input type="hidden" name="csrf" value="a&quot;b">')


class OptionsTests(unittest.TestCase):
    def test_marks_selected_option(self):
        html = ui.options([("a", "Alfa"), ("b", "Beta")], "b")
        self.assertIn('<option value="a">Alfa</option>', html)
        self.assertIn('<option value="b" selected>Beta</option>', html)

    def test_no_selection_marks_nothing(self):
        html = ui.options([("a", "Alfa")], "")
        self.assertNotIn("selected", html)


class CheckboxTests(unittest.TestCase):
    def test_checked(self):
        html = ui.checkbox("x", "Label", True)
        self.assertIn('name="x"', html)
        self.assertIn("checked", html)
        self.assertIn("Label", html)

    def test_unchecked(self):
        html = ui.checkbox("x", "Label", False)
        self.assertNotIn("checked", html)


class ReminderRowsTests(unittest.TestCase):
    def test_empty_rems_renders_max_rows_with_no_selection(self):
        html = ui.reminder_rows("p_", None)
        self.assertEqual(html.count("<tr>"), ui.MAX_REMINDERS + 1)  # + header row
        self.assertEqual(html.count('value="" selected'), ui.MAX_REMINDERS)

    def test_existing_reminder_is_selected(self):
        html = ui.reminder_rows("p_", [{"days_before": 2, "at": "18:00"}])
        self.assertIn('value="2" selected', html)
        self.assertIn('value="18:00" selected', html)

    def test_non_hourly_time_is_inserted_into_the_hour_list(self):
        html = ui.reminder_rows("p_", [{"days_before": 1, "at": "18:30"}])
        self.assertIn('value="18:30" selected', html)
        # 18:30 is not one of the 24 on-the-hour options, so it must be the custom one inserted
        self.assertEqual(html.count('value="18:30"'), 1)


class ParseRemindersTests(unittest.TestCase):
    def test_parses_filled_rows_only(self):
        form = {"p_rem_days_0": "1", "p_rem_at_0": "18:00", "p_rem_days_1": "", "p_rem_at_1": ""}
        self.assertEqual(ui.parse_reminders(form, "p_"), [{"days_before": 1, "at": "18:00"}])

    def test_row_without_at_is_skipped(self):
        form = {"p_rem_days_0": "1", "p_rem_at_0": ""}
        self.assertEqual(ui.parse_reminders(form, "p_"), [])

    def test_multiple_rows(self):
        form = {"p_rem_days_0": "2", "p_rem_at_0": "08:00", "p_rem_days_1": "0", "p_rem_at_1": "18:00"}
        self.assertEqual(ui.parse_reminders(form, "p_"),
                         [{"days_before": 2, "at": "08:00"}, {"days_before": 0, "at": "18:00"}])

    def test_missing_fields_default_to_empty(self):
        self.assertEqual(ui.parse_reminders({}, "p_"), [])


class NumberFieldTests(unittest.TestCase):
    def test_valid_integer_value(self):
        errors = []
        self.assertEqual(ui.number_field({"n": "5"}, "n", 1, 10, "N", errors), 5)
        self.assertEqual(errors, [])

    def test_valid_float_value_kept_as_float(self):
        errors = []
        self.assertEqual(ui.number_field({"n": "2.5"}, "n", 1, 10, "N", errors), 2.5)

    def test_out_of_range_appends_error(self):
        errors = []
        self.assertIsNone(ui.number_field({"n": "99"}, "n", 1, 10, "N", errors))
        self.assertEqual(len(errors), 1)
        self.assertIn("N", errors[0])

    def test_non_numeric_appends_error(self):
        errors = []
        self.assertIsNone(ui.number_field({"n": "abc"}, "n", 1, 10, "N", errors))
        self.assertEqual(len(errors), 1)

    def test_missing_field_appends_error(self):
        errors = []
        self.assertIsNone(ui.number_field({}, "n", 1, 10, "N", errors))
        self.assertEqual(len(errors), 1)


if __name__ == "__main__":
    unittest.main()


class TabsTests(unittest.TestCase):
    ITEMS = [("a", "Alfa", "<p>A</p>", ""), ("b", "Beta", "<p>B</p>", "ok"), ("c", "Gama", "<p>C</p>", "err")]

    def test_empty_without_items(self):
        self.assertEqual(ui.tabs("g", []), "")

    def test_first_tab_is_active_by_default_and_for_an_unknown_key(self):
        for active in (None, "zzz"):
            html = ui.tabs("g", self.ITEMS, active)
            self.assertIn('id="tab_g_a" value="a" checked', html)
            self.assertEqual(html.count(" checked"), 1)

    def test_the_active_tab_is_checked(self):
        html = ui.tabs("g", self.ITEMS, "b")
        self.assertIn('id="tab_g_b" value="b" checked', html)
        self.assertNotIn('id="tab_g_a" value="a" checked', html)

    def test_every_panel_stays_in_the_page(self):
        html = ui.tabs("g", self.ITEMS)
        for key, _, body, _ in self.ITEMS:
            self.assertIn(f'<section class="tab-p" data-tab="{key}"', html)
            self.assertIn(body, html)

    def test_badges_and_labels(self):
        html = ui.tabs("g", self.ITEMS)
        self.assertIn('<label for="tab_g_a" class="tab-l">Alfa</label>', html)
        self.assertIn('<span class="tab-b tab-b-ok" title="aktívne">✓</span>', html)
        self.assertIn('<span class="tab-b tab-b-err" title="chyba">!</span>', html)

    def test_generated_css_shows_the_checked_panel(self):
        html = ui.tabs("g", self.ITEMS)
        self.assertIn('#tab_g_b:checked~.tab-ps>[data-tab="b"]{display:block}', html)
        self.assertIn('#tab_g_b:focus-visible~.tab-bar>[for="tab_g_b"]', html)

    def test_radio_name_and_title_are_escaped(self):
        html = ui.tabs("g", [("k", "<x>", "", "")])
        self.assertIn('name="tab_g"', html)
        self.assertIn("&lt;x&gt;", html)

    def test_badges_have_a_sign_and_a_text(self):
        self.assertEqual(set(ui.BADGES), {"ok", "off", "err"})
        for sign, text in ui.BADGES.values():
            self.assertTrue(sign and text)


class MailPTests(unittest.TestCase):
    def test_escapes_the_text(self):
        self.assertEqual(ui.mail_p("<b>hi</b>"), '<p style="margin:0 0 14px;">&lt;b&gt;hi&lt;/b&gt;</p>')

    def test_appends_the_extra_style(self):
        self.assertEqual(ui.mail_p("hi", "color:red;"), '<p style="margin:0 0 14px;color:red;">hi</p>')


class MailNoteTests(unittest.TestCase):
    def test_wraps_the_inner_html_unescaped_in_a_green_box(self):
        html = ui.mail_note("<strong>Note</strong>")
        self.assertIn("<strong>Note</strong>", html)
        self.assertIn("background:#f0fdf4", html)
        self.assertIn("color:#14532d", html)


class MailHtmlTests(unittest.TestCase):
    def test_title_and_body_are_included(self):
        html = ui.mail_html("Title", "<p>Body</p>")
        self.assertIn("<title>Title</title>", html)
        self.assertIn(">Title<", html)
        self.assertIn("<p>Body</p>", html)

    def test_title_is_escaped(self):
        html = ui.mail_html("<b>T</b>", "<p>B</p>")
        self.assertIn("<title>&lt;b&gt;T&lt;/b&gt;</title>", html)
        self.assertIn(">&lt;b&gt;T&lt;/b&gt;<", html)
        self.assertNotIn("<title><b>T</b></title>", html)

    def test_preheader_is_escaped_and_hidden(self):
        html = ui.mail_html("Title", "<p>B</p>", preheader="<x>pre</x>")
        self.assertIn('style="display:none;max-height:0;overflow:hidden;">&lt;x&gt;pre&lt;/x&gt;</div>', html)

    def test_kicker_included_when_given_and_escaped(self):
        html = ui.mail_html("Title", "<p>B</p>", kicker="<i>Kick</i>")
        self.assertIn("&lt;i&gt;Kick&lt;/i&gt;", html)
        self.assertIn("text-transform:uppercase", html)

    def test_kicker_left_out_when_empty(self):
        html = ui.mail_html("Title", "<p>B</p>")
        self.assertNotIn("text-transform:uppercase", html)

    def test_footer_included_when_given_and_escaped(self):
        html = ui.mail_html("Title", "<p>B</p>", footer="Foo & bar")
        self.assertIn("Foo &amp; bar", html)
        self.assertIn("border-top:1px solid #e5e7eb", html)

    def test_footer_left_out_when_empty(self):
        html = ui.mail_html("Title", "<p>B</p>")
        self.assertNotIn("border-top:1px solid #e5e7eb", html)

    def test_button_included_with_label_and_escaped_url(self):
        html = ui.mail_html("Title", "<p>B</p>", button=("Click me", "https://x.example/a?b=1&c=2"))
        self.assertIn('href="https://x.example/a?b=1&amp;c=2"', html)
        self.assertIn(">Click me<", html)

    def test_button_left_out_when_url_is_empty(self):
        html = ui.mail_html("Title", "<p>B</p>", button=("Click me", ""))
        self.assertNotIn("Click me", html)
        self.assertNotIn("<a href=", html)

    def test_button_left_out_when_none(self):
        html = ui.mail_html("Title", "<p>B</p>", button=None)
        self.assertNotIn("<a href=", html)
