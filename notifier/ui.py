"""
- This file holds HTML helpers for the web UI and for the forms of the modules.
- reminder_rows and parse_reminders give every module the same reminder table.
"""

import html

MAX_REMINDERS = 4


def esc(v):
    return html.escape("" if v is None else str(v), quote=True)


def hidden(name, value):
    return f'<input type="hidden" name="{esc(name)}" value="{esc(value)}">'


def options(pairs, selected):
    return "".join(f'<option value="{esc(v)}"{" selected" if v == selected else ""}>{esc(t)}</option>'
                   for v, t in pairs)


def checkbox(name, label, checked):
    return f'<label><input type="checkbox" name="{esc(name)}"{" checked" if checked else ""}> {esc(label)}</label>'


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
