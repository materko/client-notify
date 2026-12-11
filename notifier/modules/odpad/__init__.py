"""
- This module sends reminders about waste collection in several municipalities (features, see OBCE).
- Each municipality (obec) has its own settings, state, local table copy and calendar JSON.
- An admin allows each municipality per user in recipients[].allowed.odpad.
- Chorvátsky Grob publishes Google Sheets tables, Zohor publishes HTML tables on the web page.
- Every sheets.interval_days days the module downloads the tables from the web page.
- The module keeps a local copy of the tables and uses it when a download fails.
- Without a local copy the module uses the PDF data in calendar_data.json.
- A failed download or a changed table causes an e-mail to the admin.
- Every page_check.interval_hours hours the module compares the PDF files on the web page.
- A changed PDF file causes an e-mail to the admin and to all subscribers of the module.
- Every run compares the table dates with the PDF data in calendar_data.json.
- Overrides of the admin (replacement dates from a notice of the municipality) move or cancel single dates.
- A difference between a table and the PDF data causes one e-mail to the admin.
- A reminder goes out at any run before the collection time of the subscription (collection_at, default 05:00).
- A reminder that did not go out before the collection time causes an e-mail to the admin with the reason.
"""

import collections
import csv
import datetime as dt
import hashlib
import html.parser
import io
import logging
import os
import re
import urllib.parse

from ... import core
from ...core import fmt_date, when_words
from ...ui import (checkbox, esc, hidden, mail_html, mail_note, number_field, options, parse_reminders,
                   reminder_rows, tabs)

log = logging.getLogger("notifier.odpad")

HERE = os.path.dirname(os.path.abspath(__file__))
MONTHS = ["Január", "Február", "Marec", "Apríl", "Máj", "Jún", "Júl", "August",
          "September", "Október", "November", "December"]
PAGE_URL = "https://www.chorvatskygrob.sk/21931/odpadovy-kalendar"
ZOHOR_URL = "https://www.obeczohor.sk/18908/komunalny-odpad"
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


# ----------------------------------------------------------------- Zohor ---

ZOHOR_COLUMNS = [("1 x mesa", "M1"), ("2 x mesa", "M2"), ("plast", "PKV"), ("papier", "PAP")]
ZOHOR_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{2}|\d{4})$")


class TableParser(html.parser.HTMLParser):
    """Collect the text of every cell of every <table> as [[row cells]] per table."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables, self._row, self._cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables.append([])
        elif tag == "tr" and self.tables:
            self._row = []
            self.tables[-1].append(self._row)
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr":
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def zohor_rows(table):
    """Return [(day, month, year or None, [codes])] of one Zohor table, or [] for another table.

    - The header row gives the columns: DÁTUM, Deň, 1 x mesačne, 2 x mesačne, PLASTY, PAPIER.
    - A cell with X marks a collection.
    """
    header = next((row for row in table if any("dátum" in c.lower() for c in row)), None)
    if header is None:
        return []
    columns = {}
    for idx, cell in enumerate(header):
        low = cell.lower()
        for word, code in ZOHOR_COLUMNS:
            if word in low:
                columns[idx] = code
    if "PKV" not in columns.values():
        return []
    out = []
    for row in table:
        m = ZOHOR_DATE_RE.match(row[0]) if row else None
        if not m:
            continue
        year = int(m.group(3)) if m.group(3) else None
        year = year + 2000 if year is not None and year < 100 else year
        codes = [code for idx, code in columns.items() if idx < len(row) and row[idx].upper() == "X"]
        out.append((int(m.group(1)), int(m.group(2)), year, codes))
    return out


def zohor_tables_csv(html_text):
    """Return {year: normalised CSV text "date,codes"} from all Zohor tables on the page.

    - A row whose year differs from the most common year of its table is a typo and gets that year.
    """
    p = TableParser()
    p.feed(html_text)
    by_year = {}
    for table in p.tables:
        rows = zohor_rows(table)
        if not rows:
            continue
        year = collections.Counter(y for _, _, y, _ in rows).most_common(1)[0][0]
        for day, month, y, codes in rows:
            if y != year:
                log.warning("Zohor table: date %d.%d.%s corrected to year %d", day, month, y, year)
            if codes:
                by_year.setdefault(year, {}).setdefault(dt.date(year, month, day), set()).update(codes)
    return {year: "".join(f"{d.isoformat()},{' '.join(sorted(c))}\n" for d, c in sorted(days.items()))
            for year, days in by_year.items()}


def parse_zohor(csv_text, cal):
    """Parse the normalised CSV of one Zohor year. Return the same shape as parse_sheet()."""
    codes = {}
    for row in csv.reader(io.StringIO(csv_text)):
        if len(row) < 2:
            continue
        d = dt.date.fromisoformat(row[0])
        for code in row[1].split():
            codes.setdefault(code, []).append(d)
    if not codes:
        raise ValueError("empty Zohor table")
    year = min(d for ds in codes.values() for d in ds).year
    return {"year": year, "area": next(iter(cal["zko"]["areas"])), "codes": codes,
            "events": [], "seko": {}}


def download_zohor_tables(url, cal):
    """Download the Zohor page and read its HTML tables. Return {"year|area": {"url", "csv"}}."""
    page = core.http_get(url).decode("utf-8", "replace")
    by_year = zohor_tables_csv(page)
    if not by_year:
        raise RuntimeError("no waste table on the page")
    area = next(iter(cal["zko"]["areas"]))
    return {f"{year}|{area}": {"url": url, "csv": text} for year, text in sorted(by_year.items())}


# ---------------------------------------------------------------- obce ---

class Obec:
    """One municipality: a feature of the module with its own source, calendar JSON and state."""

    def __init__(self, key, title, page_url, calendar_name, cache_name, download, parse, pdf_pattern=None):
        self.key, self.title, self.page_url = key, title, page_url
        self.calendar_name, self.cache_name = calendar_name, cache_name
        self.download, self.parse = download, parse
        self.pdf_pattern = pdf_pattern  # only these PDF links count in the page check (None = all)

    def default_settings(self):
        return {"enabled": True, "page_check": {"url": self.page_url, "interval_hours": 24},
                "sheets": {"enabled": True, "interval_days": 7}}


OBCE = {
    "chorvatsky_grob": Obec("chorvatsky_grob", "Chorvátsky Grob", PAGE_URL, "calendar_data.json",
                            "sheets_cache.json", download_tables, parse_sheet),
    "zohor": Obec("zohor", "Zohor", ZOHOR_URL, "zohor_data.json", os.path.join("zohor", "tables_cache.json"),
                  download_zohor_tables, parse_zohor, pdf_pattern=r"KO_a_SZ|rozpis|zvoz"),
}
DEFAULT_OBEC = "chorvatsky_grob"


def obec_of(settings):
    """Return the Obec of resolved feature settings."""
    return OBCE[settings.get("obec", DEFAULT_OBEC)]


def table_title(cal, key):
    year, area = key.split("|")
    return f"{cal['zko']['areas'][area]['name']} {year}"


def table_changes(cal, key, old_csv, new_csv, parse=parse_sheet):
    """Return text lines with the date changes between two versions of one table."""
    title = table_title(cal, key)
    if old_csv is None:
        return [f"  + nová tabuľka: {title}"]
    old, new = parse(old_csv, cal), parse(new_csv, cal)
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
    obec = obec_of(ctx.settings)
    url = ctx.settings["page_check"].get("url", obec.page_url)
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
        new_tables = obec.download(url, cal)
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
            changes += table_changes(cal, key, old and old["csv"], t["csv"], obec.parse)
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
    """Return the ZKO dates of one year from the calendar JSON.

    - A year with "zko_dates" lists the dates per frequency (Zohor).
    - Else the weekday rule of the area with the week parity and the holiday moves gives the dates.
    """
    ydata = cal["years"].get(str(year))
    if ydata is None:
        return []
    if "zko_dates" in ydata:
        return [dt.date.fromisoformat(d) for d in (ydata["zko_dates"].get(frequency) or [])]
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


# ------------------------------------------------------------ overrides ---

OVERRIDE_NOTE_MAX = 200


def override_types(cal):
    """Return the waste types an override can move: the collection types of the calendar.

    - An override without types moves all these types on its original date.
    """
    return [t for t in cal["types"] if t in COLLECTION_TYPES]


def parse_date(v):
    """Return the date of an ISO text (2026-12-24), or None for an empty or invalid text."""
    try:
        return dt.date.fromisoformat(str(v or "").strip())
    except ValueError:
        return None


def override_errors(cal, o, who):
    """Return the errors of one override record (from, to, types, area, note)."""
    errors = []
    d_from, d_to = parse_date(o.get("from")), parse_date(o.get("to"))
    if d_from is None:
        errors.append(f"{who}: zadajte pôvodný dátum (tvar RRRR-MM-DD)")
    if o.get("to") not in (None, "") and d_to is None:
        errors.append(f"{who}: náhradný dátum nemá tvar RRRR-MM-DD")
    elif o.get("to") in (None, "") and not o.get("cancel"):
        errors.append(f"{who}: zadajte náhradný dátum alebo označte, že sa vývoz ruší")
    elif o.get("to") not in (None, "") and o.get("cancel"):
        errors.append(f"{who}: zadajte iba náhradný dátum, alebo iba zrušenie vývozu")
    if d_from and d_to and d_from == d_to:
        errors.append(f"{who}: náhradný dátum je rovnaký ako pôvodný")
    types = o.get("types") or []
    allowed = override_types(cal)
    if not isinstance(types, list):
        errors.append(f"{who}: druhy odpadu musia byť zoznam (prázdny = všetky)")
    elif any(t not in allowed for t in types):
        errors.append(f"{who}: neznámy druh odpadu (povolené: {allowed})")
    if (o.get("area") or "") not in ("", *cal["zko"]["areas"]):
        errors.append(f"{who}: neznáma časť obce '{o.get('area')}' (povolené: {sorted(cal['zko']['areas'])})")
    if not isinstance(o.get("note") or "", str) or len(o.get("note") or "") > OVERRIDE_NOTE_MAX:
        errors.append(f"{who}: poznámka má najviac {OVERRIDE_NOTE_MAX} znakov")
    return errors


def override_record(o, oid):
    """Return the stored form of a valid override: to=None means the collection does not take place."""
    return {"id": oid, "from": parse_date(o["from"]).isoformat(),
            "to": None if o.get("cancel") or o.get("to") in (None, "") else parse_date(o["to"]).isoformat(),
            "types": list(o.get("types") or []), "area": o.get("area") or "", "note": (o.get("note") or "").strip()}


def override_conflicts(records):
    """Return the errors of overrides with the same original date, a common type and a common area.

    - An override without types has all types.
    """
    errors = []
    for i, a in enumerate(records):
        for b in records[i + 1:]:
            if (a["from"] == b["from"] and (not a["types"] or not b["types"] or set(a["types"]) & set(b["types"]))
                    and (not a["area"] or not b["area"] or a["area"] == b["area"])):
                errors.append(f"Náhradné termíny: dátum {a['from']} je zadaný dvakrát pre rovnaký druh odpadu")
    return errors


def new_override_id():
    return os.urandom(4).hex()


def override_applies(o, sub, wtype):
    """Return True when the override moves this type for this subscription.

    - An override without types moves every collection type on its original date.
    - An override without an area applies to the whole municipality.
    - An override with an area applies to subscriptions with this area and to subscriptions without an area.
    """
    if wtype not in (o.get("types") or COLLECTION_TYPES):
        return False
    area = (sub.get("zko") or {}).get("area")
    return not o["area"] or not area or o["area"] == area


class Schedule:
    """Dates per year: from a table when one exists, else from calendar_data.json.

    - The overrides of the admin (replacement dates) move or cancel single dates after that.
    """

    def __init__(self, cal, tables, parse=parse_sheet, overrides=None):
        self.cal = cal
        self.overrides = [o for o in (overrides or []) if parse_date(o.get("from"))]
        self.tables = {}  # year -> {area: parsed table}
        for key, t in (tables or {}).items():
            try:
                p = parse(t["csv"], cal)
            except Exception as e:
                log.warning("local table %s is not readable: %s", key, e)
                continue
            self.tables.setdefault(p["year"], {})[p["area"]] = p

    def _tables_for(self, sub, year):
        by_area = self.tables.get(year) or {}
        area = (sub.get("zko") or {}).get("area")
        return [by_area[area]] if area in by_area else list(by_area.values())

    def items(self, sub, wtype, year):
        """Return [(date, detail)] for one subscription, one type and one year, with the overrides.

        - An override removes its original date and adds the replacement date with a note.
        - A replacement date in another year than the original date goes to the year of the replacement.
        - An override does nothing when the subscription has no collection on the original date.
        """
        base = self.base_items(sub, wtype, year)
        rules = [o for o in self.overrides if override_applies(o, sub, wtype)]
        if not rules:
            return base
        moved = {parse_date(o["from"]) for o in rules}
        out = [(d, detail) for d, detail in base if d not in moved]
        by_year = {year: base}
        for o in rules:
            d_from, d_to = parse_date(o["from"]), parse_date(o.get("to"))
            if d_to is None or d_to.year != year:
                continue
            if d_from.year not in by_year:
                by_year[d_from.year] = self.base_items(sub, wtype, d_from.year)
            for d, detail in by_year[d_from.year]:
                if d == d_from and all(x != d_to for x, _ in out):
                    note = f"náhradný termín za {fmt_date(d_from)}"
                    out.append((d_to, f"{detail}; {note}" if detail else note))
        return sorted(out)

    def base_items(self, sub, wtype, year):
        """Return [(date, detail)] for one subscription, one type and one year, without the overrides."""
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
    return Schedule(cal, cache.get("tables", {}), obec_of(settings).parse, settings.get("overrides"))


def page_url_of(settings):
    """Return the web page of the municipality from resolved feature settings."""
    return (settings.get("page_check") or {}).get("url") or obec_of(settings).page_url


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


def due_reminders(ctx, cal, schedule, subscribers=None, suffix="", group="email"):
    """Return {r[group]: [item, ...]} with the reminders that are due now.

    - Without subscribers the function takes the e-mail subscribers.
    - suffix ends the key in the state, so every channel keeps its own record of sent reminders.
    """
    sent = ctx.state.setdefault("sent", {})
    years = [ctx.today.year, ctx.today.year + 1]
    result = {}
    for r, sub in (ctx.email_subscribers if subscribers is None else subscribers):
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
                    key = f"{core.recipient_key(r)}|{wtype}|{d.isoformat()}|{idx}{suffix}"
                    if key in sent:
                        continue
                    result.setdefault(r[group], []).append({
                        "key": key, "date": d, "type": wtype, "recipient": r,
                        "label": type_label(cal, sub, wtype, detail),
                        "short": cal.get("short_names", {}).get(wtype, wtype),
                        "area": area_name(cal, sub),
                        "collection_at": collection_time(sub).strftime("%H:%M"),
                        "page_url": page_url_of(ctx.settings),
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
    lines.append(f"Kalendár: {items[0].get('page_url') or PAGE_URL}")
    return subject, "\n".join(lines)


def push_message(items, today):
    """Return the title and the short text of a mobile notification."""
    subject, _ = reminder_message(items, today)
    items = sorted(items, key=lambda x: (x["date"], x["type"]))
    dates = sorted({i["date"] for i in items})
    lines = []
    for d in dates:
        names = ", ".join(i["label"] for i in items if i["date"] == d)
        lines.append(f"{when_words(d, today).capitalize()} ({fmt_date(d)}): {names}" if len(dates) > 1 else names)
    if any(i["type"] in COLLECTION_TYPES for i in items):
        lines.append("Nádoby vyložte večer pred vývozom.")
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
<a href="{esc(items[0].get("page_url") or PAGE_URL)}" style="display:inline-block;background:{HTML_GREEN};color:#ffffff;text-decoration:none;font-size:15px;font-weight:600;padding:12px 22px;border-radius:8px;">Odpadový kalendár obce</a>
</td></tr>
<tr><td style="padding:16px 28px 22px;border-top:1px solid #e5e7eb;font-size:12px;line-height:1.6;color:#6b7280;">
Túto pripomienku posiela {esc(core.APP_NAME)} podľa vášho odberu.<br>
Druhy odpadu, čas pripomienky a čas vývozu zmeníte v {settings}.
</td></tr>
</table></td></tr></table>
</body></html>"""


# ------------------------------------------------------------ page check ---

def page_fingerprint(url, pattern=None):
    """Return {PDF URL: sha256} for the PDF files on the page.

    - With pattern only the PDF links that match the regular expression count (e.g. the collection plans).
    """
    html = core.http_get(url).decode("utf-8", "replace")
    links = sorted({urllib.parse.urljoin(url, h)
                    for h in re.findall(r'href="([^"]+\.pdf)"', html, re.I)
                    if not pattern or re.search(pattern, h, re.I)})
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


def change_html(obec_title, url, changes, web_url=""):
    """Return the HTML version of the mail to the users about a changed PDF calendar."""
    items = ""
    for line in changes:
        label, _, link = line.strip().partition(":")
        link = link.strip()
        name = urllib.parse.unquote(link.rstrip("/").rsplit("/", 1)[-1]) or link
        items += (f'<li style="margin:0 0 6px;">{esc(label.lstrip("+-* "))}: '
                  f'<a href="{esc(link)}" style="color:{HTML_GREEN};">{esc(name)}</a></li>')
    body = (f'<p style="margin:0 0 14px;">Dobrý deň,<br>obec {esc(obec_title)} zmenila odpadový kalendár na svojej stránke.</p>'
            + (f'<ul style="margin:0 0 14px;padding-left:20px;font-size:15px;">{items}</ul>' if items else "")
            + mail_note("<strong>Pripomienky upravíme podľa nového kalendára.</strong> "
                        "Do tej doby si termíny overte na stránke obce."))
    footer = "Tento e-mail posiela " + core.APP_NAME + " všetkým s odberom vývozu odpadu tejto obce."
    return mail_html("Obec zmenila odpadový kalendár", body, kicker=f"Vývoz odpadu · {obec_title}",
                     preheader=f"Obec {obec_title} zmenila odpadový kalendár.",
                     button=("Odpadový kalendár obce", url), footer=footer)


def check_page(ctx, force=False):
    """Compare the PDF calendars every page_check.interval_hours hours. Return False on failure."""
    pc, state, now = ctx.settings["page_check"], ctx.state, ctx.now
    obec = obec_of(ctx.settings)
    url = pc.get("url", obec.page_url)
    interval = dt.timedelta(hours=float(pc.get("interval_hours", 24)))
    if not force and not core.is_due(state.get("page_checked_at"), now, interval):
        return True
    try:
        new = page_fingerprint(url, obec.pdf_pattern)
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
    users = sorted({r["email"] for r, _ in ctx.email_subscribers} - {ctx.admin_email})
    for to in [ctx.admin_email] + users:
        try:
            if to == ctx.admin_email:
                ctx.admin_mail("Odpad: zmena odpadového kalendára", admin_body)
            else:
                ctx.mailer.send(to, f"Zmena odpadového kalendára obce {obec.title}", user_body,
                                html=change_html(obec.title, url, changes))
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
        channels = [(r, sub, "", "") for r, sub in ctx.email_subscribers] + [
            (r, sub, "|push", " (mobil)") for r, sub in getattr(ctx, "push_subscribers", [])]
        for r, sub, suffix, via in channels:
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
                        key = f"{core.recipient_key(r)}|{wtype}|{d.isoformat()}|{idx}{suffix}"
                        if key in sent:
                            continue
                        reason = errors.get(key, NO_RUN_REASON)
                        who = f"{r.get('name') or r['email']} <{r['email']}>{via}"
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


# ------------------------------------------------------------- features ---

class FeatureContext:
    """The run context of one municipality: its settings, its state and its allowed subscribers.

    - The functions of this module take a FeatureContext as ctx.
    - Admin mail subjects "Odpad: ..." become "Odpad <obec>: ...".
    """

    def __init__(self, ctx, obec_key):
        self.base = ctx
        self.obec = OBCE[obec_key]
        self.title = self.obec.title
        self.settings = ctx.settings["features"][obec_key]
        self.state = ctx.state.setdefault("features", {}).setdefault(obec_key, {})
        self.mailer, self.now, self.today = ctx.mailer, ctx.now, ctx.today
        self.pusher = getattr(ctx, "pusher", None)
        self.history = getattr(ctx, "history", None)
        self.force, self.dry_run = ctx.force, ctx.dry_run
        self.admin_email, self.web_url = ctx.admin_email, ctx.web_url
        self.subscribers = [(r, sub[obec_key]) for r, sub in ctx.subscribers
                            if isinstance(sub, dict) and isinstance(sub.get(obec_key), dict)
                            and obec_key in (((r.get("allowed") or {}).get(Module.key)) or [])]
        self.email_subscribers = [(r, s) for r, s in self.subscribers if "email" in core.channels_of(s)]
        self.push_subscribers = [(r, s) for r, s in self.subscribers
                                 if "push" in core.channels_of(s) and r.get("push_topic")]

    def admin_mail(self, subject, body):
        if subject.startswith("Odpad:"):
            subject = f"Odpad {self.title}:" + subject[len("Odpad:"):]
        self.base.admin_mail(subject, body)


def migrate_state(state):
    """Move the state of the single-municipality version into features.chorvatsky_grob (in place)."""
    old = {k: state.pop(k) for k in list(state) if k != "features"}
    if old:
        state.setdefault("features", {}).setdefault(DEFAULT_OBEC, {}).update(old)


def feature_sub_errors(sub, settings, who):
    """Return the errors of the subscription of one municipality."""
    cal = load_calendar(settings)
    errors = []
    if not isinstance(sub, dict):
        return [f"{who}: neplatný odber"]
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
    core.check_channels(who, sub, errors)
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


def run_feature(ctx):
    """Do the work of one run for one municipality. Return (ok, [short notes])."""
    cal = load_calendar(ctx.settings)
    ok, notes = True, []
    try:
        notes.append(refresh_tables(ctx, cal, force="tables" in ctx.force))
    except Exception as e:  # e.g. the admin mail failed: the next run tries again
        ok = False
        notes.append("table refresh error")
        log.error("%s: table refresh failed: %s", ctx.obec.key, e)
    schedule = load_schedule(ctx.settings)

    sent_count = 0
    sent = ctx.state.setdefault("sent", {})
    send_errors = ctx.state.setdefault("send_errors", {})
    for email, items in due_reminders(ctx, cal, schedule).items():
        subject, body = reminder_message(items, ctx.today)
        html = reminder_html(items, ctx.today, ctx.web_url)
        try:
            ctx.mailer.send(email, subject, body, html=html)
            core.record(ctx.history, ctx.now, "email", email, subject)
            for i in items:
                sent[i["key"]] = ctx.now.isoformat(timespec="seconds")
                send_errors.pop(i["key"], None)
            sent_count += 1
        except Exception as e:  # the next run tries again until the collection time
            ok = False
            log.error("%s: reminder mail to %s failed: %s", ctx.obec.key, email, e)
            core.record(ctx.history, ctx.now, "email", email, subject, False, e)
            for i in items:
                send_errors[i["key"]] = (f"odoslanie zlyhalo {fmt_ts(ctx.now.isoformat())}: "
                                         f"{type(e).__name__}: {e}")
    notes.append(f"{sent_count} reminder mail(s)")
    if ctx.push_subscribers and ctx.pusher:
        push_count, failed = 0, []
        for topic, items in due_reminders(ctx, cal, schedule, ctx.push_subscribers, "|push", "push_topic").items():
            title, text = push_message(items, ctx.today)
            try:
                ctx.pusher.send(topic, title, text, click=ctx.web_url, tags=["wastebasket"])
                core.record(ctx.history, ctx.now, "push", items[0]["recipient"]["email"], title)
                for i in items:
                    sent[i["key"]] = ctx.now.isoformat(timespec="seconds")
                    send_errors.pop(i["key"], None)
                push_count += 1
            except Exception as e:  # the next run tries again until the collection time
                ok = False
                log.error("%s: push to %s*** failed: %s", ctx.obec.key, topic[:6], e)
                core.record(ctx.history, ctx.now, "push", items[0]["recipient"]["email"], title, False, e)
                reason = f"odoslanie zlyhalo {fmt_ts(ctx.now.isoformat())}: {type(e).__name__}: {e}"
                if not any(i["key"] in send_errors for i in items):  # the admin gets one mail per reminder
                    r = items[0]["recipient"]
                    failed.append(f"  - {r.get('name') or r['email']} <{r['email']}>: {title}\n    chyba: {reason}")
                for i in items:
                    send_errors[i["key"]] = reason
        notes.append(f"{push_count} push(es)")
        if failed:
            try:
                ctx.admin_mail("Odpad: notifikácia do mobilu zlyhala",
                               "Tieto notifikácie do mobilu sa nepodarilo odoslať. Aplikácia ich skúša znova "
                               "pri každom behu až do času vývozu.\n\n" + "\n".join(failed) +
                               "\n\nOverte server ntfy v nastaveniach (tab Mobil) a log aplikácie.")
            except Exception as e:  # the missed-reminder mail reports it again at the collection time
                notes.append("push-failure mail failed")
                log.error("%s: push-failure mail failed: %s", ctx.obec.key, e)
    try:
        missed = check_missed(ctx, cal, schedule)
        if missed:
            ok = False
            notes.append(f"{missed} missed reminder(s)")
    except Exception as e:  # the admin mail failed: the next run reports the same reminders
        ok = False
        notes.append("missed-reminder mail failed")
        log.error("%s: missed-reminder mail failed: %s", ctx.obec.key, e)

    if not check_page(ctx, force="page" in ctx.force):
        ok = False
        notes.append("page check failed")
    for name, check in (("coverage", check_calendar_coverage), ("mismatch", check_pdf_vs_tables)):
        try:
            check(ctx, cal, schedule)
        except Exception as e:
            ok = False
            notes.append(f"{name} check failed")
            log.error("%s: %s check failed: %s", ctx.obec.key, name, e)

    cutoff = (ctx.today - dt.timedelta(days=60)).isoformat()
    ctx.state["sent"] = {k: v for k, v in sent.items() if k.split("|")[2] >= cutoff}
    ctx.state["send_errors"] = {k: v for k, v in send_errors.items() if k.split("|")[2] >= cutoff}
    return ok, notes


def feature_upcoming(settings, sub, today, days):
    """Return [(date, label, source)] of one municipality subscription."""
    if not sub.get("types") or feature_sub_errors(sub, settings, "x"):
        return []
    cal = load_calendar(settings)
    schedule = load_schedule(settings)
    title = obec_of(settings).title
    rows = []
    for wtype in sub["types"]:
        for year in (today.year, today.year + 1):
            for d, detail in schedule.items(sub, wtype, year):
                if today <= d <= today + dt.timedelta(days=days):
                    rows.append((d, f"{title}: {type_label(cal, sub, wtype, detail)}", schedule.source(year)))
    return rows


CALENDAR_PAST_DAYS = 30
CALENDAR_DAYS = 400


def feature_calendar_events(settings, sub, now, channel="calendar"):
    """Return the calendar events of one municipality subscription with the channel (calendar or invite).

    - One event of 1 minute for each reminder row and collection date, at the time of the reminder.
    - The types with the same date and the same reminder time share one event.
    - uid = municipality, collection date, days before and the order of the time on that day.
      A new reminder time keeps the uid, so the calendar application moves the event.
    """
    if channel not in core.channels_of(sub) or not sub.get("types") or feature_sub_errors(sub, settings, "x"):
        return []
    cal = load_calendar(settings)
    schedule = load_schedule(settings)
    obec = obec_of(settings)
    today = now.date()
    first, last = today - dt.timedelta(days=CALENDAR_PAST_DAYS), today + dt.timedelta(days=CALENDAR_DAYS)
    groups = {}  # (date, days_before, time) -> [item]
    for wtype in sub["types"]:
        rems = sub_reminders(sub, wtype)
        for year in range(first.year, last.year + 1):
            for d, detail in schedule.items(sub, wtype, year):
                if not first <= d <= last:
                    continue
                for rem in rems:
                    key = (d, int(rem["days_before"]), dt.time.fromisoformat(rem.get("at", "18:00")))
                    groups.setdefault(key, []).append((wtype, type_label(cal, sub, wtype, detail)))
    deadline_at = collection_time(sub).strftime("%H:%M")
    events, order = [], {}
    for (d, before, at) in sorted(groups):
        n = order[(d, before)] = order.get((d, before), -1) + 1
        items = sorted(groups[(d, before, at)])
        start = dt.datetime.combine(d - dt.timedelta(days=before), at, tzinfo=now.tzinfo)
        names = ", ".join(cal.get("short_names", {}).get(t, t) for t, _ in items)
        collection = any(t in COLLECTION_TYPES for t, _ in items)
        word = "Vývoz odpadu" if collection else "Pripomienka"
        lines = [f"{fmt_date(d)}:", *[f"- {label}" for _, label in items], ""]
        if collection:
            lines += [f"Vývoz začína o {deadline_at}. Nádoby vyložte večer pred vývozom.", ""]
        lines.append(f"Kalendár obce: {page_url_of(settings)}")
        events.append({
            "uid": f"odpad-{obec.key}-{d.isoformat()}-{before}-{n}",
            "start": start, "minutes": 1,
            "summary": f"{word} {when_words(d, start.date())} ({obec.title}): {names}",
            "description": "\n".join(lines), "url": page_url_of(settings),
        })
    return events


PLACE_COLORS = ["#0f766e", "#7c3aed", "#c2410c", "#be185d", "#1d4ed8", "#4d7c0f", "#a16207"]


def place_of(settings, cal, sub):
    """Return (place text, colour) of a subscription: the municipality and its area when it has more areas."""
    obec = obec_of(settings)
    areas = list(cal["zko"]["areas"])
    area = (sub.get("zko") or {}).get("area")
    text = obec.title
    if len(areas) > 1 and area in cal["zko"]["areas"]:
        name = cal["zko"]["areas"][area]["name"]
        text = name if name.startswith(obec.title) else f"{obec.title} · {name}"
    idx = list(OBCE).index(obec.key) * 3 + (areas.index(area) if area in areas else 0)
    return text, PLACE_COLORS[idx % len(PLACE_COLORS)]


def short_label(cal, sub, wtype, detail=""):
    """Return the short name of a type, with the frequency for zko and the detail of the date."""
    label = cal.get("short_names", {}).get(wtype) or cal["types"][wtype]
    if wtype == "zko":
        freq = (sub.get("zko") or {}).get("frequency")
        if freq in cal["zko"]["frequencies"]:
            label += f" · {cal['zko']['frequencies'][freq]}"
    return f"{label}: {detail}" if detail else label


def feature_upcoming_detail(settings, sub, today, days):
    """Return the next dates of one municipality subscription as dicts for the colour table of the web UI."""
    if not sub.get("types") or feature_sub_errors(sub, settings, "x"):
        return []
    cal = load_calendar(settings)
    schedule = load_schedule(settings)
    place, place_color = place_of(settings, cal, sub)
    rows = []
    for wtype in sub["types"]:
        for year in (today.year, today.year + 1):
            for d, detail in schedule.items(sub, wtype, year):
                if today <= d <= today + dt.timedelta(days=days):
                    rows.append({"date": d, "place": place, "place_color": place_color,
                                 "what": short_label(cal, sub, wtype, detail),
                                 "color": TYPE_COLORS.get(wtype, "#6b7280"), "source": schedule.source(year)})
    return rows


def feature_form_html(cal, sub, prefix):
    """Return the inputs of the subscription of one municipality. Every input name starts with prefix."""
    sub = sub or {"types": [], "reminders": [{"days_before": 1, "at": "18:00"}]}
    z = sub.get("zko") or {}
    types = "".join(checkbox(f"{prefix}type_{t}", label, t in sub.get("types", []))
                    for t, label in cal["types"].items())
    area_list = list(cal["zko"]["areas"].items())
    freqs = [("", "–")] + list(cal["zko"]["frequencies"].items())
    if len(area_list) == 1:  # one area: no choice, the field is hidden
        area_html = f'<input type="hidden" name="{prefix}zko_area" value="{esc(area_list[0][0])}">'
        area_note = ""
    else:
        areas = [("", "– bez oblasti –")] + [(k, a["name"]) for k, a in area_list]
        area_html = (f'<label>Oblasť<br><select name="{prefix}zko_area">'
                     f'{options(areas, z.get("area", ""))}</select></label>')
        area_note = '<p class="muted">Oblasť určuje aj tabuľku obce, z ktorej idú ostatné termíny.</p>'
    chosen = core.channels_of(sub)
    channels = "".join(checkbox(f"{prefix}ch_{c}", label, c in chosen) for c, label in core.CHANNELS.items())
    by_type = ""
    if sub.get("reminders_by_type"):
        by_type = ('<p class="muted">Tento odber má aj samostatné časy pre: '
                   + esc(", ".join(sub["reminders_by_type"])) + " (upravuje sa v config.json).</p>")
    return f"""
<h3>Odber</h3><p class="muted">Bez zaškrtnutého druhu odpadu nemáte odber v tejto obci.</p>{types}
<h3>Zmesový odpad</h3>
{area_html}
<label>Frekvencia vývozu zmesového odpadu<br><select name="{prefix}zko_frequency">{options(freqs, z.get("frequency", ""))}</select></label>
{area_note}
<h3>Čas vývozu</h3>
<label>Vývoz začína v deň vývozu o<br><input type="time" name="{prefix}collection_at" required value="{esc(sub.get("collection_at") or DEFAULT_COLLECTION_AT)}"></label>
<p class="muted">Pripomienka, ktorá sa neodošle do tohto času (napríklad pre chybu servera), sa už nepošle.</p>
<h3>Ako upozorniť</h3>{channels}
<p class="muted">Pozvánka a kalendár: udalosť v čase každej pripomienky. Pozvánka príde e-mailom a kalendár ju pridá sám.
Kalendár (odkaz) je odkaz na odber, nájdete ho nižšie na stránke.</p>
<h3>Kedy poslať pripomienku</h3>{reminder_rows(prefix, sub.get("reminders"))}{by_type}"""


def feature_form_parse(cal, form, old_sub, prefix):
    """Return the subscription of one municipality from the form, or None without a checked type."""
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
    sub["channels"] = [c for c in core.CHANNELS if f"{prefix}ch_{c}" in form]
    at = form.get(f"{prefix}collection_at", "").strip()
    try:
        sub["collection_at"] = dt.time.fromisoformat(at).strftime("%H:%M") if at else DEFAULT_COLLECTION_AT
    except ValueError:
        sub["collection_at"] = at  # feature_sub_errors reports the bad value
    return sub


def obec_calendar(key, settings):
    """Return the calendar JSON of a municipality from raw or resolved feature settings."""
    path = settings.get("calendar_file")
    if not path or not os.path.isabs(path):
        path = os.path.join(HERE, OBCE[key].calendar_name)
    return load_calendar({"calendar_file": path})


def short_day(d):
    """Return a date as "št 24. 12. 2026"."""
    return f"{core.WEEKDAYS[d.weekday()][:2]} {d.day}. {d.month}. {d.year}"


def override_summary(cal, o):
    """Return the cells of one override row: original date, replacement, types, area, note."""
    d_from, d_to = parse_date(o.get("from")), parse_date(o.get("to"))
    names = cal.get("short_names", {})
    return [short_day(d_from) if d_from else "–",
            ("→ " + short_day(d_to)) if d_to else
            ("zrušené" if o.get("cancel") or ("cancel" not in o and d_from) else "–"),
            ", ".join(names.get(t, t) for t in o.get("types") or []) or "všetky",
            cal["zko"]["areas"].get(o.get("area") or "", {}).get("name", "Celá obec"),
            o.get("note") or ""]


OVERRIDE_HEAD = ("Pôvodný", "Náhradný", "Druh", "Časť obce", "Poznámka")


def override_row(cal, prefix, i, o, form, submitted, today):
    """Return one override as a table row that opens on a click and shows its inputs.

    - o is the stored override, or {} for a new row.
    - After a failed save the row shows the values of the form and stays open when they differ.
    """
    p = f"{prefix}ov{i}_"

    def val(name, current):
        return form.get(p + name, current) if submitted else current

    def checked(name, current):
        return (p + name in form) if submitted else current

    now = {"from": val("from", o.get("from") or ""), "to": val("to", o.get("to") or ""),
           "cancel": checked("cancel", bool(o) and o.get("to") is None), "area": val("area", o.get("area", "")),
           "types": [t for t in override_types(cal) if checked(f"t_{t}", t in (o.get("types") or []))],
           "note": val("note", o.get("note", ""))}
    changed = submitted and (not o or checked("del", False) or now["from"] != (o.get("from") or "")
                             or now["to"] != (o.get("to") or "") or now["note"] != o.get("note", "")
                             or now["area"] != o.get("area", "") or now["types"] != (o.get("types") or [])
                             or now["cancel"] != (o.get("to") is None))
    new = not o or i == "__I__"
    if new and not any([now["from"], now["to"], now["cancel"], now["types"], now["note"].strip()]) and i != "__I__":
        return ""  # an empty new row of a failed save
    last = parse_date(o.get("to")) or parse_date(o.get("from"))
    past = " past" if o and last and last < today else ""
    cells = ("<span>Nový náhradný termín</span><span></span><span></span><span></span><span></span>" if new and not now["from"]
             else "".join(f'<span data-label="{h}">{esc(c)}</span>' for h, c in zip(OVERRIDE_HEAD, override_summary(cal, now))))
    areas = [("", "Celá obec")] + [(k, a["name"]) for k, a in cal["zko"]["areas"].items()]
    types = "".join(checkbox(f"{p}t_{t}", cal.get("short_names", {}).get(t, t), t in now["types"])
                    for t in override_types(cal))
    delete = (f'<div class="wide ovr-x">{checkbox(p + "del", "Zmazať tento termín", checked("del", False))}</div>'
              if not new else "")
    return f"""<details class="ovr{past}"{" open" if changed or i == "__I__" else ""}><summary>{cells}</summary><div class="ovr-e">{hidden(p + "id", o.get("id", ""))}
<label>Pôvodný dátum<br><input type="date" name="{p}from" value="{esc(now["from"])}"></label>
<label>Náhradný dátum<br><input type="date" name="{p}to" value="{esc(now["to"])}"></label>
<label>Časť obce<br><select name="{p}area">{options(areas, now["area"])}</select></label>
<div class="wide">{checkbox(p + "cancel", "Vývoz sa ruší (bez náhradného dátumu)", now["cancel"])}</div>
<div class="wide"><span class="muted">Druh odpadu (bez výberu = všetky vývozy v pôvodný deň)</span><div class="ovr-t">{types}</div></div>
<label class="wide">Poznámka (napríklad odkaz na oznam obce)<br><input type="text" name="{p}note" maxlength="{OVERRIDE_NOTE_MAX}" value="{esc(now["note"])}"></label>
{delete}</div></details>"""


def overrides_html(cal, settings, form, prefix, today=None):
    """Return the overrides of one municipality as a short table with a button for a new row.

    - A click on a row opens its inputs. The button adds a new open row from a template (web ADD_ROW_JS).
    - The hidden input ov_count holds the number of rows, so the parse reads the new rows too.
    """
    today = today or dt.date.today()
    stored = sorted(settings.get("overrides") or [], key=lambda o: (o.get("from", ""), o.get("id", "")))
    submitted = prefix + "ov_count" in form
    count = max(len(stored), int(form.get(prefix + "ov_count") or 0) if submitted else 0)
    rows = [override_row(cal, prefix, i, stored[i] if i < len(stored) else {}, form, submitted, today)
            for i in range(count)]
    head = "".join(f"<span>{h}</span>" for h in OVERRIDE_HEAD)
    empty = "" if any(rows) else '<p class="ovr-empty muted">Zatiaľ žiadny náhradný termín.</p>'
    template = override_row(cal, prefix, "__I__", {}, {}, False, today)
    return f"""<fieldset><legend>Náhradné termíny</legend>{hidden(prefix + "ov_count", count)}
<p class="muted">Náhradný termín presunie všetky vývozy z pôvodného dňa na nový deň. Kliknite na riadok a upravte ho. Zmeny uloží tlačidlo Uložiť.</p>
<div class="ovr-list" id="ovl-{prefix}"><div class="ovr-h">{head}</div>{empty}{"".join(rows)}</div>
<template id="ovt-{prefix}">{template}</template>
<p><button type="button" class="secondary" data-add-row="ovt-{prefix}" data-list="ovl-{prefix}" data-counter="{prefix}ov_count">+ Pridať náhradný termín</button></p>
</fieldset>"""


def overrides_parse(cal, form, prefix, title, errors):
    """Return the overrides of one municipality from the admin form. Append error texts to errors."""
    records = []
    for i in range(int(form.get(prefix + "ov_count") or 0)):
        p = f"{prefix}ov{i}_"
        o = {"from": form.get(p + "from", "").strip(), "to": form.get(p + "to", "").strip(),
             "cancel": p + "cancel" in form, "area": form.get(p + "area", ""),
             "types": [t for t in override_types(cal) if f"{p}t_{t}" in form],
             "note": form.get(p + "note", "")}
        if p + "del" in form or not (o["from"] or o["to"] or o["cancel"] or o["types"] or o["note"].strip()):
            continue
        errs = override_errors(cal, o, f"{title}: náhradný termín {o['from'] or i + 1}")
        if errs:
            errors += errs
            continue
        records.append(override_record(o, form.get(p + "id") or new_override_id()))
    errors += [f"{title}: {e}" for e in override_conflicts(records)]
    return records


def feature_settings_html(settings, form, prefix, cal=None):
    """Return the admin inputs of one municipality. Every input name starts with prefix."""
    pc, sh = settings.get("page_check", {}), settings.get("sheets", {})

    def val(name, current):
        return esc(form.get(prefix + name, current))

    return f"""
{checkbox(prefix + "enabled", "Obec je zapnutá", settings.get("enabled", True))}
<label>Kontrola PDF každých (hodín)<br><input type="number" name="{prefix}pdf_interval_hours" min="1" max="168" value="{val("pdf_interval_hours", pc.get("interval_hours", 24))}"></label>
{checkbox(prefix + "sheets_enabled", "Čítať tabuľky obce", sh.get("enabled", True))}
<label>Stiahnuť tabuľky každých (dní)<br><input type="number" name="{prefix}sheets_interval_days" min="1" max="60" value="{val("sheets_interval_days", sh.get("interval_days", 7))}"></label>
{overrides_html(cal, settings, form, prefix) if cal else ""}"""


def feature_settings_parse(form, settings, prefix, title, errors, cal=None):
    """Update the raw settings of one municipality from the form. Append error texts to errors."""
    n = len(errors)
    pdf_h = number_field(form, prefix + "pdf_interval_hours", 1, 168, f"{title}: kontrola PDF", errors)
    sheet_d = number_field(form, prefix + "sheets_interval_days", 1, 60, f"{title}: tabuľky", errors)
    overrides = overrides_parse(cal, form, prefix, title, errors) if cal and prefix + "ov_count" in form else None
    if len(errors) > n:
        return
    settings["enabled"] = prefix + "enabled" in form
    settings.setdefault("page_check", {})["interval_hours"] = pdf_h
    settings.setdefault("sheets", {}).update({"enabled": prefix + "sheets_enabled" in form,
                                              "interval_days": sheet_d})
    if overrides is not None:
        settings["overrides"] = overrides


def feature_status_rows(settings, state):
    """Return [(label, text)] of one municipality for the admin status table."""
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


# ---------------------------------------------------------------- module ---

class Module(core.Module):
    key = "odpad"
    title = "Vývoz odpadu"
    force_words = ("page", "tables")

    def default_settings(self):
        return {"enabled": True, "features": {k: o.default_settings() for k, o in OBCE.items()}}

    def migrate(self, raw):
        """Move the single-municipality config (Chorvátsky Grob) into features and allow it to its users."""
        settings = (raw.get("modules") or {}).get(self.key)
        if isinstance(settings, dict) and "features" not in settings:
            grob = {k: settings.pop(k) for k in ("page_check", "sheets", "calendar_file") if k in settings}
            settings.pop("collection_at", None)
            settings["features"] = {DEFAULT_OBEC: grob}
        for r in raw.get("recipients") or []:
            sub = (r.get("subscriptions") or {}).get(self.key)
            if isinstance(sub, dict) and "types" in sub:
                r["subscriptions"][self.key] = {DEFAULT_OBEC: sub}
                allowed = r.setdefault("allowed", {}).setdefault(self.key, [])
                if DEFAULT_OBEC not in allowed:
                    allowed.append(DEFAULT_OBEC)

    def resolve_settings(self, settings, data_dir):
        feats = settings.setdefault("features", {})
        for k, obec in OBCE.items():
            fs = feats.setdefault(k, obec.default_settings())
            fs["obec"] = k
            fs.setdefault("enabled", True)
            pc = fs.setdefault("page_check", {})
            pc.setdefault("url", obec.page_url)
            pc.setdefault("interval_hours", 24)
            fs["calendar_file"] = core.resolve(
                data_dir, fs.get("calendar_file") or os.path.join(HERE, obec.calendar_name))
            sc = fs.setdefault("sheets", {})
            sc["cache_file"] = core.resolve(
                data_dir, sc.get("cache_file") or os.path.join(data_dir, "odpad", obec.cache_name))

    def features(self, settings):
        feats = settings.get("features") or {}
        return [(k, o.title, (feats.get(k) or {}).get("enabled", True) is not False) for k, o in OBCE.items()]

    def subscription_errors(self, sub, settings, who):
        if not isinstance(sub, dict):
            return [f"{who}: neplatný odber"]
        errors = []
        for k, fsub in sub.items():
            if k not in OBCE:
                errors.append(f"{who}: neznáma obec '{k}' (povolené: {sorted(OBCE)})")
                continue
            errors += feature_sub_errors(fsub, settings["features"][k], f"{who} {OBCE[k].title}")
        return errors

    # run
    def run(self, ctx):
        migrate_state(ctx.state)
        ok, notes = True, []
        for k in OBCE:
            if ctx.settings["features"][k].get("enabled", True) is False:
                continue
            fctx = FeatureContext(ctx, k)
            if not fctx.subscribers:
                notes.append(f"{k}: no subscribers")
                continue
            f_ok, f_notes = run_feature(fctx)
            ok = ok and f_ok
            notes += [f"{k}: {n}" for n in f_notes]
        return ok, notes

    def upcoming(self, cfg, sub, today, days, features=None):
        settings = cfg["modules"][self.key]
        rows = []
        for k, fsub in (sub or {}).items():
            if k not in OBCE or (features is not None and k not in features):
                continue
            fs = settings["features"][k]
            if fs.get("enabled", True) is False or not isinstance(fsub, dict):
                continue
            rows += feature_upcoming(fs, fsub, today, days)
        return sorted(rows)

    def upcoming_detail(self, cfg, sub, today, days, features=None):
        settings = cfg["modules"][self.key]
        rows = []
        for k, fsub in (sub or {}).items():
            if k not in OBCE or (features is not None and k not in features) or not isinstance(fsub, dict):
                continue
            fs = settings["features"][k]
            if fs.get("enabled", True) is not False:
                rows += feature_upcoming_detail(fs, fsub, today, days)
        return sorted(rows, key=lambda x: (x["date"], x["place"], x["what"]))

    def calendar_events(self, cfg, sub, now, features=None, channel="calendar"):
        settings = cfg["modules"][self.key]
        events = []
        for k, fsub in (sub or {}).items():
            if k not in OBCE or (features is not None and k not in features) or not isinstance(fsub, dict):
                continue
            fs = settings["features"][k]
            if fs.get("enabled", True) is not False:
                events += feature_calendar_events(fs, fsub, now, channel)
        return events

    # web UI
    def summary(self, sub):
        parts = [f"{OBCE[k].title} ({', '.join(fsub.get('types', []))}; "
                 f"{', '.join(core.CHANNELS[c].lower() for c in core.channels_of(fsub) if c in core.CHANNELS)})"
                 for k, fsub in (sub or {}).items() if k in OBCE and isinstance(fsub, dict)]
        return "Odpad: " + "; ".join(parts)

    def _keys(self, features):
        return [k for k in OBCE if features is None or k in features]

    def form_html(self, cfg, sub, prefix, features=None):
        settings = cfg["modules"][self.key]
        keys = self._keys(features)
        if not keys:
            return '<p class="muted">Nemáte povolenú žiadnu obec. Požiadajte admina.</p>'
        items = []
        for k in keys:
            fsub = (sub or {}).get(k)
            body = feature_form_html(load_calendar(settings["features"][k]), fsub, f"{prefix}{k}_")
            items.append((k, OBCE[k].title, body, "ok" if isinstance(fsub, dict) and fsub.get("types") else "off"))
        active = next((k for k, *_, badge in items if badge == "ok"), None)
        return tabs(f"{self.key}_obec", items, active)

    def form_parse(self, form, old_sub, cfg, prefix, features=None):
        settings = cfg["modules"][self.key]
        keys = self._keys(features)
        out = {k: v for k, v in (old_sub or {}).items() if k not in keys}  # features the user cannot edit
        for k in keys:
            fsub = feature_form_parse(load_calendar(settings["features"][k]), form,
                                      (old_sub or {}).get(k), f"{prefix}{k}_")
            if fsub is not None:
                out[k] = fsub
        return out or None

    def settings_html(self, settings, form, prefix):
        feats = settings.get("features") or {}
        items = [(k, o.title, feature_settings_html(feats.get(k) or o.default_settings(), form, f"{prefix}{k}_",
                                                    obec_calendar(k, feats.get(k) or {})),
                  "ok" if (feats.get(k) or {}).get("enabled", True) is not False else "off")
                 for k, o in OBCE.items()]
        return tabs(f"{self.key}_settings", items, form.get(f"tab_{self.key}_settings"))

    def settings_parse(self, form, settings, prefix, errors):
        settings.pop("collection_at", None)  # the collection time lives in each subscription
        feats = settings.setdefault("features", {})
        for k, o in OBCE.items():
            fs = feats.setdefault(k, o.default_settings())
            feature_settings_parse(form, fs, f"{prefix}{k}_", o.title, errors, obec_calendar(k, fs))

    # API
    def api(self, method, parts, body, settings):
        """Handle /api/odpad/overrides[/<id>]: GET lists, POST adds, DELETE removes one override.

        - settings are the raw module settings. The function changes them in place.
        - Return (status, JSON object, changed).
        """
        if not parts or parts[0] != "overrides" or len(parts) > 2:
            raise core.ApiError("404 Not Found", "Neznáma cesta. Použite /api/odpad/overrides.")
        feats = settings.setdefault("features", {})
        if method == "GET" and len(parts) == 1:
            return "200 OK", {"overrides": {k: (feats.get(k) or {}).get("overrides") or [] for k in OBCE}}, False
        if method == "POST" and len(parts) == 1:
            if not isinstance(body, dict):
                raise core.ApiError("400 Bad Request", "Telo požiadavky musí byť objekt JSON.")
            key = body.get("obec")
            if key not in OBCE:
                raise core.ApiError("400 Bad Request", f"Neznáma obec '{key}' (povolené: {sorted(OBCE)}).")
            fs = feats.setdefault(key, OBCE[key].default_settings())
            cal = obec_calendar(key, fs)
            errors = override_errors(cal, body, "override")
            if errors:
                raise core.ApiError("400 Bad Request", "; ".join(errors))
            rec = override_record(body, new_override_id())
            records = (fs.get("overrides") or []) + [rec]
            errors = override_conflicts(records)
            if errors:
                raise core.ApiError("409 Conflict", "; ".join(errors))
            fs["overrides"] = records
            return "201 Created", {"obec": key, "override": rec}, True
        if method == "DELETE" and len(parts) == 2:
            for k in OBCE:
                records = (feats.get(k) or {}).get("overrides") or []
                kept = [o for o in records if o.get("id") != parts[1]]
                if len(kept) < len(records):
                    feats[k]["overrides"] = kept
                    return "200 OK", {"obec": k, "deleted": parts[1]}, True
            raise core.ApiError("404 Not Found", f"Náhradný termín '{parts[1]}' neexistuje.")
        raise core.ApiError("405 Method Not Allowed", "Povolené sú GET a POST na /overrides, DELETE na /overrides/<id>.")

    def status_rows(self, cfg, state):
        settings = cfg["modules"][self.key]
        fstates = state.get("features")
        if fstates is None:  # state of the single-municipality version, before the first run
            fstates = {DEFAULT_OBEC: state}
        rows = []
        for k, o in OBCE.items():
            rows += [(f"{o.title}: {label}", text)
                     for label, text in feature_status_rows(settings["features"][k], fstates.get(k, {}))]
        return rows
