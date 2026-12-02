#!/usr/bin/env python3
"""
- This script sends e-mail reminders about waste collection in Chorvátsky Grob.
- Cron starts the script once per hour.
- Each run sends the reminders that are due for each recipient in the config.
- Every sheets.interval_days days the script downloads the Google Sheets tables from the web page.
- The script keeps a local copy of the tables and uses it when a download fails.
- Without a local copy the script uses the PDF data in calendar_data.json.
- A failed download or a changed table causes an e-mail to the admin.
- Every page_check.interval_hours hours the script compares the PDF files on the web page.
- webui.py edits the same config file.
- A changed PDF file causes an e-mail to the admin and to all recipients.
- Each run sends a heartbeat to an Uptime Kuma push monitor.
- The script uses only the Python standard library (Python 3.9 or later).
"""

import argparse
import collections
import csv
import datetime as dt
import hashlib
import io
import json
import logging
import logging.handlers
import os
import re
import smtplib
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import make_msgid
from zoneinfo import ZoneInfo

try:
    import fcntl
except ImportError:  # Windows: no lock, local tests only
    fcntl = None

log = logging.getLogger("odpad-notifier")

WEEKDAYS = ["pondelok", "utorok", "streda", "štvrtok", "piatok", "sobota", "nedeľa"]
MONTHS = ["Január", "Február", "Marec", "Apríl", "Máj", "Jún", "Júl", "August",
          "September", "Október", "November", "December"]
USER_AGENT = "odpad-notifier/1.0 (+waste collection reminder)"
PAGE_URL = "https://www.chorvatskygrob.sk/21931/odpadovy-kalendar"
PAGE_FAIL_LIMIT = 24  # consecutive failed page checks before Kuma shows "down"

SHEET_CODES = {"F52", "F26", "F12", "F6", "PKV", "PAP", "BIO", "KU"}
SHEET_TYPE_CODES = {"bio": "BIO", "ku": "KU", "plast": "PKV", "papier": "PAP"}
SHEET_ONLY_TYPES = {"seko", "akcie"}
COLLECTION_TYPES = {"zko", "bio", "ku", "plast", "papier", "papier_1100l"}
SEKO_NORMAL = {0: "7 - 17", 1: "7 - 17", 2: "7 - 17", 3: "7 - 17", 4: "7 - 17",
               5: "9 - 13", 6: "X"}


# ---------------------------------------------------------------- config ---

def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def resolve(base_dir, path):
    if not path:
        return path
    return path if os.path.isabs(path) else os.path.join(base_dir, path)


def load_config(path):
    return resolve_config(load_json(path), os.path.dirname(os.path.abspath(path)))


def resolve_config(raw, base):
    """Return a copy of the config with absolute paths and default sections."""
    cfg = json.loads(json.dumps(raw))
    cfg["_base_dir"] = base
    cfg["calendar_file"] = resolve(base, cfg.get("calendar_file") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "calendar_data.json"))
    cfg["state_file"] = resolve(base, cfg.get("state_file", "state.json"))
    sheets = cfg.setdefault("sheets", {})
    sheets["cache_file"] = resolve(base, sheets.get("cache_file") or os.path.join(
        os.path.dirname(cfg["state_file"]), "sheets_cache.json"))
    smtp = cfg.setdefault("smtp", {})
    smtp["password_file"] = resolve(base, smtp.get("password_file", ""))
    log_cfg = cfg.setdefault("logging", {})
    log_cfg["file"] = resolve(base, log_cfg.get("file", ""))
    return cfg


def check_reminders(who, rems, errors):
    if not rems:
        errors.append(f"{who}: chýba aspoň jedna pripomienka")
    for rem in rems or []:
        try:
            int(rem["days_before"])
            dt.time.fromisoformat(rem.get("at", "18:00"))
        except (KeyError, ValueError, TypeError):
            errors.append(f"{who}: neplatná pripomienka {rem}")


def recipient_errors(r, cal, who=None):
    """Return a list of errors for one recipient."""
    errors = []
    who = who or r.get("email") or "recipient"
    types = set(cal["types"])
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", r.get("email") or ""):
        errors.append(f"{who}: e-mail chýba alebo nie je platný")
    for t in r.get("types", []):
        if t not in types:
            errors.append(f"{who}: neznámy typ '{t}' (povolené: {sorted(types)})")
    z = r.get("zko") or {}
    if "zko" in r.get("types", []) or z:
        if z.get("area") not in cal["zko"]["areas"]:
            errors.append(f"{who}: vyberte oblasť (zko.area: {sorted(cal['zko']['areas'])})")
    if "zko" in r.get("types", []) and z.get("frequency") not in cal["zko"]["frequencies"]:
        errors.append(f"{who}: vyberte frekvenciu zmesového odpadu (zko.frequency: {sorted(cal['zko']['frequencies'])})")
    check_reminders(who, r.get("reminders"), errors)
    for t, rems in (r.get("reminders_by_type") or {}).items():
        if t not in types:
            errors.append(f"{who}: reminders_by_type má neznámy typ '{t}'")
        check_reminders(f"{who} ({t})", rems, errors)
    return errors


def validate(cfg, cal):
    errors = []
    if not cfg.get("admin_email"):
        errors.append("admin_email is missing")
    for i, r in enumerate(cfg.get("recipients", [])):
        errors += recipient_errors(r, cal, r.get("email") or f"recipients[{i}]")
    if errors:
        raise SystemExit("Config error:\n  " + "\n  ".join(errors))


def setup_logging(cfg):
    log_cfg = cfg.get("logging", {})
    log.setLevel(getattr(logging, str(log_cfg.get("level", "INFO")).upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    use_syslog = bool(log_cfg.get("syslog")) and os.path.exists("/dev/log")
    if sys.stderr.isatty() or not use_syslog:  # under cron, syslog alone is enough
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(fmt)
        log.addHandler(h)
    if log_cfg.get("file"):
        os.makedirs(os.path.dirname(log_cfg["file"]) or ".", exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            log_cfg["file"], maxBytes=1_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
    if use_syslog:
        sh = logging.handlers.SysLogHandler(address="/dev/log")
        sh.ident = "odpad-notifier: "
        sh.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        log.addHandler(sh)


# ----------------------------------------------------------------- state ---

def load_state(path):
    if os.path.exists(path):
        return load_json(path)
    return {}


def save_state(path, state):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".state-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


class Lock:
    def __init__(self, path):
        self.path = path
        self.f = None

    def __enter__(self):
        if fcntl is None:
            return self
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.f = open(self.path, "w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another run holds the lock " + self.path)
        return self

    def __exit__(self, *exc):
        if self.f:
            self.f.close()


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


def download_tables(cfg, cal):
    """Download and parse all tables on the page. Return {"year|area": {"url", "csv"}}."""
    url = cfg.get("page_check", {}).get("url", PAGE_URL)
    html = http_get(url).decode("utf-8", "replace")
    srcs = re.findall(r'<iframe[^>]+src="(https://docs\.google\.com/spreadsheets/[^"]+)"', html, re.I)
    if not srcs:
        raise RuntimeError("no Google Sheets table on the page")
    tables = {}
    for src in srcs:
        csv_url = sheet_csv_url(src)
        text = http_get(csv_url, timeout=60).decode("utf-8")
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


def is_due(last_iso, now, interval):
    """Return True when more than the interval has passed since last_iso (10 minutes tolerance)."""
    if not last_iso:
        return True
    try:
        last = dt.datetime.fromisoformat(last_iso)
    except ValueError:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=now.tzinfo)
    return now - last >= interval - dt.timedelta(minutes=10)


def refresh_tables(cfg, cal, state, mailer, now, force=False, dry_run=False):
    """Download the tables every sheets.interval_days days. Return a note for Kuma."""
    sc = cfg["sheets"]
    if sc.get("enabled", True) is False:
        return "tables off"
    today = now.date()
    if not force:
        if not is_due(state.get("sheets_checked_at"), now,
                      dt.timedelta(days=float(sc.get("interval_days", 7)))):
            return "tables cached"
        if not is_due(state.get("sheets_failed_at"), now, dt.timedelta(hours=24)):
            return "tables cached"  # one retry per day after a failure

    cache = load_state(sc["cache_file"])
    old_tables = cache.get("tables", {})
    try:
        new_tables = download_tables(cfg, cal)
    except Exception as e:
        state["sheets_failed_at"] = now.isoformat(timespec="seconds")
        log.warning("table download failed: %s", e)
        if not state.get("sheets_fail_reported"):
            copy = (f"lokálnu kópiu z {cache.get('fetched_on')}" if old_tables
                    else "údaje z PDF v calendar_data.json (lokálna kópia neexistuje)")
            mailer.send(cfg["admin_email"], "[odpad-notifier] Tabuľky sa nepodarilo načítať",
                        f"Chyba: {e}\n\nAplikácia používa {copy}.\n"
                        f"Ďalší pokus bude zajtra.\nStránka: {cfg.get('page_check', {}).get('url', PAGE_URL)}")
            state["sheets_fail_reported"] = True
        return "tables failed, cached copy used"

    changes = []
    for key, t in sorted(new_tables.items()):
        old = old_tables.get(key)
        if old is None or old["csv"] != t["csv"]:
            changes += table_changes(cal, key, old and old["csv"], t["csv"])
    if changes and old_tables:
        log.warning("tables changed: %s", "; ".join(c.strip() for c in changes))
        mailer.send(cfg["admin_email"], "[odpad-notifier] Zmena tabuliek odpadového kalendára",
                    "Obec zmenila tabuľky na stránke:\n"
                    f"{cfg.get('page_check', {}).get('url', PAGE_URL)}\n\n" + "\n".join(changes) +
                    "\n\nPripomienky už idú podľa nových tabuliek.")
    elif changes:
        log.info("tables: first local copy stored (%s)", ", ".join(sorted(new_tables)))
    else:
        log.info("tables: no change")
    if state.pop("sheets_fail_reported", None):
        mailer.send(cfg["admin_email"], "[odpad-notifier] Tabuľky sú opäť dostupné",
                    "Tabuľky sa podarilo načítať. Aplikácia používa aktuálne údaje.")
    state.pop("sheets_failed_at", None)
    state["sheets_checked_at"] = now.isoformat(timespec="seconds")
    old_tables.update(new_tables)  # keep the tables of older years
    if not dry_run:
        save_state(sc["cache_file"], {"fetched_on": today.isoformat(), "tables": old_tables})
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

    def _tables_for(self, recipient, year):
        by_area = self.tables.get(year) or {}
        area = (recipient.get("zko") or {}).get("area")
        return [by_area[area]] if area in by_area else list(by_area.values())

    def items(self, recipient, wtype, year):
        """Return [(date, detail)] for one recipient, one type and one year."""
        src = self._tables_for(recipient, year)
        ydata = self.cal["years"].get(str(year)) or {"dates": {}}
        if wtype == "zko":
            z = recipient["zko"]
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

    def covered(self, recipient, wtype, year):
        """Return False when no source has data for this type and year."""
        if wtype == "zko":
            area = recipient["zko"]["area"]
            return area in (self.tables.get(year) or {}) or str(year) in self.cal["years"]
        if wtype in SHEET_TYPE_CODES.keys() | SHEET_ONLY_TYPES and self._tables_for(recipient, year):
            return True
        ydata = self.cal["years"].get(str(year))
        return ydata is not None and ydata["dates"].get(wtype, []) is not None

    def source(self, year):
        return "tabuľka" if year in self.tables else "PDF"


def type_label(cal, recipient, wtype, detail=""):
    label = cal["types"][wtype]
    if wtype == "zko":
        z = recipient["zko"]
        label += " – {}, {}".format(cal["zko"]["areas"][z["area"]]["name"],
                                    cal["zko"]["frequencies"][z["frequency"]])
    return f"{label}: {detail}" if detail else label


def fmt_date(d):
    return f"{WEEKDAYS[d.weekday()]} {d.day}.{d.month}.{d.year}"


def when_words(d, today):
    n = (d - today).days
    return {0: "dnes", 1: "zajtra", 2: "pozajtra"}.get(n, f"o {n} dní")


# ------------------------------------------------------------- reminders ---

def due_reminders(cfg, cal, schedule, state, now):
    """Return {email: [item, ...]} with the reminders that are due now."""
    tz = now.tzinfo
    today = now.date()
    sent = state.setdefault("sent", {})
    years = [today.year, today.year + 1]
    late_limit = dt.timedelta(hours=float(cfg.get("late_limit_hours", 12)))
    result = {}
    for r in cfg.get("recipients", []):
        if r.get("enabled", True) is False:
            continue
        for wtype in r.get("types", []):
            rems = (r.get("reminders_by_type") or {}).get(wtype) or r["reminders"]
            rems = sorted(rems, key=lambda x: (
                -int(x["days_before"]), dt.time.fromisoformat(x.get("at", "18:00"))))
            max_before = max(int(x["days_before"]) for x in rems)
            for year in years:
                for d, detail in schedule.items(r, wtype, year):
                    if d < today or d > today + dt.timedelta(days=max_before):
                        continue
                    due_idx, due_at = None, None
                    for idx, rem in enumerate(rems):
                        at = dt.time.fromisoformat(rem.get("at", "18:00"))
                        notify_at = dt.datetime.combine(
                            d - dt.timedelta(days=int(rem["days_before"])), at, tzinfo=tz)
                        if notify_at <= now:
                            due_idx, due_at = idx, notify_at
                    if due_idx is None or now - due_at > late_limit:
                        continue  # not due yet, or too late (e.g. server was down)
                    key = f"{r['email']}|{wtype}|{d.isoformat()}|{due_idx}"
                    if key in sent:
                        continue
                    result.setdefault(r["email"], []).append({
                        "key": key, "date": d, "type": wtype, "recipient": r,
                        "label": type_label(cal, r, wtype, detail),
                        "short": cal.get("short_names", {}).get(wtype, wtype),
                    })
    return result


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


# ------------------------------------------------------------------ mail ---

class Mailer:
    def __init__(self, cfg, dry_run=False):
        self.cfg = cfg["smtp"]
        self.dry_run = dry_run

    def _password(self):
        if os.environ.get("ODPAD_SMTP_PASSWORD"):
            return os.environ["ODPAD_SMTP_PASSWORD"]
        if self.cfg.get("password_file"):
            with open(self.cfg["password_file"], encoding="utf-8") as f:
                return f.read().strip()
        return self.cfg.get("password", "")

    def send(self, to, subject, body):
        msg = EmailMessage()
        msg["From"] = self.cfg["from"]
        msg["To"] = to
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain=self.cfg["from"].split("@")[-1].strip(">"))
        msg.set_content(body)
        if self.dry_run:
            print(f"----- DRY RUN mail to {to}\nSubject: {subject}\n\n{body}\n-----")
            return
        host, port = self.cfg["host"], int(self.cfg.get("port", 587))
        security = self.cfg.get("security", "starttls")
        if security == "ssl":
            smtp = smtplib.SMTP_SSL(host, port, timeout=30)
        else:
            smtp = smtplib.SMTP(host, port, timeout=30)
        with smtp:
            if security == "starttls":
                smtp.starttls()
            if self.cfg.get("username"):
                smtp.login(self.cfg["username"], self._password())
            smtp.send_message(msg)
        log.info("mail sent to=%s subject=%r", to, subject)


# ------------------------------------------------------------ page check ---

def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def page_fingerprint(url):
    """Return {PDF URL: sha256} for the PDF files on the page."""
    html = http_get(url).decode("utf-8", "replace")
    links = sorted({urllib.parse.urljoin(url, h)
                    for h in re.findall(r'href="([^"]+\.pdf)"', html, re.I)})
    if not links:
        raise RuntimeError("no PDF link found on the page")
    return {link: hashlib.sha256(http_get(link, timeout=60)).hexdigest() for link in links}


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


def check_page(cfg, state, mailer, now, force=False):
    """Compare the PDF calendars every page_check.interval_hours hours. Return False on failure."""
    pc = cfg.get("page_check", {})
    url = pc.get("url", PAGE_URL)
    interval = dt.timedelta(hours=float(pc.get("interval_hours", 24)))
    if not force and not is_due(state.get("page_checked_at"), now, interval):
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
    to_list = [cfg["admin_email"]] + sorted(
        {r["email"] for r in cfg.get("recipients", []) if r.get("enabled", True)} - {cfg["admin_email"]})
    for to in to_list:
        try:
            if to == cfg["admin_email"]:
                mailer.send(to, "[odpad-notifier] Zmena odpadového kalendára", admin_body)
            else:
                mailer.send(to, "Zmena odpadového kalendára obce", user_body)
        except Exception as e:
            ok = False
            log.error("change mail to %s failed: %s", to, e)
    if ok:
        state["page_fingerprint"] = new
    else:
        state.pop("page_checked_at", None)  # retry the change mails in the next run
    return ok


def check_calendar_coverage(cfg, cal, schedule, state, mailer, now):
    """Tell the admin once when no source has data for a used type in the next 30 days."""
    year = (now.date() + dt.timedelta(days=30)).year
    missing = sorted({t for r in cfg.get("recipients", []) if r.get("enabled", True)
                      for t in r.get("types", []) if not schedule.covered(r, t, year)})
    report = f"{year}: {', '.join(missing)}"
    if not missing or state.get("missing_data_reported") == report:
        return
    body = (f"Pre rok {year} nie sú údaje pre: {', '.join(missing)}.\n"
            f"Tabuľka na rok {year} na stránke obce chýba a calendar_data.json tieto údaje nemá.\n"
            f"Príjemcovia s týmto odpadom nedostanú pripomienky.\n"
            f"Pridajte termíny do calendar_data.json alebo počkajte na tabuľku: {cal['source_url']}")
    mailer.send(cfg["admin_email"], f"[odpad-notifier] Chýbajú údaje kalendára na rok {year}", body)
    state["missing_data_reported"] = report


# ------------------------------------------------------------------ kuma ---

def kuma_push(cfg, ok, msg, ping_ms):
    url = (cfg.get("kuma") or {}).get("push_url")
    if not url:
        return
    base = url.split("?")[0]
    q = urllib.parse.urlencode({"status": "up" if ok else "down", "msg": msg[:200],
                                "ping": int(ping_ms)})
    try:
        http_get(f"{base}?{q}", timeout=15)
    except Exception as e:
        log.warning("kuma push failed: %s", e)


# ------------------------------------------------------------------ main ---

def load_schedule(cfg, cal):
    cache = load_state(cfg["sheets"]["cache_file"])
    return Schedule(cal, cache.get("tables", {}) if cfg["sheets"].get("enabled", True) else {})


def run(cfg, cal, args):
    tz = ZoneInfo(cfg.get("timezone", "Europe/Bratislava"))
    now = dt.datetime.fromisoformat(args.now).replace(tzinfo=tz) if args.now else dt.datetime.now(tz)
    mailer = Mailer(cfg, dry_run=args.dry_run)
    start = time.monotonic()
    ok, notes = True, []

    with Lock(cfg["state_file"] + ".lock"):
        state = load_state(cfg["state_file"])

        if args.test_mail:
            mailer.send(cfg["admin_email"], "[odpad-notifier] Testovací e-mail",
                        "SMTP konfigurácia funguje.")
            return 0

        try:
            notes.append(refresh_tables(cfg, cal, state, mailer, now,
                                        force=args.refresh_tables, dry_run=args.dry_run))
        except Exception as e:  # e.g. the admin mail failed: the next run tries again
            ok = False
            notes.append("table refresh error")
            log.error("table refresh failed: %s", e)
        schedule = load_schedule(cfg, cal)

        due = due_reminders(cfg, cal, schedule, state, now)
        sent_count = 0
        for email, items in due.items():
            subject, body = reminder_message(items, now.date())
            try:
                mailer.send(email, subject, body)
                for i in items:
                    state["sent"][i["key"]] = now.isoformat(timespec="seconds")
                sent_count += 1
            except Exception as e:
                ok = False
                log.error("reminder mail to %s failed: %s", email, e)
        notes.append(f"{sent_count} reminder mail(s)")

        if not check_page(cfg, state, mailer, now, force=args.check_page):
            ok = False
            notes.append("page check failed")
        try:
            check_calendar_coverage(cfg, cal, schedule, state, mailer, now)
        except Exception as e:
            ok = False
            log.error("coverage mail failed: %s", e)

        cutoff = (now.date() - dt.timedelta(days=60)).isoformat()
        state["sent"] = {k: v for k, v in state["sent"].items() if k.split("|")[2] >= cutoff}
        state["last_run"] = now.isoformat(timespec="seconds")
        if not args.dry_run:
            save_state(cfg["state_file"], state)

    msg = ("OK: " if ok else "ERROR: ") + ", ".join(notes)
    log.info("run finished: %s", msg)
    if not args.dry_run:
        kuma_push(cfg, ok, msg, (time.monotonic() - start) * 1000)
    return 0 if ok else 1


def list_dates(cfg, cal, email, days):
    today = dt.date.today()
    schedule = load_schedule(cfg, cal)
    for r in cfg.get("recipients", []):
        if r["email"] != email:
            continue
        rows = []
        for wtype in r.get("types", []):
            for year in (today.year, today.year + 1):
                for d, detail in schedule.items(r, wtype, year):
                    if today <= d <= today + dt.timedelta(days=days):
                        rows.append((d, schedule.source(year), type_label(cal, r, wtype, detail)))
        for d, src, label in sorted(rows):
            print(f"{d.isoformat()}  {WEEKDAYS[d.weekday()]:9}  [{src:7}]  {label}")
        return 0
    print(f"No recipient {email} in config", file=sys.stderr)
    return 1


def main():
    p = argparse.ArgumentParser(description="Waste collection e-mail reminders")
    p.add_argument("-c", "--config", default=os.environ.get("ODPAD_CONFIG", "config.json"))
    p.add_argument("--dry-run", action="store_true", help="print mails, send nothing, keep state")
    p.add_argument("--now", help="simulate this local time, e.g. 2026-12-10T18:05")
    p.add_argument("--check-page", action="store_true", help="check the PDF files now")
    p.add_argument("--refresh-tables", action="store_true", help="download the tables now")
    p.add_argument("--test-mail", action="store_true", help="send a test mail to the admin")
    p.add_argument("--list", metavar="EMAIL", help="print the next dates of a recipient")
    p.add_argument("--days", type=int, default=60, help="days for --list (default 60)")
    args = p.parse_args()

    if not os.path.exists(args.config):
        print(f"Config {args.config} does not exist. Open the web UI and save the settings.",
              file=sys.stderr)
        return 2
    cfg = load_config(args.config)
    cal = load_json(cfg["calendar_file"])
    validate(cfg, cal)
    if args.list:
        return list_dates(cfg, cal, args.list, args.days)
    setup_logging(cfg)
    try:
        return run(cfg, cal, args)
    except SystemExit:
        raise
    except Exception as e:
        log.exception("run failed")
        if not args.dry_run:
            kuma_push(cfg, False, f"ERROR: {e}", 0)
        return 1


if __name__ == "__main__":
    sys.exit(main())
