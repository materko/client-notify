"""
- This file holds HTML helpers for the web UI and for the forms of the modules.
- reminder_rows and parse_reminders give every module the same reminder table.
- mail_html gives every mail to a user the same HTML frame as the waste reminder.
"""

import html

MAX_REMINDERS = 4
MAIL_GREEN = "#166534"
MAIL_TEXT = "font-size:16px;line-height:1.5;"


def esc(v):
    return html.escape("" if v is None else str(v), quote=True)


def hidden(name, value):
    return f'<input type="hidden" name="{esc(name)}" value="{esc(value)}">'


def options(pairs, selected):
    return "".join(f'<option value="{esc(v)}"{" selected" if v == selected else ""}>{esc(t)}</option>'
                   for v, t in pairs)


def checkbox(name, label, checked):
    return f'<label><input type="checkbox" name="{esc(name)}"{" checked" if checked else ""}> {esc(label)}</label>'


BADGES = {"ok": ("✓", "aktívne"), "off": ("–", "bez odberu"), "err": ("!", "chyba")}


def tabs(group, items, active=None):
    """Return CSS-only tabs. items = [(key, title, html, badge)], badge is "", "ok", "off" or "err".

    - Each tab is a radio input tab_<group>. Inside a form the selected tab goes with the form,
      so the page can open the same tab again after a save or an error.
    - Every panel stays in the page, so a form around the tabs sends the inputs of all panels.
    - Without CSS all panels show one below the other.
    """
    if not items:
        return ""
    keys = [k for k, *_ in items]
    active = active if active in keys else keys[0]
    gid = f"tab_{group}"
    radios, labels, panels, css = "", "", "", []
    for key, title, body, badge in items:
        rid = f"{gid}_{key}"
        radios += (f'<input type="radio" class="tab-r" name="{esc(gid)}" id="{esc(rid)}" value="{esc(key)}"'
                   f'{" checked" if key == active else ""}>')
        mark = ""
        if badge in BADGES:
            sign, text = BADGES[badge]
            mark = f' <span class="tab-b tab-b-{badge}" title="{esc(text)}">{sign}</span>'
        labels += f'<label for="{esc(rid)}" class="tab-l">{esc(title)}{mark}</label>'
        panels += f'<section class="tab-p" data-tab="{esc(key)}" aria-label="{esc(title)}">{body}</section>'
        css.append(f'#{rid}:checked~.tab-ps>[data-tab="{key}"]{{display:block}}'
                   f'#{rid}:checked~.tab-bar>[for="{rid}"]{{color:var(--brand);border-color:var(--brand)}}'
                   f'#{rid}:focus-visible~.tab-bar>[for="{rid}"]{{outline:3px solid var(--brand);outline-offset:-3px}}')
    return (f'<div class="tabs" data-group="{esc(group)}"><style>{"".join(css)}</style>{radios}'
            f'<div class="tab-bar">{labels}</div><div class="tab-ps">{panels}</div></div>')


def reminder_rows(prefix, rems):
    """Return a table with MAX_REMINDERS rows: days before the event and the hour."""
    rems = list(rems or [])
    day_pairs = [("", "– nepoužiť –"), ("0", "v deň termínu")] + [
        (str(n), f"{n} {'deň' if n == 1 else 'dni' if n < 5 else 'dní'} pred") for n in range(1, 15)]
    rows = ""
    for i in range(MAX_REMINDERS):
        rem = rems[i] if i < len(rems) else {}
        days = "" if not rem else str(int(rem["days_before"]))
        at = rem.get("at", "18:00") if rem else "18:00"
        hours = [f"{h:02d}:00" for h in range(24)]
        if at not in hours:
            hours.insert(0, at)
        rows += (f'<tr><td><select name="{prefix}rem_days_{i}">{options(day_pairs, days)}</select></td>'
                 f'<td><select name="{prefix}rem_at_{i}">{options([(h, h) for h in hours], at)}</select></td></tr>')
    return (f'<table class="rem"><tr><th>Predstih</th><th>Čas</th></tr>{rows}</table>'
            '<p class="muted">Aplikácia beží raz za hodinu, preto čas zadávate po celých hodinách.</p>')


def parse_reminders(form, prefix):
    rems = []
    for i in range(MAX_REMINDERS):
        days, at = form.get(f"{prefix}rem_days_{i}", ""), form.get(f"{prefix}rem_at_{i}", "")
        if days != "" and at:
            rems.append({"days_before": int(days), "at": at})
    return rems


def number_field(form, name, lo, hi, label, errors):
    try:
        v = float(form.get(name, ""))
        if not lo <= v <= hi:
            raise ValueError
        return int(v) if v == int(v) else v
    except ValueError:
        errors.append(f"{label}: zadajte číslo od {lo} do {hi}")
        return None


# ------------------------------------------------------------------ mail ---

def mail_p(text, style=""):
    """Return one escaped paragraph for mail_html."""
    return f'<p style="margin:0 0 14px;{style}">{esc(text)}</p>'


def mail_note(inner_html):
    """Return a green note box for mail_html (the argument is HTML)."""
    return ('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            'style="background:#f0fdf4;border-radius:10px;margin:4px 0 14px;"><tr>'
            f'<td style="padding:14px 16px;font-size:15px;line-height:1.5;color:#14532d;">{inner_html}</td></tr></table>')


def mail_html(title, body_html, kicker="", preheader="", button=None, footer=""):
    """Return an HTML mail with the frame of the waste reminder.

    - body_html is HTML, build it with mail_p, mail_note and esc.
    - button is (label, url) or None, footer is plain text.
    """
    btn = ""
    if button and button[1]:
        btn = (f'<tr><td align="center" style="padding:10px 28px 26px;"><a href="{esc(button[1])}" '
               f'style="display:inline-block;background:{MAIL_GREEN};color:#ffffff;text-decoration:none;'
               f'font-size:15px;font-weight:600;padding:12px 22px;border-radius:8px;">{esc(button[0])}</a></td></tr>')
    foot = (f'<tr><td style="padding:16px 28px 22px;border-top:1px solid #e5e7eb;font-size:12px;line-height:1.6;'
            f'color:#6b7280;">{esc(footer)}</td></tr>' if footer else "")
    kick = (f'<div style="font-size:13px;letter-spacing:.08em;text-transform:uppercase;color:#bbf7d0;">{esc(kicker)}</div>'
            if kicker else "")
    return f"""<!DOCTYPE html>
<html lang="sk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark"><title>{esc(title)}</title></head>
<body style="margin:0;padding:0;background:#f1f5f4;">
<div style="display:none;max-height:0;overflow:hidden;">{esc(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f4;">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:14px;overflow:hidden;font-family:Segoe UI,Helvetica,Arial,sans-serif;color:#1f2937;">
<tr><td style="background:{MAIL_GREEN};padding:22px 28px;">{kick}
<div style="font-size:26px;font-weight:700;color:#ffffff;margin-top:6px;">{esc(title)}</div>
</td></tr>
<tr><td style="padding:24px 28px 8px;{MAIL_TEXT}">{body_html}</td></tr>
{btn}
{foot}
</table></td></tr></table>
</body></html>"""
