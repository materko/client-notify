#!/usr/bin/env python3
"""
- This script is the web UI of odpad-notifier.
- Traefik with Authelia sits in front of it and sends the Remote-User, Remote-Email and Remote-Groups headers.
- Sablier starts the container on the first request and stops it when nobody uses it.
- A user edits the own subscription: e-mail, waste types, ZKO area and reminder times.
- Only members of ODPAD_USER_GROUP or of the admin group get access.
- A member of the admin group also edits the SMTP settings, the check intervals and all users.
- The web UI writes the same config file that odpad.py reads.
- The script uses only the Python standard library.
"""

import datetime as dt
import hashlib
import hmac
import html
import ipaddress
import logging
import os
import re
import secrets
import socketserver
import sys
import urllib.parse
import uuid
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

import odpad

try:
    import fcntl
except ImportError:  # Windows: no lock, local tests only
    fcntl = None

CONFIG = os.environ.get("ODPAD_CONFIG", "/data/config.json")
ADMIN_GROUP = os.environ.get("ODPAD_ADMIN_GROUP", "admins")
USER_GROUP = os.environ.get("ODPAD_USER_GROUP", "")  # empty = every Authelia user
LISTEN = os.environ.get("ODPAD_LISTEN", "0.0.0.0:8080")
TRUSTED_NETS = [ipaddress.ip_network(n.strip()) for n in
                os.environ.get("ODPAD_TRUSTED_NETS", "").split(",") if n.strip()]
DATA_DIR = os.path.dirname(os.path.abspath(CONFIG))
MAX_REMINDERS = 4

log = logging.getLogger("odpad-webui")


# ---------------------------------------------------------------- config ---

def default_config():
    return {
        "timezone": "Europe/Bratislava",
        "admin_email": "",
        "page_check": {"url": odpad.PAGE_URL, "interval_hours": 24},
        "sheets": {"enabled": True, "interval_days": 7},
        "smtp": {"host": "", "port": 587, "security": "starttls", "username": "",
                 "password_file": "smtp_password", "from": ""},
        "kuma": {"push_url": ""},
        "logging": {"level": "INFO", "syslog": False},
        "late_limit_hours": 12,
        "recipients": [],
    }


def read_raw():
    if os.path.exists(CONFIG):
        raw = odpad.load_json(CONFIG)
    else:
        raw = default_config()
    for r in raw.setdefault("recipients", []):
        r.setdefault("id", uuid.uuid4().hex[:12])
    return raw


def write_raw(raw):
    odpad.save_state(CONFIG, raw)
    os.chmod(CONFIG, 0o600)


class ConfigLock:
    """Serialise read-modify-write of the config between requests and processes."""

    def __enter__(self):
        os.makedirs(DATA_DIR, exist_ok=True)
        self.f = open(CONFIG + ".lock", "w")
        if fcntl:
            fcntl.flock(self.f, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self.f.close()


def resolved(raw):
    return odpad.resolve_config(raw, DATA_DIR)


def calendar(raw):
    return odpad.load_json(resolved(raw)["calendar_file"])


def find(raw, rid=None, username=None):
    for r in raw["recipients"]:
        if (rid and r.get("id") == rid) or (username and r.get("username") == username):
            return r
    return None


def web_secret():
    path = os.path.join(DATA_DIR, "web_secret")
    if not os.path.exists(path):
        os.makedirs(DATA_DIR, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip().encode()


def csrf_token(user):
    return hmac.new(web_secret(), user.encode(), hashlib.sha256).hexdigest()[:32]


# -------------------------------------------------------------- identity ---

class Identity:
    def __init__(self, environ):
        self.user = environ.get("HTTP_REMOTE_USER", "").strip()
        self.email = environ.get("HTTP_REMOTE_EMAIL", "").strip()
        self.name = environ.get("HTTP_REMOTE_NAME", "").strip()
        groups = environ.get("HTTP_REMOTE_GROUPS", "")
        self.groups = [g.strip() for g in groups.split(",") if g.strip()]
        self.admin = ADMIN_GROUP in self.groups
        self.allowed = self.admin or not USER_GROUP or USER_GROUP in self.groups


def trusted(environ):
    if not TRUSTED_NETS:
        return True
    try:
        ip = ipaddress.ip_address(environ.get("REMOTE_ADDR", ""))
    except ValueError:
        return False
    return any(ip in net for net in TRUSTED_NETS)


# ------------------------------------------------------------------ html ---

CSS = """
body{font-family:system-ui,sans-serif;max-width:900px;margin:0 auto;padding:1rem;color:#222}
nav{display:flex;gap:1rem;align-items:center;border-bottom:1px solid #ccc;padding-bottom:.5rem;margin-bottom:1rem}
nav .who{margin-left:auto;color:#666;font-size:.9rem}
fieldset{border:1px solid #ddd;border-radius:6px;margin:0 0 1rem;padding:.8rem}
legend{font-weight:600}
label{display:block;margin:.3rem 0}
input[type=text],input[type=email],input[type=number],input[type=password],select{padding:.3rem;min-width:16rem}
table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #eee;padding:.35rem;text-align:left;vertical-align:top}
button{padding:.4rem .9rem;margin:.2rem .3rem .2rem 0;cursor:pointer}
.msg{background:#e7f6e7;border:1px solid #9c9;padding:.5rem;border-radius:4px}
.err{background:#fbeaea;border:1px solid #d99;padding:.5rem;border-radius:4px}
.muted{color:#777;font-size:.9rem}
.inline{display:inline}
"""


def esc(v):
    return html.escape("" if v is None else str(v), quote=True)


def page(ident, title, body, msg="", errors=()):
    nav = '<a href="/">Moje nastavenia</a>'
    if ident.admin:
        nav += ' <a href="/admin/users">Používatelia</a> <a href="/admin/settings">Nastavenia</a>'
    notes = f'<p class="msg">{esc(msg)}</p>' if msg else ""
    if errors:
        notes += '<div class="err"><b>Chyby:</b><ul>' + "".join(
            f"<li>{esc(e)}</li>" for e in errors) + "</ul></div>"
    return f"""<!doctype html><html lang="sk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)} – Odpadový kalendár</title><style>{CSS}</style></head><body>
<nav><b>Odpadový kalendár</b> {nav}<span class="who">{esc(ident.user)}{' (admin)' if ident.admin else ''}</span></nav>
<h1>{esc(title)}</h1>{notes}{body}</body></html>"""


def hidden(name, value):
    return f'<input type="hidden" name="{esc(name)}" value="{esc(value)}">'


def options(pairs, selected):
    return "".join(f'<option value="{esc(v)}"{" selected" if v == selected else ""}>{esc(t)}</option>'
                   for v, t in pairs)


def recipient_form(ident, raw, r, admin_view):
    cal = calendar(raw)
    rid = r.get("id", "")
    z = r.get("zko") or {}
    types = "".join(
        f'<label><input type="checkbox" name="type_{esc(t)}"{" checked" if t in r.get("types", []) else ""}>'
        f' {esc(label)}</label>' for t, label in cal["types"].items())
    areas = [("", "– bez oblasti –")] + [(k, a["name"]) for k, a in cal["zko"]["areas"].items()]
    freqs = [("", "–")] + list(cal["zko"]["frequencies"].items())
    rems = list(r.get("reminders") or [])
    rows = ""
    for i in range(MAX_REMINDERS):
        rem = rems[i] if i < len(rems) else {}
        days = "" if not rem else str(int(rem["days_before"]))
        at = rem.get("at", "18:00") if rem else "18:00"
        hours = [f"{h:02d}:00" for h in range(24)]
        if at not in hours:
            hours.insert(0, at)
        day_pairs = [("", "– nepoužiť –"), ("0", "v deň termínu")] + [
            (str(n), f"{n} {'deň' if n == 1 else 'dni' if n < 5 else 'dní'} pred") for n in range(1, 15)]
        rows += (f"<tr><td><select name=\"rem_days_{i}\">{options(day_pairs, days)}</select></td>"
                 f"<td><select name=\"rem_at_{i}\">{options([(h, h) for h in hours], at)}</select></td></tr>")
    extra = ""
    if admin_view:
        extra = (f'<label>Login v Authelia (prázdne = iba e-mail bez prihlásenia)<br>'
                 f'<input type="text" name="username" value="{esc(r.get("username", ""))}"></label>')
    by_type = ""
    if r.get("reminders_by_type"):
        by_type = ('<p class="muted">Tento príjemca má aj samostatné časy pre: '
                   + esc(", ".join(r["reminders_by_type"])) + " (upravuje sa v config.json).</p>")
    return f"""
<form method="post" action="/save">
{hidden("csrf", csrf_token(ident.user))}{hidden("id", rid)}{hidden("admin_view", "1" if admin_view else "")}
<fieldset><legend>Kontakt</legend>
<label>E-mail<br><input type="email" name="email" required value="{esc(r.get("email", ""))}"></label>
<label>Meno (oslovenie v e-maile)<br><input type="text" name="name" value="{esc(r.get("name", ""))}"></label>
{extra}
<label><input type="checkbox" name="enabled"{" checked" if r.get("enabled", True) else ""}> Posielať pripomienky</label>
</fieldset>
<fieldset><legend>Odber</legend>{types}</fieldset>
<fieldset><legend>Oblasť a zmesový odpad</legend>
<label>Oblasť<br><select name="zko_area">{options(areas, z.get("area", ""))}</select></label>
<label>Frekvencia vývozu zmesového odpadu<br><select name="zko_frequency">{options(freqs, z.get("frequency", ""))}</select></label>
<p class="muted">Oblasť určuje aj tabuľku obce, z ktorej idú ostatné termíny.</p>
</fieldset>
<fieldset><legend>Kedy poslať pripomienku</legend>
<table><tr><th>Predstih</th><th>Čas</th></tr>{rows}</table>
<p class="muted">Aplikácia beží raz za hodinu, preto čas zadávate po celých hodinách.</p>{by_type}
</fieldset>
<button type="submit">Uložiť</button>
<button type="submit" formaction="/test-mail">Poslať testovací e-mail</button>
</form>"""


def upcoming(raw, r, days=30):
    """Return HTML with the next dates of one recipient."""
    cal = calendar(raw)
    if odpad.recipient_errors(r, cal) or not r.get("types"):
        return ""
    cfg = resolved(raw)
    schedule = odpad.load_schedule(cfg, cal)
    today = dt.date.today()
    rows = []
    for wtype in r["types"]:
        for year in (today.year, today.year + 1):
            for d, detail in schedule.items(r, wtype, year):
                if today <= d <= today + dt.timedelta(days=days):
                    rows.append((d, schedule.source(year), odpad.type_label(cal, r, wtype, detail)))
    if not rows:
        return f'<h2>Najbližšie termíny</h2><p class="muted">Žiadne termíny v najbližších {days} dňoch.</p>'
    body = "".join(f"<tr><td>{esc(odpad.fmt_date(d))}</td><td>{esc(label)}</td>"
                   f"<td class=\"muted\">{esc(src)}</td></tr>" for d, src, label in sorted(rows))
    return f"<h2>Najbližšie termíny ({days} dní)</h2><table>{body}</table>"


# ----------------------------------------------------------------- forms ---

def recipient_from_form(form, old, cal, admin_view):
    r = dict(old)
    r["email"] = form.get("email", "").strip()
    r["name"] = form.get("name", "").strip()
    r["enabled"] = "enabled" in form
    if admin_view:
        r["username"] = form.get("username", "").strip()
        if not r["username"]:
            r.pop("username")
    r["types"] = [t for t in cal["types"] if f"type_{t}" in form]
    area, freq = form.get("zko_area", ""), form.get("zko_frequency", "")
    if area:
        r["zko"] = {"area": area, "frequency": freq} if freq else {"area": area}
    else:
        r.pop("zko", None)
    rems = []
    for i in range(MAX_REMINDERS):
        days, at = form.get(f"rem_days_{i}", ""), form.get(f"rem_at_{i}", "")
        if days != "" and at:
            rems.append({"days_before": int(days), "at": at})
    r["reminders"] = rems
    return r


def int_field(form, name, lo, hi, label, errors):
    try:
        v = float(form.get(name, ""))
        if not lo <= v <= hi:
            raise ValueError
        return int(v) if v == int(v) else v
    except ValueError:
        errors.append(f"{label}: zadajte číslo od {lo} do {hi}")
        return None


def write_secret_file(path, value):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value)


# ---------------------------------------------------------------- routes ---

class Response(Exception):
    def __init__(self, status, body="", headers=None):
        self.status, self.body, self.headers = status, body, headers or []


def redirect(location, msg=""):
    if msg:
        location += ("&" if "?" in location else "?") + "msg=" + urllib.parse.quote(msg)
    raise Response("303 See Other", "", [("Location", location)])


def require_admin(ident):
    if not ident.admin:
        raise Response("403 Forbidden", "Táto stránka je iba pre admina.")


def view_own(ident, raw, query):
    r = find(raw, username=ident.user)
    note = ""
    if r is None:
        r = {"email": ident.email, "name": ident.name, "types": [], "enabled": True,
             "reminders": [{"days_before": 1, "at": "18:00"}]}
        note = '<p class="muted">Zatiaľ nemáte odber. Vyplňte formulár a uložte ho.</p>'
    body = note + recipient_form(ident, raw, r, admin_view=False) + upcoming(raw, r)
    return page(ident, "Moje nastavenia", body, query.get("msg", ""))


def save_recipient(ident, form, test_only=False):
    with ConfigLock():
        raw = read_raw()
        cal = calendar(raw)
        admin_view = ident.admin and form.get("admin_view") == "1"
        rid = form.get("id", "")
        own = find(raw, username=ident.user)
        if admin_view:
            old = find(raw, rid=rid) if rid else None
            if old is None:
                raise Response("404 Not Found", "Používateľ neexistuje.")
        else:
            if rid and (own is None or own.get("id") != rid):
                raise Response("403 Forbidden", "Môžete meniť iba vlastné nastavenia.")
            old = own or {"id": uuid.uuid4().hex[:12], "username": ident.user}
        r = recipient_from_form(form, old, cal, admin_view)
        errors = odpad.recipient_errors(r, cal, "Formulár")
        if admin_view and r.get("username"):
            other = find(raw, username=r["username"])
            if other and other.get("id") != r.get("id"):
                errors.append(f"Login {r['username']} už má iný príjemca ({other.get('email')}).")
        if errors:
            title = "Upraviť používateľa" if admin_view else "Moje nastavenia"
            body = recipient_form(ident, raw, r, admin_view)
            raise Response("400 Bad Request", page(ident, title, body, errors=errors))
        back = f"/admin/user?id={r['id']}" if admin_view else "/"
        if test_only:
            send_test_mail(raw, r)
            redirect(back, f"Testovací e-mail odišiel na {r['email']}. Nastavenia sa neuložili.")
        if old in raw["recipients"]:
            raw["recipients"][raw["recipients"].index(old)] = r
        else:
            raw["recipients"].append(r)
        write_raw(raw)
    log.info("recipient saved by=%s id=%s email=%s", ident.user, r["id"], r["email"])
    redirect(back, "Nastavenia sú uložené.")


def send_test_mail(raw, r):
    cfg = resolved(raw)
    if not cfg["smtp"].get("host") or not cfg["smtp"].get("from"):
        raise Response("400 Bad Request", "SMTP ešte nie je nastavené. Požiadajte admina.")
    cal = calendar(raw)
    schedule = odpad.load_schedule(cfg, cal)
    today = dt.date.today()
    lines = []
    for wtype in r.get("types", []):
        for d, detail in schedule.items(r, wtype, today.year) + schedule.items(r, wtype, today.year + 1):
            if today <= d <= today + dt.timedelta(days=14):
                lines.append(f"  {odpad.fmt_date(d)}: {odpad.type_label(cal, r, wtype, detail)}")
    body = ("Toto je testovací e-mail z Odpadového kalendára.\n\n"
            "Termíny na najbližších 14 dní:\n" + ("\n".join(sorted(lines)) or "  žiadne") +
            f"\n\nKalendár: {odpad.PAGE_URL}")
    try:
        odpad.Mailer(cfg).send(r["email"], "Odpadový kalendár – testovací e-mail", body)
    except Exception as e:
        log.error("test mail to %s failed: %s", r["email"], e)
        raise Response("502 Bad Gateway", f"E-mail sa nepodarilo odoslať: {e}")


def view_users(ident, raw, query):
    require_admin(ident)
    cal = calendar(raw)
    rows = ""
    for r in sorted(raw["recipients"], key=lambda x: (x.get("username") or "~", x.get("email", ""))):
        names = ", ".join(cal.get("short_names", {}).get(t, t) for t in r.get("types", []))
        rows += f"""<tr><td>{esc(r.get("username", "–"))}</td><td>{esc(r.get("email"))}</td>
<td>{esc(r.get("name", ""))}</td><td>{esc(names)}</td><td>{"áno" if r.get("enabled", True) else "nie"}</td>
<td><a href="/admin/user?id={esc(r["id"])}">Upraviť</a>
<form class="inline" method="post" action="/admin/users/delete" onsubmit="return confirm('Zmazať {esc(r.get("email"))}?')">
{hidden("csrf", csrf_token(ident.user))}{hidden("id", r["id"])}<button type="submit">Zmazať</button></form></td></tr>"""
    body = f"""<table><tr><th>Login</th><th>E-mail</th><th>Meno</th><th>Odber</th><th>Aktívny</th><th></th></tr>
{rows or '<tr><td colspan="6" class="muted">Žiadni používatelia.</td></tr>'}</table>
<h2>Pridať používateľa</h2>
<form method="post" action="/admin/users/add">{hidden("csrf", csrf_token(ident.user))}
<label>Login v Authelia (nepovinné)<br><input type="text" name="username"></label>
<label>E-mail<br><input type="email" name="email" required></label>
<label>Meno<br><input type="text" name="name"></label>
<button type="submit">Pridať</button></form>"""
    return page(ident, "Používatelia", body, query.get("msg", ""))


def add_user(ident, form):
    require_admin(ident)
    with ConfigLock():
        raw = read_raw()
        username = form.get("username", "").strip()
        r = {"id": uuid.uuid4().hex[:12], "email": form.get("email", "").strip(),
             "name": form.get("name", "").strip(), "enabled": True, "types": [],
             "reminders": [{"days_before": 1, "at": "18:00"}]}
        if username:
            r["username"] = username
        errors = odpad.recipient_errors(r, calendar(raw), "Nový používateľ")
        if username and find(raw, username=username):
            errors.append(f"Login {username} už existuje.")
        if errors:
            raise Response("400 Bad Request", page(ident, "Používatelia", "", errors=errors))
        raw["recipients"].append(r)
        write_raw(raw)
    log.info("recipient added by=%s id=%s email=%s", ident.user, r["id"], r["email"])
    redirect(f"/admin/user?id={r['id']}", "Používateľ je pridaný. Nastavte mu odber.")


def delete_user(ident, form):
    require_admin(ident)
    with ConfigLock():
        raw = read_raw()
        r = find(raw, rid=form.get("id", ""))
        if r is None:
            raise Response("404 Not Found", "Používateľ neexistuje.")
        raw["recipients"].remove(r)
        write_raw(raw)
    log.info("recipient deleted by=%s id=%s email=%s", ident.user, r["id"], r.get("email"))
    redirect("/admin/users", f"Používateľ {r.get('email')} je zmazaný.")


def view_user(ident, raw, query):
    require_admin(ident)
    r = find(raw, rid=query.get("id", ""))
    if r is None:
        raise Response("404 Not Found", "Používateľ neexistuje.")
    switch = options([(x["id"], f"{x.get('username') or '–'} – {x.get('email')}")
                      for x in raw["recipients"]], r["id"])
    body = (f'<form method="get" action="/admin/user"><label>Prepnúť na používateľa<br>'
            f'<select name="id" onchange="this.form.submit()">{switch}</select></label></form>'
            + recipient_form(ident, raw, r, admin_view=True) + upcoming(raw, r))
    return page(ident, f"Upraviť používateľa {r.get('email')}", body, query.get("msg", ""))


def fmt_ts(v):
    return esc(v.replace("T", " ")[:16]) if v else "–"


def view_settings(ident, raw, query, errors=(), form=None):
    require_admin(ident)
    cfg = resolved(raw)
    smtp, pc, sh = raw.get("smtp", {}), raw.get("page_check", {}), raw.get("sheets", {})
    has_pw = bool(cfg["smtp"].get("password_file")) and os.path.exists(cfg["smtp"]["password_file"])
    has_kuma = bool((raw.get("kuma") or {}).get("push_url"))
    state = odpad.load_state(cfg["state_file"])
    cache = odpad.load_state(cfg["sheets"]["cache_file"])
    tables = ", ".join(odpad.table_title(calendar(raw), k) for k in sorted(cache.get("tables", {}))) or "–"
    f = form or {}

    def val(name, current):
        return esc(f.get(name, current))

    sec = [("starttls", "STARTTLS (port 587)"), ("ssl", "SSL/TLS (port 465)"), ("none", "bez šifrovania")]
    body = f"""
<h2>Stav</h2><table>
<tr><td>Posledný beh</td><td>{fmt_ts(state.get("last_run"))}</td></tr>
<tr><td>Posledná kontrola PDF</td><td>{fmt_ts(state.get("page_checked_at"))}
  {f"(zlyhania za sebou: {state['page_fail_count']})" if state.get("page_fail_count") else ""}</td></tr>
<tr><td>Posledné stiahnutie tabuliek</td><td>{fmt_ts(state.get("sheets_checked_at"))}
  {f"<b>– posledný pokus zlyhal {fmt_ts(state['sheets_failed_at'])}</b>" if state.get("sheets_failed_at") else ""}</td></tr>
<tr><td>Lokálne tabuľky</td><td>{esc(tables)}</td></tr>
<tr><td>Používatelia</td><td>{len(raw["recipients"])}</td></tr></table>
<form method="post" action="/admin/settings">{hidden("csrf", csrf_token(ident.user))}
<fieldset><legend>Admin</legend>
<label>E-mail admina (chyby, zmeny kalendára)<br><input type="email" name="admin_email" required value="{val("admin_email", raw.get("admin_email", ""))}"></label>
</fieldset>
<fieldset><legend>SMTP</legend>
<label>Server<br><input type="text" name="smtp_host" value="{val("smtp_host", smtp.get("host", ""))}"></label>
<label>Port<br><input type="number" name="smtp_port" value="{val("smtp_port", smtp.get("port", 587))}"></label>
<label>Šifrovanie<br><select name="smtp_security">{options(sec, f.get("smtp_security", smtp.get("security", "starttls")))}</select></label>
<label>Používateľ (prázdne = bez prihlásenia)<br><input type="text" name="smtp_username" value="{val("smtp_username", smtp.get("username", ""))}"></label>
<label>Heslo {"(uložené, prázdne pole = nemeniť)" if has_pw else "(nie je uložené)"}<br><input type="password" name="smtp_password" autocomplete="new-password"></label>
<label><input type="checkbox" name="smtp_password_clear"> Zmazať uložené heslo</label>
<label>Odosielateľ (From)<br><input type="text" name="smtp_from" value="{val("smtp_from", smtp.get("from", ""))}" placeholder="Odpadový kalendár &lt;odpad@example.com&gt;"></label>
</fieldset>
<fieldset><legend>Kontroly</legend>
<label>Kontrola PDF každých (hodín)<br><input type="number" name="pdf_interval_hours" min="1" max="168" value="{val("pdf_interval_hours", pc.get("interval_hours", 24))}"></label>
<label><input type="checkbox" name="sheets_enabled"{" checked" if sh.get("enabled", True) else ""}> Čítať tabuľky Google Sheets</label>
<label>Stiahnuť tabuľky každých (dní)<br><input type="number" name="sheets_interval_days" min="1" max="60" value="{val("sheets_interval_days", sh.get("interval_days", 7))}"></label>
<label>Neposielať pripomienku, ktorá mešká viac ako (hodín)<br><input type="number" name="late_limit_hours" min="1" max="48" value="{val("late_limit_hours", raw.get("late_limit_hours", 12))}"></label>
</fieldset>
<fieldset><legend>Uptime Kuma</legend>
<label>Push URL {"(uložená, prázdne pole = nemeniť)" if has_kuma else "(nie je uložená)"}<br><input type="password" name="kuma_push_url" autocomplete="off"></label>
<label><input type="checkbox" name="kuma_clear"> Zmazať push URL</label>
</fieldset>
<button type="submit">Uložiť</button>
<button type="submit" formaction="/admin/test-mail" formnovalidate>Poslať testovací e-mail adminovi</button>
</form>"""
    return page(ident, "Nastavenia", body, query.get("msg", ""), errors)


def save_settings(ident, form):
    require_admin(ident)
    errors = []
    with ConfigLock():
        raw = read_raw()
        admin_email = form.get("admin_email", "").strip()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", admin_email):
            errors.append("E-mail admina nie je platný.")
        port = int_field(form, "smtp_port", 1, 65535, "Port", errors)
        pdf_h = int_field(form, "pdf_interval_hours", 1, 168, "Kontrola PDF", errors)
        sheet_d = int_field(form, "sheets_interval_days", 1, 60, "Tabuľky", errors)
        late = int_field(form, "late_limit_hours", 1, 48, "Oneskorenie", errors)
        security = form.get("smtp_security", "starttls")
        if security not in ("starttls", "ssl", "none"):
            errors.append("Neznáme šifrovanie.")
        kuma = form.get("kuma_push_url", "").strip()
        if kuma and not kuma.startswith(("http://", "https://")):
            errors.append("Push URL musí začínať http:// alebo https://.")
        if errors:
            raise Response("400 Bad Request", view_settings(ident, raw, {}, errors, form))
        raw["admin_email"] = admin_email
        smtp = raw.setdefault("smtp", {})
        smtp.update({"host": form.get("smtp_host", "").strip(), "port": port, "security": security,
                     "username": form.get("smtp_username", "").strip(),
                     "from": form.get("smtp_from", "").strip()})
        smtp.setdefault("password_file", "smtp_password")
        smtp.pop("password", None)  # the password lives only in the password file
        pw_path = resolved(raw)["smtp"]["password_file"]
        if form.get("smtp_password"):
            write_secret_file(pw_path, form["smtp_password"])
        elif "smtp_password_clear" in form and os.path.exists(pw_path):
            os.remove(pw_path)
        raw.setdefault("page_check", {})["interval_hours"] = pdf_h
        raw["page_check"].pop("hour", None)
        raw.setdefault("sheets", {}).update({"enabled": "sheets_enabled" in form, "interval_days": sheet_d})
        raw["late_limit_hours"] = late
        if kuma:
            raw.setdefault("kuma", {})["push_url"] = kuma
        elif "kuma_clear" in form:
            raw.setdefault("kuma", {})["push_url"] = ""
        write_raw(raw)
    log.info("settings saved by=%s", ident.user)
    redirect("/admin/settings", "Nastavenia sú uložené.")


def admin_test_mail(ident, form):
    require_admin(ident)
    raw = read_raw()
    if not raw.get("admin_email"):
        raise Response("400 Bad Request", "Najprv uložte e-mail admina.")
    cfg = resolved(raw)
    try:
        odpad.Mailer(cfg).send(raw["admin_email"], "[odpad-notifier] Testovací e-mail",
                               "SMTP konfigurácia funguje.")
    except Exception as e:
        log.error("admin test mail failed: %s", e)
        raise Response("502 Bad Gateway", f"E-mail sa nepodarilo odoslať: {e}")
    redirect("/admin/settings", f"Testovací e-mail odišiel na {raw['admin_email']}.")


GET_ROUTES = {"/": view_own, "/admin/users": view_users, "/admin/user": view_user,
              "/admin/settings": view_settings}
POST_ROUTES = {"/save": lambda i, f: save_recipient(i, f),
               "/test-mail": lambda i, f: save_recipient(i, f, test_only=True),
               "/admin/users/add": add_user, "/admin/users/delete": delete_user,
               "/admin/settings": save_settings, "/admin/test-mail": admin_test_mail}


def app(environ, start_response):
    path, method = environ.get("PATH_INFO", "/"), environ.get("REQUEST_METHOD", "GET")
    ident = Identity(environ)
    try:
        if path == "/healthz":
            raise Response("200 OK", "ok")
        if not trusted(environ):
            raise Response("403 Forbidden", "Prístup je povolený iba cez reverse proxy.")
        if not ident.user:
            raise Response("401 Unauthorized", "Chýba prihlásenie cez Authelia (hlavička Remote-User).")
        if not ident.allowed:
            raise Response("403 Forbidden", f"Prístup majú iba členovia skupiny {USER_GROUP}.")
        if method == "GET" and path in GET_ROUTES:
            query = {k: v[0] for k, v in urllib.parse.parse_qs(environ.get("QUERY_STRING", "")).items()}
            raise Response("200 OK", GET_ROUTES[path](ident, read_raw(), query))
        if method == "POST" and path in POST_ROUTES:
            size = int(environ.get("CONTENT_LENGTH") or 0)
            if size > 100_000:
                raise Response("413 Payload Too Large", "Formulár je príliš veľký.")
            data = environ["wsgi.input"].read(size).decode("utf-8", "replace")
            form = {k: v[0] for k, v in urllib.parse.parse_qs(data, keep_blank_values=True).items()}
            if not hmac.compare_digest(form.get("csrf", ""), csrf_token(ident.user)):
                raise Response("403 Forbidden", "Neplatný formulár. Obnovte stránku a skúste znova.")
            POST_ROUTES[path](ident, form)
        raise Response("404 Not Found", "Stránka neexistuje.")
    except Response as r:
        resp = r
    except Exception as e:
        log.exception("request failed: %s %s", method, path)
        resp = Response("500 Internal Server Error", f"Chyba servera: {e}")
    body = resp.body
    if not body.lstrip().startswith("<!doctype") and resp.status[:1] in "45":
        body = page(ident, "Chyba", f'<p class="err">{esc(body)}</p><p><a href="/">Späť</a></p>')
    ctype = "text/html; charset=utf-8" if body.lstrip().startswith("<!doctype") else "text/plain; charset=utf-8"
    data = body.encode("utf-8")
    headers = [("Content-Type", ctype), ("Content-Length", str(len(data))),
               ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"),
               ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "same-origin")] + resp.headers
    if path != "/healthz":
        log.info("%s %s user=%s status=%s", method, path, ident.user or "-", resp.status.split()[0])
    start_response(resp.status, headers)
    return [data]


# ------------------------------------------------------------------ main ---

class ThreadingServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True


class QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):  # app() logs each request
        pass


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(message)s")
    host, port = LISTEN.rsplit(":", 1)
    web_secret()  # create the secret before the first request
    httpd = make_server(host, int(port), app, server_class=ThreadingServer, handler_class=QuietHandler)
    log.info("web UI listens on %s, config %s, admin group %s, user group %s",
             LISTEN, CONFIG, ADMIN_GROUP, USER_GROUP or "(all)")
    httpd.serve_forever()


if __name__ == "__main__":
    main()
