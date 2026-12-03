"""
- This module sends reminders about waste collection in Chorvátsky Grob.
- Every sheets.interval_days days the module downloads the Google Sheets tables from the web page.
- The module keeps a local copy of the tables and uses it when a download fails.
- Without a local copy the module uses the PDF data in calendar_data.json.
- A failed download or a changed table causes an e-mail to the admin.
- Every page_check.interval_hours hours the module compares the PDF files on the web page.
- A changed PDF file causes an e-mail to the admin and to all subscribers of the module.
- Every run compares the table dates with the PDF data in calendar_data.json.
- A difference between a table and the PDF data causes one e-mail to the admin.
- A reminder goes out at any run before the collection time of the subscription (collection_at, default 05:00).
- A reminder that did not go out before the collection time causes an e-mail to the admin with the reason.
"""

import collections
import csv
import datetime as dt
import hashlib
import io
import logging
import os
import re
import urllib.parse

from ... import core
from ...core import fmt_date, when_words
from ...ui import checkbox, esc, number_field, options, parse_reminders, reminder_rows

log = logging.getLogger("notifier.odpad")

HERE = os.path.dirname(os.path.abspath(__file__))
MONTHS = ["Január", "Február", "Marec", "Apríl", "Máj", "Jún", "Júl", "August",
          "September", "Október", "November", "December"]
PAGE_URL = "https://www.chorvatskygrob.sk/21931/odpadovy-kalendar"
PAGE_FAIL_LIMIT = 24  # consecutive failed page checks before the run reports a failure

SHEET_CODES = {"F52", "F26", "F12", "F6", "PKV", "PAP", "BIO", "KU"}
SHEET_TYPE_CODES = {"bio": "BIO", "ku": "KU", "plast": "PKV", "papier": "PAP"}
SHEET_ONLY_TYPES = {"seko", "akcie"}
COLLECTION_TYPES = {"zko", "bio", "ku", "plast", "papier", "papier_1100l"}
SEKO_NORMAL = {0: "7 - 17", 1: "7 - 17", 2: "7 - 17", 3: "7 - 17", 4: "7 - 17",
               5: "9 - 13", 6: "X"}

_calendars = {}


def load_calendar(settings):
    path = settings["calendar_file"]
    if path not in _calendars:
        _calendars[path] = core.load_json(path)
    return _calendars[path]


# ---------------------------------------------------------------- tables ---

def parse_sheet(csv_text, cal):
    """Parse one Google Sheets table (CSV) of the municipality.

    Return {"year", "area", "codes": {code: [date]}, "events": [(date, text)], "seko": {date: hours}}.
    """
    year = month = None
    codes, events, seko = {}, [], {}
    for row in csv.reader(io.StringIO(csv_text)):
        row = [c.strip() for c in row] + [""] * (13 - len(row))
        m = re.match(r"^(\w+)(?:\s+(\d{4}))?$", row[0])
        if m and m.group(1) in MONTHS and not row[2].isdigit():
            month = MONTHS.index(m.group(1)) + 1
            if m.group(2):
                year = int(m.group(2))
            continue
        if month is None or year is None or not row[2].isdigit():
            continue
        d = dt.date(year, month, int(row[2]))
        cells = row[4:12]
        for c in cells:
            if c in SHEET_CODES:
                codes.setdefault(c, []).append(d)
        text = " ".join(cells[0].split())
        if text and text not in SHEET_CODES and text not in ("X", "↓"):
            events.append((d, text))
        if row[12]:
            seko[d] = " ".join(row[12].split())
    if year is None or not codes.get("F52"):
        raise ValueError("unknown table format (no year or no F52 dates)")
    weekday = collections.Counter(d.weekday() for d in codes["F52"]).most_common(1)[0][0]
    by_weekday = {a["weekday"]: k for k, a in cal["zko"]["areas"].items()}
    if weekday not in by_weekday:
        raise ValueError(f"F52 falls on weekday {weekday}, no area has this weekday")
    return {"year": year, "area": by_weekday[weekday], "codes": codes,
            "events": events, "seko": seko}


def short_date(d):
    return f"{d.day}.{d.month}."


def seko_events(seko):
    """Return [(date, text)] for the days on which the collection yard has other hours."""
    out, run = [], []

    def flush():
        if run and any(d.weekday() != 6 for d in run):  # a plain Sunday is normal
            span = short_date(run[0]) + (f" – {short_date(run[-1])}" if len(run) > 1 else "")
            out.append((run[0], f"zatvorený {span}"))

    for d in sorted(seko):
        v = seko[d]
        if v.upper() == "X":
            if not (run and run[-1] + dt.timedelta(days=1) == d):
                flush()
                run = []
            run.append(d)
            continue
        flush()
        run = []
        if v != SEKO_NORMAL[d.weekday()]:
            out.append((d, f"otváracie hodiny {v}"))
    flush()
    return out


def sheet_csv_url(src):
    """Turn the URL of an embedded Google Sheets table (pubhtml) into its CSV export URL."""
    parts = urllib.parse.urlsplit(src.replace("&amp;", "&"))
    query = dict(urllib.parse.parse_qsl(parts.query))
    path = parts.path.replace("/pubhtml", "/pub")
    q = urllib.parse.urlencode({"gid": query.get("gid", "0"), "single": "true", "output": "csv"})
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, path, q, ""))


def download_tables(url, cal):
    """Download and parse all tables on the page. Return {"year|area": {"url", "csv"}}."""
    html = core.http_get(url).decode("utf-8", "replace")
    srcs = re.findall(r'<iframe[^>]+src="(https://docs\.google\.com/spreadsheets/[^"]+)"', html, re.I)
    if not srcs:
        raise RuntimeError("no Google Sheets table on the page")
    tables = {}
    for src in srcs:
        csv_url = sheet_csv_url(src)
        text = core.http_get(csv_url, timeout=60).decode("utf-8")
        p = parse_sheet(text, cal)
        tables[f"{p['year']}|{p['area']}"] = {"url": csv_url, "csv": text}
    return tables


def table_title(cal, key):
    year, area = key.split("|")
    return f"{cal['zko']['areas'][area]['name']} {year}"


def table_changes(cal, key, old_csv, new_csv):
    """Return text lines with the date changes between two versions of one table."""
    title = table_title(cal, key)
    if old_csv is None:
        return [f"  + nová tabuľka: {title}"]
    old, new = parse_sheet(old_csv, cal), parse_sheet(new_csv, cal)
    lines = []
    for code in sorted(set(old["codes"]) | set(new["codes"])):
        a, b = set(old["codes"].get(code, [])), set(new["codes"].get(code, []))
        lines += [f"  + {title}, {code}: {d.isoformat()}" for d in sorted(b - a)]
        lines += [f"  - {title}, {code}: {d.isoformat()}" for d in sorted(a - b)]
    a, b = set(old["events"]), set(new["events"])
    lines += [f"  + {title}, akcia {d.isoformat()}: {t}" for d, t in sorted(b - a)]
    lines += [f"  - {title}, akcia {d.isoformat()}: {t}" for d, t in sorted(a - b)]
    for d in sorted(set(old["seko"]) | set(new["seko"])):
        if old["seko"].get(d) != new["seko"].get(d):
            lines.append(f"  * {title}, zberný dvor {d.isoformat()}: "
                         f"{old['seko'].get(d, '-')} -> {new['seko'].get(d, '-')}")
    return lines


def refresh_tables(ctx, cal, force=False):
    """Download the tables every sheets.interval_days days. Return a note for Kuma."""
    sc, state, now = ctx.settings["sheets"], ctx.state, ctx.now
    url = ctx.settings["page_check"].get("url", PAGE_URL)
    if sc.get("enabled", True) is False:
        return "tables off"
    if not force:
        if not core.is_due(state.get("sheets_checked_at"), now,
                           dt.timedelta(days=float(sc.get("interval_days", 7)))):
            return "tables cached"
        if not core.is_due(state.get("sheets_failed_at"), now, dt.timedelta(hours=24)):
            return "tables cached"  # one retry per day after a failure

    cache = core.load_json_or_empty(sc["cache_file"])
    old_tables = cache.get("tables", {})
    try:
        new_tables = download_tables(url, cal)
    except Exception as e:
        state["sheets_failed_at"] = now.isoformat(timespec="seconds")
        log.warning("table download failed: %s", e)
        if not state.get("sheets_fail_reported"):
            copy = (f"lokálnu kópiu z {cache.get('fetched_on')}" if old_tables
                    else "údaje z PDF v calendar_data.json (lokálna kópia neexistuje)")
            ctx.admin_mail("Odpad: tabuľky sa nepodarilo načítať",
                           f"Chyba: {e}\n\nAplikácia používa {copy}.\n"
                           f"Ďalší pokus bude zajtra.\nStránka: {url}")
            state["sheets_fail_reported"] = True
        return "tables failed, cached copy used"

    changes = []
    for key, t in sorted(new_tables.items()):
        old = old_tables.get(key)
        if old is None or old["csv"] != t["csv"]:
            changes += table_changes(cal, key, old and old["csv"], t["csv"])
    if changes and old_tables:
        log.warning("tables changed: %s", "; ".join(c.strip() for c in changes))
        ctx.admin_mail("Odpad: zmena tabuliek odpadového kalendára",
                       f"Obec zmenila tabuľky na stránke:\n{url}\n\n" + "\n".join(changes) +
                       "\n\nPripomienky už idú podľa nových tabuliek.")
    elif changes:
        log.info("tables: first local copy stored (%s)", ", ".join(sorted(new_tables)))
    else:
        log.info("tables: no change")
    if state.pop("sheets_fail_reported", None):
        ctx.admin_mail("Odpad: tabuľky sú opäť dostupné",
                       "Tabuľky sa podarilo načítať. Aplikácia používa aktuálne údaje.")
    state.pop("sheets_failed_at", None)
    state["sheets_checked_at"] = now.isoformat(timespec="seconds")
    old_tables.update(new_tables)  # keep the tables of older years
    if not ctx.dry_run:
        core.save_json(sc["cache_file"], {"fetched_on": ctx.today.isoformat(), "tables": old_tables})
    return "tables updated" if changes else "tables checked"


# -------------------------------------------------------------- calendar ---

def zko_dates(cal, year, area, frequency):
    """Return the ZKO dates of one year from the rule in calendar_data.json."""
    ydata = cal["years"].get(str(year))
    if ydata is None:
        return []
    weekday = cal["zko"]["areas"][area]["weekday"]
    day = dt.date(year, 1, 1)
    while day.weekday() != weekday:
        day += dt.timedelta(days=1)
    parity = 0 if ydata["zko_biweekly_week_parity"] == "even" else 1
    moves = (ydata.get("zko_moves") or {}).get(area, {})
    out = []
    while day.year == year:
        if (frequency == "F52"
                or (frequency == "F26" and day.isocalendar()[1] % 2 == parity)
                or (frequency == "F12" and day.day <= 7)
                or (frequency == "F6" and day.day <= 7 and day.month % 2 == 0)):
            moved = moves.get(day.isoformat())
            out.append(dt.date.fromisoformat(moved) if moved else day)
        day += dt.timedelta(days=7)
    return out


class Schedule:
    """Dates per year: from a table when one exists, else from calendar_data.json."""

    def __init__(self, cal, tables):
        self.cal = cal
        self.tables = {}  # year -> {area: parsed table}
        for key, t in (tables or {}).items():
            try:
                p = parse_sheet(t["csv"], cal)
            except Exception as e:
                log.warning("local table %s is not readable: %s", key, e)
                continue
            self.tables.setdefault(p["year"], {})[p["area"]] = p

    def _tables_for(self, sub, year):
        by_area = self.tables.get(year) or {}
        area = (sub.get("zko") or {}).get("area")
        return [by_area[area]] if area in by_area else list(by_area.values())

    def items(self, sub, wtype, year):
        """Return [(date, detail)] for one subscription, one type and one year."""
        src = self._tables_for(sub, year)
        ydata = self.cal["years"].get(str(year)) or {"dates": {}}
        if wtype == "zko":
            z = sub["zko"]
            table = (self.tables.get(year) or {}).get(z["area"])
            dates = (table["codes"].get(z["frequency"], []) if table
                     else zko_dates(self.cal, year, z["area"], z["frequency"]))
            return [(d, "") for d in dates]
        if wtype in SHEET_TYPE_CODES and src:
            dates = set()
            for t in src:
                dates |= set(t["codes"].get(SHEET_TYPE_CODES[wtype], []))
            return [(d, "") for d in sorted(dates)]
        if wtype == "akcie" and src:
            by_date = {}
            for t in src:
                for d, text in t["events"]:
                    if text not in by_date.setdefault(d, []):
                        by_date[d].append(text)
            return [(d, "; ".join(texts)) for d, texts in sorted(by_date.items())]
        if wtype == "seko" and src:
            return seko_events(src[0]["seko"])
        return [(dt.date.fromisoformat(d), "") for d in ydata["dates"].get(wtype) or []]

    def covered(self, sub, wtype, year):
        """Return False when no source has data for this type and year."""
        if wtype == "zko":
            area = sub["zko"]["area"]
            return area in (self.tables.get(year) or {}) or str(year) in self.cal["years"]
        if wtype in SHEET_TYPE_CODES.keys() | SHEET_ONLY_TYPES and self._tables_for(sub, year):
            return True
        ydata = self.cal["years"].get(str(year))
        return ydata is not None and ydata["dates"].get(wtype, []) is not None

    def source(self, year):
        return "tabuľka" if year in self.tables else "PDF"


def load_schedule(settings):
    cal = load_calendar(settings)
    sc = settings["sheets"]
    cache = core.load_json_or_empty(sc["cache_file"]) if sc.get("enabled", True) else {}
    return Schedule(cal, cache.get("tables", {}))


def type_label(cal, sub, wtype, detail=""):
    label = cal["types"][wtype]
    if wtype == "zko":
        z = sub["zko"]
        label += " – {}, {}".format(cal["zko"]["areas"][z["area"]]["name"],
                                    cal["zko"]["frequencies"][z["frequency"]])
    return f"{label}: {detail}" if detail else label


# ------------------------------------------------------------- reminders ---

DEFAULT_COLLECTION_AT = "05:00"


def collection_time(sub):
    """Return the collection time of a subscription (collection_at, default 05:00)."""
    return dt.time.fromisoformat(sub.get("collection_at") or DEFAULT_COLLECTION_AT)


def collection_deadline(sub, d, tz):
    """Return the moment of the collection on date d. No reminder goes out at this moment or later."""
    return dt.datetime.combine(d, collection_time(sub), tzinfo=tz)


def sub_reminders(sub, wtype):
    return core.sorted_reminders((sub.get("reminders_by_type") or {}).get(wtype) or sub["reminders"])


def due_reminders(ctx, cal, schedule):
    """Return {email: [item, ...]} with the reminders that are due now."""
    sent = ctx.state.setdefault("sent", {})
    years = [ctx.today.year, ctx.today.year + 1]
    result = {}
    for r, sub in ctx.subscribers:
        for wtype in sub.get("types", []):
            rems = sub_reminders(sub, wtype)
            max_before = max(int(x["days_before"]) for x in rems)
            for year in years:
                for d, detail in schedule.items(sub, wtype, year):
                    if d < ctx.today or d > ctx.today + dt.timedelta(days=max_before):
                        continue
                    deadline = collection_deadline(sub, d, ctx.now.tzinfo)
                    idx = core.due_reminder(d, rems, ctx.now, deadline)
                    if idx is None:
                        continue
                    key = f"{core.recipient_key(r)}|{wtype}|{d.isoformat()}|{idx}"
                    if key in sent:
                        continue
                    result.setdefault(r["email"], []).append({
                        "key": key, "date": d, "type": wtype, "recipient": r,
                        "label": type_label(cal, sub, wtype, detail),
                        "short": cal.get("short_names", {}).get(wtype, wtype),
                        "area": area_name(cal, sub),
                        "collection_at": collection_time(sub).strftime("%H:%M"),
                    })
    return result


def area_name(cal, sub):
    """Return the name of the area of a subscription, or "" without an area."""
    area = (sub.get("zko") or {}).get("area")
    return cal["zko"]["areas"][area]["name"] if area in cal["zko"]["areas"] else ""


def reminder_message(items, today):
    items = sorted(items, key=lambda x: (x["date"], x["type"]))
    dates = sorted({i["date"] for i in items})
    collection = any(i["type"] in COLLECTION_TYPES for i in items)
    if len(dates) == 1:
        d = dates[0]
        names = ", ".join(i["short"] for i in items)
        prefix = "Vývoz odpadu" if collection else "Pripomienka"
        subject = f"{prefix} {when_words(d, today)} ({fmt_date(d)}): {names}"
    else:
        subject = "Pripomienka vývozu odpadu"
    name = items[0]["recipient"].get("name")
    lines = [f"Dobrý deň{', ' + name if name else ''},", "", "pripomíname:", ""]
    for d in dates:
        lines.append(f"{fmt_date(d)} ({when_words(d, today)}):")
        for i in items:
            if i["date"] == d:
                lines.append(f"  - {i['label']}")
        lines.append("")
    if collection:
        lines += ["Nádoby vyložte večer pred vývozom.", ""]
    lines.append(f"Kalendár: {PAGE_URL}")
    return subject, "\n".join(lines)


# colour of the bar in the HTML mail: the colour of the bin where there is one
TYPE_COLORS = {"zko": "#111827", "plast": "#facc15", "papier": "#2563eb", "papier_1100l": "#2563eb",
               "bio": "#92400e", "ku": "#ea580c", "seko": "#6b7280", "akcie": "#7c3aed"}
HTML_GREEN = "#166534"


def html_card(item):
    """Return one table row of the HTML mail with the coloured bar, the short name and the label."""
    color = TYPE_COLORS.get(item["type"], "#6b7280")
    return (
        '<tr><td style="padding:6px 0;"><table role="presentation" width="100%" cellpadding="0" '
        'cellspacing="0" style="border:1px solid #e5e7eb;border-radius:10px;"><tr>'
        f'<td width="10" style="background:{color};border-radius:10px 0 0 10px;">&nbsp;</td>'
        '<td style="padding:14px 16px;">'
        f'<div style="font-size:17px;font-weight:700;">{esc(item["short"])}</div>'
        f'<div style="font-size:14px;color:#4b5563;margin-top:2px;">{esc(item["label"])}</div>'
        '</td></tr></table></td></tr>')


def html_day_title(d, today):
    """Return e.g. "Zajtra, piatok 11. 12." for the heading of the HTML mail."""
    return f"{when_words(d, today).capitalize()}, {core.WEEKDAYS[d.weekday()]} {d.day}. {d.month}."


def reminder_html(items, today, web_url=""):
    """Return the HTML version of the reminder mail. The text version comes from reminder_message()."""
    items = sorted(items, key=lambda x: (x["date"], x["type"]))
    dates = sorted({i["date"] for i in items})
    collection = [i for i in items if i["type"] in COLLECTION_TYPES]
    area = next((i["area"] for i in items if i.get("area")), "")
    name = items[0]["recipient"].get("name")
    single = len(dates) == 1
    title = html_day_title(dates[0], today) if single else "Pripomienka vývozu odpadu"
    kicker = "Vývoz odpadu" + (f" · {area}" if area else "")
    if single and collection:
        intro = f"{when_words(dates[0], today)} sa vyváža tento odpad:"
        preheader = f"{when_words(dates[0], today).capitalize()} sa vyváža: " + \
            ", ".join(i["short"] for i in items) + "."
    else:
        intro = "pripomíname:"
        preheader = "Pripomienka: " + ", ".join(i["short"] for i in items) + "."

    rows = []
    for d in dates:
        if not single:
            rows.append('<tr><td style="padding:14px 0 2px;font-size:15px;font-weight:700;">'
                        f'{esc(fmt_date(d))} ({esc(when_words(d, today))})</td></tr>')
        rows += [html_card(i) for i in items if i["date"] == d]

    hint = ""
    if collection:
        first = collection[0]
        hint = (
            '<tr><td style="padding:12px 28px 4px;"><table role="presentation" width="100%" '
            'cellpadding="0" cellspacing="0" style="background:#f0fdf4;border-radius:10px;"><tr>'
            '<td style="padding:14px 16px;font-size:15px;line-height:1.5;color:#14532d;">'
            '<strong>Nádoby vyložte večer pred vývozom.</strong> '
            f'Vývoz začína {esc(when_words(first["date"], today))} o {esc(first["collection_at"])}.'
            '</td></tr></table></td></tr>')

    settings = (f'<a href="{esc(web_url)}" style="color:{HTML_GREEN};">nastaveniach odberu</a>'
                if web_url else "nastaveniach odberu")
    greeting = f"Dobrý deň{', ' + esc(name) if name else ''},"
    return f"""<!DOCTYPE html>
<html lang="sk"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark"><title>{esc(title)}</title></head>
<body style="margin:0;padding:0;background:#f1f5f4;">
<div style="display:none;max-height:0;overflow:hidden;">{esc(preheader)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f1f5f4;">
<tr><td align="center" style="padding:24px 12px;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px;background:#ffffff;border-radius:14px;overflow:hidden;font-family:Segoe UI,Helvetica,Arial,sans-serif;color:#1f2937;">
<tr><td style="background:{HTML_GREEN};padding:22px 28px;">
<div style="font-size:13px;letter-spacing:.08em;text-transform:uppercase;color:#bbf7d0;">{esc(kicker)}</div>
<div style="font-size:26px;font-weight:700;color:#ffffff;margin-top:6px;">{esc(title)}</div>
</td></tr>
<tr><td style="padding:24px 28px 8px;font-size:16px;line-height:1.5;">{greeting}<br>{esc(intro)}</td></tr>
<tr><td style="padding:8px 28px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0">
{"".join(rows)}
</table></td></tr>
{hint}
<tr><td align="center" style="padding:22px 28px 26px;">
<a href="{esc(PAGE_URL)}" style="display:inline-block;background:{HTML_GREEN};color:#ffffff;text-decoration:none;font-size:15px;font-weight:600;padding:12px 22px;border-radius:8px;">Odpadový kalendár obce</a>
</td></tr>
<tr><td style="padding:16px 28px 22px;border-top:1px solid #e5e7eb;font-size:12px;line-height:1.6;color:#6b7280;">
Túto pripomienku posiela {esc(core.APP_NAME)} podľa vášho odberu.<br>
Druhy odpadu, čas pripomienky a čas vývozu zmeníte v {settings}.
</td></tr>
</table></td></tr></table>
</body></html>"""


# ------------------------------------------------------------ page check ---

def page_fingerprint(url):
    """Return {PDF URL: sha256} for the PDF files on the page."""
    html = core.http_get(url).decode("utf-8", "replace")
    links = sorted({urllib.parse.urljoin(url, h)
                    for h in re.findall(r'href="([^"]+\.pdf)"', html, re.I)})
    if not links:
        raise RuntimeError("no PDF link found on the page")
    return {link: hashlib.sha256(core.http_get(link, timeout=60)).hexdigest() for link in links}


def describe_change(old, new):
    lines = []
    for link in sorted(set(new) - set(old)):
        lines.append(f"  + nový súbor:    {link}")
    for link in sorted(set(old) - set(new)):
        lines.append(f"  - odstránený:    {link}")
    for link in sorted(set(old) & set(new)):
        if old[link] != new[link]:
            lines.append(f"  * zmenený obsah: {link}")
    return lines


def check_page(ctx, force=False):
    """Compare the PDF calendars every page_check.interval_hours hours. Return False on failure."""
    pc, state, now = ctx.settings["page_check"], ctx.state, ctx.now
    url = pc.get("url", PAGE_URL)
    interval = dt.timedelta(hours=float(pc.get("interval_hours", 24)))
    if not force and not core.is_due(state.get("page_checked_at"), now, interval):
        return True
    try:
        new = page_fingerprint(url)
    except Exception as e:  # network or HTML problem: try again in the next run
        state["page_fail_count"] = state.get("page_fail_count", 0) + 1
        log.warning("page check failed (%d in a row): %s", state["page_fail_count"], e)
        return state["page_fail_count"] < PAGE_FAIL_LIMIT
    state["page_fail_count"] = 0
    state["page_checked_at"] = now.isoformat(timespec="seconds")
    old = state.get("page_fingerprint")
    if old is None:
        state["page_fingerprint"] = new
        log.info("page check: baseline stored, %d PDF files", len(new))
        return True
    if old == new:
        log.info("page check: no change")
        return True
    changes = describe_change(old, new)
    log.warning("page check: calendar changed: %s", "; ".join(c.strip() for c in changes))

    admin_body = "\n".join([
        "Obec zmenila PDF odpadového kalendára na stránke:", url, "", *changes, "",
        "Skontrolujte nové PDF a aktualizujte calendar_data.json.",
        "calendar_data.json platí pre roky a odpady, pre ktoré nie je tabuľka.",
    ])
    user_body = "\n".join([
        "Dobrý deň,", "",
        "obec zmenila odpadový kalendár na stránke:", url, "", *changes, "",
        "Pripomienky upravíme podľa nového kalendára.",
        "Do tej doby si termíny overte na stránke obce.",
    ])
    ok = True
    users = sorted({r["email"] for r, _ in ctx.subscribers} - {ctx.admin_email})
    for to in [ctx.admin_email] + users:
        try:
            if to == ctx.admin_email:
                ctx.admin_mail("Odpad: zmena odpadového kalendára", admin_body)
            else:
                ctx.mailer.send(to, "Zmena odpadového kalendára obce", user_body)
        except Exception as e:
            ok = False
            log.error("change mail to %s failed: %s", to, e)
    if ok:
        state["page_fingerprint"] = new
    else:
        state.pop("page_checked_at", None)  # retry the change mails in the next run
    return ok


def check_calendar_coverage(ctx, cal, schedule):
    """Tell the admin once when no source has data for a used type in the next 30 days."""
    year = (ctx.today + dt.timedelta(days=30)).year
    missing = sorted({t for _, sub in ctx.subscribers
                      for t in sub.get("types", []) if not schedule.covered(sub, t, year)})
    report = f"{year}: {', '.join(missing)}"
    if not missing or ctx.state.get("missing_data_reported") == report:
        return
    body = (f"Pre rok {year} nie sú údaje pre: {', '.join(missing)}.\n"
            f"Tabuľka na rok {year} na stránke obce chýba a calendar_data.json tieto údaje nemá.\n"
            f"Príjemcovia s týmto odpadom nedostanú pripomienky.\n"
            f"Pridajte termíny do calendar_data.json alebo počkajte na tabuľku: {cal['source_url']}")
    ctx.admin_mail(f"Odpad: chýbajú údaje kalendára na rok {year}", body)
    ctx.state["missing_data_reported"] = report


def pdf_table_mismatches(cal, schedule):
    """Return text lines with the dates that differ between a table and calendar_data.json."""
    lines = []
    for year in sorted(schedule.tables):
        ydata = cal["years"].get(str(year))
        if ydata is None:
            continue
        for area, table in sorted(schedule.tables[year].items()):
            title = table_title(cal, f"{year}|{area}")
            pairs = [(code, code, set(zko_dates(cal, year, area, code)))
                     for code in cal["zko"]["frequencies"]]
            for wtype, code in SHEET_TYPE_CODES.items():
                pdf = ydata["dates"].get(wtype)
                if pdf is not None:
                    pairs.append((cal.get("short_names", {}).get(wtype, wtype), code,
                                  {dt.date.fromisoformat(d) for d in pdf}))
            for name, code, pdf in pairs:
                tab = set(table["codes"].get(code, []))
                lines += [f"  {title}, {name}: len v tabuľke {d.isoformat()}" for d in sorted(tab - pdf)]
                lines += [f"  {title}, {name}: len v PDF {d.isoformat()}" for d in sorted(pdf - tab)]
    return lines


def check_pdf_vs_tables(ctx, cal, schedule):
    """Tell the admin once when the dates in a table and in calendar_data.json differ."""
    lines = pdf_table_mismatches(cal, schedule)
    report = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    if not lines:
        ctx.state.pop("mismatch_reported", None)
        return
    if ctx.state.get("mismatch_reported") == report:
        return
    log.warning("table and PDF differ: %d date(s)", len(lines))
    ctx.admin_mail("Odpad: tabuľka a PDF sa nezhodujú",
                   "Termíny v tabuľke obce a v calendar_data.json (údaje z PDF) sa líšia:\n\n"
                   + "\n".join(lines) +
                   "\n\nPripomienky idú podľa tabuľky.\n"
                   "Overte termíny v PDF a opravte calendar_data.json alebo upozornite obec.\n"
                   f"Stránka: {cal['source_url']}")
    ctx.state["mismatch_reported"] = report


NO_RUN_REASON = ("pripomienka sa pred časom vývozu neodoslala: beh aplikácie v tom čase neprebehol "
                 "(server alebo služba nebežala) alebo odber vznikol neskoro")


def check_missed(ctx, cal, schedule):
    """Tell the admin about the reminders that did not go out before the collection time.

    - The check looks at the collections whose time falls between the previous run and now.
    - The first run (no previous run in the state) only stores the time of the run.
    """
    state = ctx.state
    last = state.get("last_run_at")
    if last:
        last_at = dt.datetime.fromisoformat(last)
        sent, errors = state.get("sent", {}), state.get("send_errors", {})
        missed = []
        for r, sub in ctx.subscribers:
            for wtype in sub.get("types", []):
                rems = sub_reminders(sub, wtype)
                for year in range(last_at.year, ctx.today.year + 1):
                    for d, detail in schedule.items(sub, wtype, year):
                        deadline = collection_deadline(sub, d, ctx.now.tzinfo)
                        if not last_at < deadline <= ctx.now:
                            continue
                        idx = core.last_reminder_before(d, rems, deadline - dt.timedelta(seconds=1))
                        if idx is None:
                            continue
                        key = f"{core.recipient_key(r)}|{wtype}|{d.isoformat()}|{idx}"
                        if key in sent:
                            continue
                        reason = errors.get(key, NO_RUN_REASON)
                        who = f"{r.get('name') or r['email']} <{r['email']}>"
                        log.warning("reminder missed: to=%s type=%s date=%s reason=%s",
                                    r["email"], wtype, d.isoformat(), reason)
                        missed.append(f"  - {who}: {fmt_date(d)} (vývoz o "
                                      f"{collection_time(sub).strftime('%H:%M')}), "
                                      f"{type_label(cal, sub, wtype, detail)}\n"
                                      f"    chyba: {reason}")
        if missed:
            ctx.admin_mail("Odpad: pripomienky sa nepodarilo odoslať načas",
                           "Tieto pripomienky sa neodoslali pred časom vývozu príjemcu. "
                           "Aplikácia ich už neposiela.\n\n" + "\n".join(missed) +
                           "\n\nOverte SMTP v nastaveniach a log aplikácie.")
    state["last_run_at"] = ctx.now.isoformat(timespec="seconds")
    return len(missed) if last else 0


def fmt_ts(v):
    return v.replace("T", " ")[:16] if v else "–"


# ---------------------------------------------------------------- module ---

class Module(core.Module):
    key = "odpad"
    title = "Vývoz odpadu"
    force_words = ("page", "tables")

    def default_settings(self):
        return {"enabled": True,
                "page_check": {"url": PAGE_URL, "interval_hours": 24},
                "sheets": {"enabled": True, "interval_days": 7}}

    def resolve_settings(self, settings, data_dir):
        settings.setdefault("page_check", {}).setdefault("url", PAGE_URL)
        settings["calendar_file"] = core.resolve(
            data_dir, settings.get("calendar_file") or os.path.join(HERE, "calendar_data.json"))
        sc = settings.setdefault("sheets", {})
        sc["cache_file"] = core.resolve(
            data_dir, sc.get("cache_file") or os.path.join(data_dir, "odpad", "sheets_cache.json"))

    def subscription_errors(self, sub, settings, who):
        cal = load_calendar(settings)
        errors = []
        types = set(cal["types"])
        for t in sub.get("types", []):
            if t not in types:
                errors.append(f"{who}: neznámy typ '{t}' (povolené: {sorted(types)})")
        z = sub.get("zko") or {}
        if "zko" in sub.get("types", []) or z:
            if z.get("area") not in cal["zko"]["areas"]:
                errors.append(f"{who}: vyberte oblasť (zko.area: {sorted(cal['zko']['areas'])})")
        if "zko" in sub.get("types", []) and z.get("frequency") not in cal["zko"]["frequencies"]:
            errors.append(f"{who}: vyberte frekvenciu zmesového odpadu "
                          f"(zko.frequency: {sorted(cal['zko']['frequencies'])})")
        core.check_reminders(who, sub.get("reminders"), errors)
        for t, rems in (sub.get("reminders_by_type") or {}).items():
            if t not in types:
                errors.append(f"{who}: reminders_by_type má neznámy typ '{t}'")
            core.check_reminders(f"{who} ({t})", rems, errors)
        try:
            limit = collection_time(sub)
        except (ValueError, TypeError):
            errors.append(f"{who}: neplatný čas vývozu '{sub.get('collection_at')}' (tvar HH:MM)")
        if not errors:
            for rem in [*(sub.get("reminders") or []),
                        *[x for rems in (sub.get("reminders_by_type") or {}).values() for x in rems]]:
                if int(rem["days_before"]) <= 0 and dt.time.fromisoformat(rem.get("at", "18:00")) >= limit:
                    errors.append(f"{who}: pripomienka v deň vývozu o {rem.get('at', '18:00')} nie je pred "
                                  f"časom vývozu {limit.strftime('%H:%M')}. Zmeňte čas vývozu na neskorší "
                                  f"alebo pripomienku na skorší čas.")
        return errors

    # run
    def run(self, ctx):
        cal = load_calendar(ctx.settings)
        ok, notes = True, []
        try:
            notes.append(refresh_tables(ctx, cal, force="tables" in ctx.force))
        except Exception as e:  # e.g. the admin mail failed: the next run tries again
            ok = False
            notes.append("table refresh error")
            log.error("table refresh failed: %s", e)
        schedule = load_schedule(ctx.settings)

        sent_count = 0
        send_errors = ctx.state.setdefault("send_errors", {})
        for email, items in due_reminders(ctx, cal, schedule).items():
            subject, body = reminder_message(items, ctx.today)
            html = reminder_html(items, ctx.today, ctx.web_url)
            try:
                ctx.mailer.send(email, subject, body, html=html)
                for i in items:
                    ctx.state["sent"][i["key"]] = ctx.now.isoformat(timespec="seconds")
                    send_errors.pop(i["key"], None)
                sent_count += 1
            except Exception as e:  # the next run tries again until the collection time
                ok = False
                log.error("reminder mail to %s failed: %s", email, e)
                for i in items:
                    send_errors[i["key"]] = (f"odoslanie zlyhalo {fmt_ts(ctx.now.isoformat())}: "
                                             f"{type(e).__name__}: {e}")
        notes.append(f"{sent_count} reminder mail(s)")
        try:
            missed = check_missed(ctx, cal, schedule)
            if missed:
                ok = False
                notes.append(f"{missed} missed reminder(s)")
        except Exception as e:  # the admin mail failed: the next run reports the same reminders
            ok = False
            notes.append("missed-reminder mail failed")
            log.error("missed-reminder mail failed: %s", e)

        if not check_page(ctx, force="page" in ctx.force):
            ok = False
            notes.append("page check failed")
        try:
            check_calendar_coverage(ctx, cal, schedule)
        except Exception as e:
            ok = False
            notes.append("coverage mail failed")
            log.error("coverage mail failed: %s", e)
        try:
            check_pdf_vs_tables(ctx, cal, schedule)
        except Exception as e:
            ok = False
            notes.append("mismatch check failed")
            log.error("mismatch check failed: %s", e)

        cutoff = (ctx.today - dt.timedelta(days=60)).isoformat()
        ctx.state["sent"] = {k: v for k, v in ctx.state.get("sent", {}).items()
                             if k.split("|")[2] >= cutoff}
        ctx.state["send_errors"] = {k: v for k, v in ctx.state.get("send_errors", {}).items()
                                    if k.split("|")[2] >= cutoff}
        return ok, notes

    def upcoming(self, cfg, sub, today, days):
        settings = cfg["modules"][self.key]
        if not sub.get("types") or self.subscription_errors(sub, settings, "x"):
            return []
        cal = load_calendar(settings)
        schedule = load_schedule(settings)
        rows = []
        for wtype in sub["types"]:
            for year in (today.year, today.year + 1):
                for d, detail in schedule.items(sub, wtype, year):
                    if today <= d <= today + dt.timedelta(days=days):
                        rows.append((d, type_label(cal, sub, wtype, detail), schedule.source(year)))
        return sorted(rows)

    # web UI
    def summary(self, sub):
        return "Odpad: " + ", ".join(sub.get("types", []))

    def form_html(self, cfg, sub, prefix):
        cal = load_calendar(cfg["modules"][self.key])
        sub = sub or {"types": [], "reminders": [{"days_before": 1, "at": "18:00"}]}
        z = sub.get("zko") or {}
        types = "".join(checkbox(f"{prefix}type_{t}", label, t in sub.get("types", []))
                        for t, label in cal["types"].items())
        areas = [("", "– bez oblasti –")] + [(k, a["name"]) for k, a in cal["zko"]["areas"].items()]
        freqs = [("", "–")] + list(cal["zko"]["frequencies"].items())
        by_type = ""
        if sub.get("reminders_by_type"):
            by_type = ('<p class="muted">Tento odber má aj samostatné časy pre: '
                       + esc(", ".join(sub["reminders_by_type"])) + " (upravuje sa v config.json).</p>")
        return f"""
<h3>Odber</h3><p class="muted">Bez zaškrtnutého druhu odpadu nemáte odber vývozu odpadu.</p>{types}
<h3>Oblasť a zmesový odpad</h3>
<label>Oblasť<br><select name="{prefix}zko_area">{options(areas, z.get("area", ""))}</select></label>
<label>Frekvencia vývozu zmesového odpadu<br><select name="{prefix}zko_frequency">{options(freqs, z.get("frequency", ""))}</select></label>
<p class="muted">Oblasť určuje aj tabuľku obce, z ktorej idú ostatné termíny.</p>
<h3>Čas vývozu</h3>
<label>Vývoz začína v deň vývozu o<br><input type="time" name="{prefix}collection_at" required value="{esc(sub.get("collection_at") or DEFAULT_COLLECTION_AT)}"></label>
<p class="muted">Pripomienka, ktorá sa neodošle do tohto času (napríklad pre chybu servera), sa už nepošle.</p>
<h3>Kedy poslať pripomienku</h3>{reminder_rows(prefix, sub.get("reminders"))}{by_type}"""

    def form_parse(self, form, old_sub, cfg, prefix):
        cal = load_calendar(cfg["modules"][self.key])
        types = [t for t in cal["types"] if f"{prefix}type_{t}" in form]
        if not types:
            return None
        sub = dict(old_sub or {})
        sub["types"] = types
        area, freq = form.get(f"{prefix}zko_area", ""), form.get(f"{prefix}zko_frequency", "")
        if area:
            sub["zko"] = {"area": area, "frequency": freq} if freq else {"area": area}
        else:
            sub.pop("zko", None)
        sub["reminders"] = parse_reminders(form, prefix)
        at = form.get(f"{prefix}collection_at", "").strip()
        try:
            sub["collection_at"] = dt.time.fromisoformat(at).strftime("%H:%M") if at else DEFAULT_COLLECTION_AT
        except ValueError:
            sub["collection_at"] = at  # subscription_errors reports the bad value
        return sub

    def settings_html(self, settings, form, prefix):
        pc, sh = settings.get("page_check", {}), settings.get("sheets", {})

        def val(name, current):
            return esc(form.get(prefix + name, current))

        return f"""
<label>Kontrola PDF každých (hodín)<br><input type="number" name="{prefix}pdf_interval_hours" min="1" max="168" value="{val("pdf_interval_hours", pc.get("interval_hours", 24))}"></label>
{checkbox(prefix + "sheets_enabled", "Čítať tabuľky Google Sheets", sh.get("enabled", True))}
<label>Stiahnuť tabuľky každých (dní)<br><input type="number" name="{prefix}sheets_interval_days" min="1" max="60" value="{val("sheets_interval_days", sh.get("interval_days", 7))}"></label>"""

    def settings_parse(self, form, settings, prefix, errors):
        n = len(errors)
        pdf_h = number_field(form, prefix + "pdf_interval_hours", 1, 168, "Kontrola PDF", errors)
        sheet_d = number_field(form, prefix + "sheets_interval_days", 1, 60, "Tabuľky", errors)
        if len(errors) > n:
            return
        settings.pop("collection_at", None)  # the collection time lives in each subscription
        settings.setdefault("page_check", {})["interval_hours"] = pdf_h
        settings.setdefault("sheets", {}).update({"enabled": prefix + "sheets_enabled" in form,
                                                  "interval_days": sheet_d})

    def status_rows(self, cfg, state):
        settings = cfg["modules"][self.key]
        cal = load_calendar(settings)
        cache = core.load_json_or_empty(settings["sheets"]["cache_file"])
        tables = ", ".join(table_title(cal, k) for k in sorted(cache.get("tables", {}))) or "–"
        page = fmt_ts(state.get("page_checked_at"))
        if state.get("page_fail_count"):
            page += f" (zlyhania za sebou: {state['page_fail_count']})"
        sheets = fmt_ts(state.get("sheets_checked_at"))
        if state.get("sheets_failed_at"):
            sheets += f" – posledný pokus zlyhal {fmt_ts(state['sheets_failed_at'])}"
        return [("Posledná kontrola PDF", page), ("Posledné stiahnutie tabuliek", sheets),
                ("Lokálne tabuľky", tables)]
