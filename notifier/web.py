"""
- This file is the web UI: python -m notifier.web.
- Traefik with Authelia sits in front of it and sends the Remote-User, Remote-Email and Remote-Groups headers.
- Sablier starts the container on the first request and stops it when nobody uses it.
- A user edits the own contact data and the subscription of each module.
- Only members of NOTIFIER_USER_GROUP or of the admin group get access.
- A member of the admin group also edits SMTP, the module settings and all users.
- /cal/<token>.ics is the calendar feed of one recipient. It has no Authelia login, the secret token protects it.
- The web UI writes the same config file that the hourly run reads.
- The script uses only the Python standard library.
"""

import datetime as dt
import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import socketserver
import sys
import urllib.parse
import uuid
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from zoneinfo import ZoneInfo

from . import core, ics
from .modules import MODULES
from .ui import checkbox, esc, hidden, number_field, options

CONFIG = os.environ.get("NOTIFIER_CONFIG", "/data/config.json")
ADMIN_GROUP = os.environ.get("NOTIFIER_ADMIN_GROUP", "admins")
USER_GROUP = os.environ.get("NOTIFIER_USER_GROUP", "")  # empty = every Authelia user
LISTEN = os.environ.get("NOTIFIER_LISTEN", "0.0.0.0:8080")
TRUSTED_NETS = [ipaddress.ip_network(n.strip()) for n in
                os.environ.get("NOTIFIER_TRUSTED_NETS", "").split(",") if n.strip()]
DATA_DIR = os.path.dirname(os.path.abspath(CONFIG))
APP_TITLE = "Upozornenia"

log = logging.getLogger("notifier.web")


# ---------------------------------------------------------------- config ---

def read_raw():
    raw = core.migrate(core.load_json(CONFIG) if os.path.exists(CONFIG) else core.default_config())
    for r in raw.setdefault("recipients", []):
        r.setdefault("id", uuid.uuid4().hex[:12])
        r.setdefault("subscriptions", {})
    return raw


def write_raw(raw):
    core.save_json(CONFIG, raw)
    os.chmod(CONFIG, 0o600)


def config_lock():
    """Serialise read-modify-write of the config between requests and processes."""
    return core.Lock(CONFIG + ".lock", wait=True)


def resolved(raw):
    return core.resolve_config(raw, DATA_DIR)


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


def enabled_modules(cfg):
    return [(k, m) for k, m in MODULES.items() if cfg["modules"][k].get("enabled", True) is not False]


def prefix(key):
    return f"m_{key}_"


def form_features(cfg, r, key, m, admin):
    """Return the feature keys the form shows for one module (None = module without features).

    - An admin sees every enabled feature, other users the features allowed to them.
    """
    return core.allowed_features(r, key, m, cfg["modules"][key], admin)


def visible_modules(cfg, r, admin):
    """Return [(key, module, features)] of the modules the recipient form shows."""
    out = []
    for k, m in enabled_modules(cfg):
        feats = form_features(cfg, r, k, m, admin)
        if feats is None or feats:
            out.append((k, m, feats))
    return out


def allowed_html(cfg, r):
    """Return the admin checkboxes that allow the features of every module to one recipient."""
    parts = []
    for k, m in MODULES.items():
        feats = m.features(cfg["modules"][k])
        if not feats:
            continue
        granted = set(((r.get("allowed") or {}).get(k)) or [])
        boxes = "".join(checkbox(f"allow_{k}_{f}", title + ("" if on else " (vypnutá)"), f in granted)
                        for f, title, on in feats)
        parts.append(f"<h3>{esc(m.title)}</h3>{boxes}")
    if not parts:
        return ""
    return ('<fieldset><legend>Povolenia</legend><p class="muted">Používateľ vidí a dostáva iba '
            'povolené funkcionality.</p>' + "".join(parts) + "</fieldset>")


def allowed_from_form(form, cfg):
    """Return recipients[].allowed from the admin checkboxes."""
    return {k: [f for f, _, _ in m.features(cfg["modules"][k]) if f"allow_{k}_{f}" in form]
            for k, m in MODULES.items() if m.features(cfg["modules"][k])}


def permission_errors(r, cfg):
    """Return errors for subscriptions of features that the recipient is not allowed to use."""
    errors = []
    for k, m in MODULES.items():
        feats = {f: title for f, title, _ in m.features(cfg["modules"][k])}
        granted = set(((r.get("allowed") or {}).get(k)) or [])
        for f in ((r.get("subscriptions") or {}).get(k) or {}):
            if f in feats and f not in granted:
                errors.append(f"Odber {m.title} – {feats[f]} nie je povolený. "
                              f"Zaškrtnite povolenie alebo zrušte odber.")
    return errors


# -------------------------------------------------------------- calendar ---

CAL_PREFIX = "/cal/"


def uses_calendar(r):
    """Return True when a subscription of the recipient has the calendar channel."""
    for sub in (r.get("subscriptions") or {}).values():
        subs = sub.values() if isinstance(sub, dict) and "types" not in sub else [sub]
        if any(isinstance(x, dict) and "calendar" in core.channels_of(x) for x in subs):
            return True
    return False


def new_calendar_token():
    return secrets.token_urlsafe(24)


def find_by_token(raw, token):
    """Return the recipient with the calendar token, or None. The compare takes the same time for every token."""
    found = None
    for r in raw["recipients"]:
        t = r.get("calendar_token") or ""
        if t and hmac.compare_digest(t.encode(), token.encode()):
            found = r
    return found


def calendar_url(cfg, ident, r):
    base = (cfg.get("web_url") or "").strip().rstrip("/") or ident.base_url
    return f"{base}{CAL_PREFIX}{r['calendar_token']}.ics"


def calendar_events(cfg, r, now):
    """Return the ICS events of every allowed subscription of one recipient."""
    if r.get("enabled", True) is False:
        return []
    uid_base = hashlib.sha256(core.recipient_key(r).encode()).hexdigest()[:12]
    events = []
    for key, sub in (r.get("subscriptions") or {}).items():
        if key not in MODULES or cfg["modules"][key].get("enabled", True) is False:
            continue
        m = MODULES[key]
        feats = form_features(cfg, r, key, m, admin=False)  # the feed shows only allowed features
        if feats is not None and not feats:
            continue
        for ev in m.calendar_events(cfg, sub, now, feats):
            events.append(dict(ev, uid=f"{ev['uid']}-{uid_base}@{core.APP_NAME}"))
    return events


def calendar_feed(raw, token):
    """Return the ICS text of the recipient with the token. Raise 404 for an unknown token."""
    r = find_by_token(raw, token)
    if r is None:
        raise Response("404 Not Found", "Kalendár neexistuje.")
    cfg = resolved(raw)
    now = dt.datetime.now(ZoneInfo(cfg.get("timezone", "Europe/Bratislava")))
    name = f"{APP_TITLE} – {r.get('name') or r.get('email')}"
    return ics.calendar(name, calendar_events(cfg, r, now), now)


def calendar_html(ident, raw, r, admin_view):
    """Return the calendar link and the button for a new link, or "" without the calendar channel."""
    if not uses_calendar(r) or not r.get("calendar_token"):
        return ""
    url = calendar_url(resolved(raw), ident, r)
    webcal = "webcal://" + url.split("://", 1)[-1]
    return f"""
<fieldset><legend>Kalendár</legend>
<p>Odkaz na váš kalendár:<br><input type="text" readonly value="{esc(url)}" style="width:100%" onclick="this.select()"></p>
<p><a href="{esc(webcal)}">Pridať do kalendára v telefóne alebo počítači (Apple, Outlook)</a></p>
<p class="muted">Google kalendár: Ďalšie kalendáre → + → Z webovej adresy → vložte odkaz.
Kalendár sa obnovuje sám podľa aplikácie: Google raz za 8 až 24 hodín, Outlook približne každé 3 hodiny,
Apple podľa nastavenia účtu. Odkaz nikomu neposielajte, kto ho má, vidí vaše termíny.</p>
<form method="post" action="/calendar/new" onsubmit="return confirm('Starý odkaz prestane fungovať. Pokračovať?')">
{hidden("csrf", csrf_token(ident.user))}{hidden("id", r.get("id", ""))}{hidden("admin_view", "1" if admin_view else "")}
<button type="submit" class="secondary">Vytvoriť nový odkaz</button></form>
</fieldset>"""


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
        proto = environ.get("HTTP_X_FORWARDED_PROTO") or environ.get("wsgi.url_scheme", "http")
        self.base_url = f"{proto}://{environ.get('HTTP_HOST', 'localhost')}"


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
:root{color-scheme:light dark;--bg:#f4f6f5;--card:#fff;--text:#1c2421;--muted:#637069;--line:#e2e7e4;
--brand:#166534;--brand-2:#15803d;--brand-soft:#e7f4ec;--danger:#b91c1c;--danger-soft:#fdecec;--ok-soft:#e7f4ec;
--input:#fff;--shadow:0 1px 2px rgba(16,24,20,.06),0 4px 16px rgba(16,24,20,.06);--r:14px}
@media (prefers-color-scheme:dark){:root{--bg:#0f1412;--card:#171e1b;--text:#e6ece9;--muted:#9aa8a1;--line:#2a3430;
--brand:#4ade80;--brand-2:#86efac;--brand-soft:#173322;--danger:#f87171;--danger-soft:#3a1717;--ok-soft:#173322;
--input:#111715;--shadow:0 1px 2px rgba(0,0,0,.4)}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
a{color:var(--brand)}
.top{position:sticky;top:0;z-index:10;background:var(--card);border-bottom:1px solid var(--line);box-shadow:var(--shadow)}
.top-in{max-width:1040px;margin:0 auto;padding:.6rem clamp(.8rem,3vw,1.5rem);display:flex;align-items:center;gap:.4rem 1rem;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:.5rem;font-weight:700;font-size:1.05rem;color:var(--text);text-decoration:none}
.brand i{display:grid;place-items:center;width:2rem;height:2rem;border-radius:9px;background:var(--brand);color:var(--card);font-style:normal}
.nav{display:flex;gap:.3rem;overflow-x:auto;scrollbar-width:none}
.nav a{padding:.45rem .8rem;border-radius:999px;color:var(--muted);text-decoration:none;white-space:nowrap;font-weight:500}
.nav a:hover{background:var(--bg);color:var(--text)}
.nav a.on{background:var(--brand-soft);color:var(--brand)}
.who{margin-left:auto;color:var(--muted);font-size:.88rem;white-space:nowrap}
.who b{display:inline-block;padding:.15rem .5rem;margin-left:.3rem;border-radius:999px;background:var(--brand-soft);color:var(--brand);font-size:.75rem}
main{max-width:1040px;margin:0 auto;padding:clamp(1rem,3vw,2rem) clamp(.8rem,3vw,1.5rem) 5rem}
h1{font-size:clamp(1.4rem,3.5vw,1.9rem);line-height:1.2;margin:.2rem 0 1.2rem}
h2{font-size:1.2rem;margin:2rem 0 .8rem}
h3{font-size:.95rem;margin:1.2rem 0 .4rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
fieldset{background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow);margin:0 0 1rem;padding:1rem clamp(1rem,3vw,1.5rem) 1.2rem;min-width:0}
legend{float:left;width:100%;padding:0 0 .4rem;margin:0 0 .6rem;font-weight:700;font-size:1.1rem;border-bottom:1px solid var(--line)}
legend+*{clear:both}
fieldset fieldset{box-shadow:none;background:var(--bg);margin-top:1rem}
fieldset fieldset legend{font-size:1rem}
label{display:flex;flex-direction:column;gap:.3rem;margin:.6rem 0;font-weight:500;max-width:34rem}
label br{display:none}
label:has(>input[type=checkbox]){flex-direction:row;align-items:center;gap:.6rem;font-weight:400;min-height:44px;margin:.1rem 0;cursor:pointer}
input[type=checkbox]{width:1.25rem;height:1.25rem;accent-color:var(--brand);flex:none;margin:0}
input:not([type=checkbox]):not([type=hidden]),select{width:100%;min-height:44px;padding:.55rem .75rem;font:inherit;color:var(--text);
background:var(--input);border:1px solid var(--line);border-radius:10px}
input:focus-visible,select:focus-visible,button:focus-visible,a:focus-visible{outline:3px solid color-mix(in srgb,var(--brand) 45%,transparent);outline-offset:2px}
input[readonly]{background:var(--bg);font-family:ui-monospace,Consolas,monospace;font-size:.85rem}
.table-wrap{overflow-x:auto;background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow)}
table{border-collapse:collapse;width:100%}
td,th{padding:.7rem .9rem;text-align:left;vertical-align:top;border-bottom:1px solid var(--line)}
tr:last-child>td{border-bottom:0}
th{font-size:.8rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;font-weight:600}
table.rem{max-width:34rem;margin:.3rem 0}
table.rem td,table.rem th{padding:.3rem .5rem .3rem 0;border:0}
.kv td:first-child{color:var(--muted);width:40%}
button,.btn{display:inline-flex;align-items:center;justify-content:center;min-height:44px;padding:.55rem 1.1rem;border-radius:10px;
border:1px solid var(--brand);background:var(--brand);color:var(--card);font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
button:hover,.btn:hover{background:var(--brand-2);border-color:var(--brand-2)}
button.secondary,.btn.secondary{background:transparent;color:var(--brand)}
button.secondary:hover,.btn.secondary:hover{background:var(--brand-soft)}
button.danger{background:transparent;color:var(--danger);border-color:var(--danger)}
button.danger:hover{background:var(--danger-soft)}
.actions{display:flex;flex-wrap:wrap;gap:.6rem;margin:1.2rem 0}
.row-actions{display:flex;gap:.4rem;flex-wrap:wrap}
.row-actions .btn,.row-actions button{min-height:36px;padding:.3rem .8rem;font-size:.9rem}
.msg,.err{border-radius:12px;padding:.8rem 1rem;margin:0 0 1rem;border:1px solid}
.msg{background:var(--ok-soft);border-color:color-mix(in srgb,var(--brand) 35%,transparent)}
.err{background:var(--danger-soft);border-color:color-mix(in srgb,var(--danger) 35%,transparent)}
.err ul{margin:.3rem 0 0;padding-left:1.2rem}
.muted{color:var(--muted);font-size:.9rem}
.inline{display:inline}
@media (max-width:640px){
.who{order:2;margin-left:auto}.nav{order:3;width:100%}
.actions{position:sticky;bottom:0;margin:1rem -.8rem 0;padding:.7rem .8rem calc(.7rem + env(safe-area-inset-bottom));
background:var(--card);border-top:1px solid var(--line);box-shadow:0 -4px 16px rgba(0,0,0,.08)}
.actions button,.actions .btn{flex:1 1 9rem;padding:.5rem .7rem}
table.list thead,table.list tr.head{display:none}
table.list tr{display:block;padding:.6rem .9rem;border-bottom:1px solid var(--line)}
table.list tr:last-child{border-bottom:0}
table.list td{display:flex;gap:1rem;justify-content:space-between;padding:.25rem 0;border:0;text-align:right}
table.list td::before{content:attr(data-label);color:var(--muted);text-align:left;font-size:.85rem}
table.list td[data-label=""]::before{content:none}
.kv td:first-child{width:auto}
}
"""


def nav_links(ident, title):
    """Return the navigation links. The link of the current page is marked."""
    links = [("/", "Moje nastavenia", not title.startswith(("Používatel", "Upraviť", "Nastavenia")))]
    if ident.admin:
        links += [("/admin/users", "Používatelia", title.startswith(("Používatel", "Upraviť"))),
                  ("/admin/settings", "Nastavenia", title == "Nastavenia")]
    mark = ' class="on" aria-current="page"'
    return "".join(f'<a href="{href}"{mark if on else ""}>{esc(text)}</a>' for href, text, on in links)


def page(ident, title, body, msg="", errors=()):
    notes = f'<p class="msg" role="status">{esc(msg)}</p>' if msg else ""
    if errors:
        notes += '<div class="err" role="alert"><b>Chyby:</b><ul>' + "".join(
            f"<li>{esc(e)}</li>" for e in errors) + "</ul></div>"
    admin = " <b>admin</b>" if ident.admin else ""
    return f"""<!doctype html><html lang="sk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#166534">
<title>{esc(title)} – {APP_TITLE}</title><style>{CSS}</style></head><body>
<header class="top"><div class="top-in"><a class="brand" href="/"><i aria-hidden="true">✓</i>{APP_TITLE}</a>
<nav class="nav" aria-label="Hlavná navigácia">{nav_links(ident, title)}</nav>
<span class="who">{esc(ident.user)}{admin}</span></div></header>
<main><h1>{esc(title)}</h1>{notes}{body}</main></body></html>"""


def recipient_form(ident, raw, r, admin_view):
    cfg = resolved(raw)
    extra = ""
    if admin_view:
        extra = (f'<label>Login v Authelia (prázdne = iba e-mail bez prihlásenia)<br>'
                 f'<input type="text" name="username" value="{esc(r.get("username", ""))}"></label>')
    admin_features = admin_view or ident.admin  # the admin form shows every enabled feature
    shown = visible_modules(cfg, r, admin_features)
    modules = "".join(
        f'<fieldset><legend>{esc(m.title)}</legend>'
        f'{m.form_html(cfg, (r.get("subscriptions") or {}).get(k), prefix(k), feats)}</fieldset>'
        for k, m, feats in shown)
    if not shown:
        modules = '<p class="muted">Admin vám zatiaľ nepovolil žiadne upozornenia.</p>'
    if admin_view:
        modules = allowed_html(cfg, r) + modules
    return f"""
<form method="post" action="/save">
{hidden("csrf", csrf_token(ident.user))}{hidden("id", r.get("id", ""))}{hidden("admin_view", "1" if admin_view else "")}
<fieldset><legend>Kontakt</legend>
<label>E-mail<br><input type="email" name="email" required value="{esc(r.get("email", ""))}"></label>
<label>Meno (oslovenie v e-maile)<br><input type="text" name="name" value="{esc(r.get("name", ""))}"></label>
{extra}
{checkbox("enabled", "Posielať upozornenia", r.get("enabled", True))}
</fieldset>
{modules}
<div class="actions"><button type="submit">Uložiť</button>
<button type="submit" class="secondary" formaction="/test-mail">Poslať testovací e-mail</button></div>
</form>"""


def upcoming_rows(cfg, r, days):
    today = dt.date.today()
    rows = []
    for key, sub in (r.get("subscriptions") or {}).items():
        if key in MODULES:
            m = MODULES[key]
            feats = form_features(cfg, r, key, m, admin=False)  # the run sends only allowed features
            rows += [(d, m.title, label, src)
                     for d, label, src in m.upcoming(cfg, sub, today, days, feats)]
    return sorted(rows)


def upcoming(raw, r, days=30):
    """Return HTML with the next events of one recipient."""
    cfg = resolved(raw)
    if not r.get("subscriptions") or core.recipient_errors(r, cfg):
        return ""
    rows = upcoming_rows(cfg, r, days)
    if not rows:
        return f'<h2>Najbližšie termíny</h2><p class="muted">Žiadne termíny v najbližších {days} dňoch.</p>'
    body = "".join(f'<tr><td data-label="Dátum">{esc(core.fmt_date(d))}</td><td data-label="Modul">{esc(title)}</td>'
                   f'<td data-label="Termín">{esc(label)}</td><td data-label="Zdroj" class="muted">{esc(src)}</td></tr>'
                   for d, title, label, src in rows)
    return (f'<h2>Najbližšie termíny ({days} dní)</h2><div class="table-wrap"><table class="list">'
            f'<tr class="head"><th>Dátum</th><th>Modul</th><th>Termín</th><th>Zdroj</th></tr>{body}</table></div>')


# ----------------------------------------------------------------- forms ---

def recipient_from_form(form, old, cfg, admin_view, admin=False):
    """Return the recipient from the form.

    - admin_view: an admin edits another user, the permission checkboxes set recipients[].allowed.
    - admin without admin_view: an admin edits the own record, the subscribed features become allowed.
    """
    r = dict(old)
    r["email"] = form.get("email", "").strip()
    r["name"] = form.get("name", "").strip()
    r["enabled"] = "enabled" in form
    if admin_view:
        r["username"] = form.get("username", "").strip()
        if not r["username"]:
            r.pop("username")
        r["allowed"] = allowed_from_form(form, cfg)
    subs = dict(old.get("subscriptions") or {})
    for key, m, feats in visible_modules(cfg, old, admin_view or admin):
        sub = m.form_parse(form, subs.get(key), cfg, prefix(key), feats)
        if sub is None:
            subs.pop(key, None)
        else:
            subs[key] = sub
    r["subscriptions"] = subs
    if admin and not admin_view:
        allowed = {k: list(v) for k, v in (old.get("allowed") or {}).items()}
        for key, sub in subs.items():
            if key in MODULES and MODULES[key].features(cfg["modules"][key]):
                allowed[key] = sorted(set(allowed.get(key, [])) | set(sub))
        r["allowed"] = allowed
    return r


def write_secret_file(path, value):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(value)


# ---------------------------------------------------------------- routes ---

class Response(Exception):
    def __init__(self, status, body="", headers=None, ctype=None):
        self.status, self.body, self.headers, self.ctype = status, body, headers or [], ctype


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
        r = {"email": ident.email, "name": ident.name, "enabled": True, "subscriptions": {}}
        note = '<p class="muted">Zatiaľ nemáte odber. Vyplňte formulár a uložte ho.</p>'
    body = (note + recipient_form(ident, raw, r, admin_view=False) + calendar_html(ident, raw, r, False)
            + upcoming(raw, r))
    return page(ident, "Moje nastavenia", body, query.get("msg", ""))


def save_recipient(ident, form, test_only=False):
    with config_lock():
        raw = read_raw()
        cfg = resolved(raw)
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
        r = recipient_from_form(form, old, cfg, admin_view, ident.admin)
        errors = core.recipient_errors(r, cfg, "Formulár")
        if admin_view:
            errors += permission_errors(r, cfg)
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
        if uses_calendar(r) and not r.get("calendar_token"):
            r["calendar_token"] = new_calendar_token()
        if old in raw["recipients"]:
            raw["recipients"][raw["recipients"].index(old)] = r
        else:
            raw["recipients"].append(r)
        write_raw(raw)
    log.info("recipient saved by=%s id=%s email=%s", ident.user, r["id"], r["email"])
    redirect(back, "Nastavenia sú uložené.")


def new_calendar_link(ident, form):
    """Replace the calendar token of the own record, or of any recipient in the admin view."""
    with config_lock():
        raw = read_raw()
        admin_view = ident.admin and form.get("admin_view") == "1"
        r = find(raw, rid=form.get("id", "")) if admin_view else find(raw, username=ident.user)
        if r is None or (not admin_view and r.get("id") != form.get("id", "")):
            raise Response("404 Not Found", "Používateľ neexistuje.")
        r["calendar_token"] = new_calendar_token()
        write_raw(raw)
    log.info("calendar link replaced by=%s id=%s", ident.user, r["id"])
    back = f"/admin/user?id={r['id']}" if admin_view else "/"
    redirect(back, "Nový odkaz na kalendár je vytvorený. Starý odkaz už nefunguje.")


def send_test_mail(raw, r):
    cfg = resolved(raw)
    if not cfg["smtp"].get("host") or not cfg["smtp"].get("from"):
        raise Response("400 Bad Request", "SMTP ešte nie je nastavené. Požiadajte admina.")
    lines = [f"  {core.fmt_date(d)}: {title} – {label}" for d, title, label, _ in upcoming_rows(cfg, r, 14)]
    body = (f"Toto je testovací e-mail z aplikácie {APP_TITLE}.\n\n"
            "Termíny na najbližších 14 dní:\n" + ("\n".join(lines) or "  žiadne"))
    try:
        core.Mailer(cfg).send(r["email"], f"{APP_TITLE} – testovací e-mail", body)
    except Exception as e:
        log.error("test mail to %s failed: %s", r["email"], e)
        raise Response("502 Bad Gateway", f"E-mail sa nepodarilo odoslať: {e}")


def view_users(ident, raw, query):
    require_admin(ident)
    rows = ""
    for r in sorted(raw["recipients"], key=lambda x: (x.get("username") or "~", x.get("email", ""))):
        subs = "; ".join(MODULES[k].summary(s) for k, s in r.get("subscriptions", {}).items() if k in MODULES)
        if not any((r.get("allowed") or {}).values()):
            subs = (subs + " " if subs else "") + "(bez povolení)"
        rows += f"""<tr><td data-label="Login">{esc(r.get("username", "–"))}</td><td data-label="E-mail">{esc(r.get("email"))}</td>
<td data-label="Meno">{esc(r.get("name", ""))}</td><td data-label="Odber">{esc(subs)}</td><td data-label="Aktívny">{"áno" if r.get("enabled", True) else "nie"}</td>
<td data-label=""><div class="row-actions"><a class="btn secondary" href="/admin/user?id={esc(r["id"])}">Upraviť</a>
<form class="inline" method="post" action="/admin/users/delete" onsubmit="return confirm('Zmazať {esc(r.get("email"))}?')">
{hidden("csrf", csrf_token(ident.user))}{hidden("id", r["id"])}<button type="submit" class="danger">Zmazať</button></form></div></td></tr>"""
    body = f"""<div class="table-wrap"><table class="list"><tr class="head"><th>Login</th><th>E-mail</th><th>Meno</th><th>Odber</th><th>Aktívny</th><th></th></tr>
{rows or '<tr><td colspan="6" class="muted">Žiadni používatelia.</td></tr>'}</table></div>
<h2>Pridať používateľa</h2>
<form method="post" action="/admin/users/add"><fieldset><legend>Nový používateľ</legend>{hidden("csrf", csrf_token(ident.user))}
<label>Login v Authelia (nepovinné)<br><input type="text" name="username"></label>
<label>E-mail<br><input type="email" name="email" required></label>
<label>Meno<br><input type="text" name="name"></label>
</fieldset><div class="actions"><button type="submit">Pridať</button></div></form>"""
    return page(ident, "Používatelia", body, query.get("msg", ""))


def add_user(ident, form):
    require_admin(ident)
    with config_lock():
        raw = read_raw()
        username = form.get("username", "").strip()
        r = {"id": uuid.uuid4().hex[:12], "email": form.get("email", "").strip(),
             "name": form.get("name", "").strip(), "enabled": True, "subscriptions": {}}
        if username:
            r["username"] = username
        errors = core.recipient_errors(r, resolved(raw), "Nový používateľ")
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
    with config_lock():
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
            + recipient_form(ident, raw, r, admin_view=True) + calendar_html(ident, raw, r, True)
            + upcoming(raw, r))
    return page(ident, f"Upraviť používateľa {r.get('email')}", body, query.get("msg", ""))


def fmt_ts(v):
    return v.replace("T", " ")[:16] if v else "–"


def view_settings(ident, raw, query, errors=(), form=None):
    require_admin(ident)
    cfg = resolved(raw)
    smtp = raw.get("smtp", {})
    has_pw = bool(cfg["smtp"].get("password_file")) and os.path.exists(cfg["smtp"]["password_file"])
    has_kuma = bool((raw.get("kuma") or {}).get("push_url"))
    state = core.load_json_or_empty(cfg["state_file"])
    f = form or {}

    def val(name, current):
        return esc(f.get(name, current))

    status = [("Posledný beh", fmt_ts(state.get("last_run"))), ("Používatelia", len(raw["recipients"]))]
    for k, m in MODULES.items():
        status += [(f"{m.title}: {label}", text)
                   for label, text in m.status_rows(cfg, state.get("modules", {}).get(k, {}))]
    status_html = "".join(f"<tr><td>{esc(a)}</td><td>{esc(b)}</td></tr>" for a, b in status)
    modules = "".join(
        f'<fieldset><legend>Modul: {esc(m.title)}</legend>'
        f'{checkbox(prefix(k) + "enabled", "Modul je zapnutý", cfg["modules"][k].get("enabled", True))}'
        f'{m.settings_html(cfg["modules"][k], f, prefix(k))}</fieldset>'
        for k, m in MODULES.items())
    sec = [("starttls", "STARTTLS (port 587)"), ("ssl", "SSL/TLS (port 465)"), ("none", "bez šifrovania")]
    body = f"""
<h2>Stav</h2><div class="table-wrap"><table class="kv">{status_html}</table></div>
<form method="post" action="/admin/settings">{hidden("csrf", csrf_token(ident.user))}
<fieldset><legend>Admin</legend>
<label>E-mail admina (chyby, zmeny v zdrojoch)<br><input type="email" name="admin_email" required value="{val("admin_email", raw.get("admin_email", ""))}"></label>
<label>Adresa Web UI (odkaz na nastavenia odberu v e-mailoch, prázdne = bez odkazu)<br><input type="url" name="web_url" value="{val("web_url", raw.get("web_url", ""))}" placeholder="https://client-notify.example.com/"></label>
</fieldset>
<fieldset><legend>SMTP</legend>
<label>Server<br><input type="text" name="smtp_host" value="{val("smtp_host", smtp.get("host", ""))}"></label>
<label>Port<br><input type="number" name="smtp_port" value="{val("smtp_port", smtp.get("port", 587))}"></label>
<label>Šifrovanie<br><select name="smtp_security">{options(sec, f.get("smtp_security", smtp.get("security", "starttls")))}</select></label>
<label>Používateľ (prázdne = bez prihlásenia)<br><input type="text" name="smtp_username" value="{val("smtp_username", smtp.get("username", ""))}"></label>
<label>Heslo {"(uložené, prázdne pole = nemeniť)" if has_pw else "(nie je uložené)"}<br><input type="password" name="smtp_password" autocomplete="new-password"></label>
{checkbox("smtp_password_clear", "Zmazať uložené heslo", False)}
<label>Odosielateľ (From)<br><input type="text" name="smtp_from" value="{val("smtp_from", smtp.get("from", ""))}" placeholder="Upozornenia &lt;upozornenia@example.com&gt;"></label>
</fieldset>
{modules}
<fieldset><legend>Uptime Kuma</legend>
<label>Push URL {"(uložená, prázdne pole = nemeniť)" if has_kuma else "(nie je uložená)"}<br><input type="password" name="kuma_push_url" autocomplete="off"></label>
{checkbox("kuma_clear", "Zmazať push URL", False)}
</fieldset>
<div class="actions"><button type="submit">Uložiť</button>
<button type="submit" class="secondary" formaction="/admin/test-mail" formnovalidate>Poslať testovací e-mail adminovi</button></div>
</form>"""
    return page(ident, "Nastavenia", body, query.get("msg", ""), errors)


def save_settings(ident, form):
    require_admin(ident)
    errors = []
    with config_lock():
        raw = read_raw()
        admin_email = form.get("admin_email", "").strip()
        if not core.valid_email(admin_email):
            errors.append("E-mail admina nie je platný.")
        port = number_field(form, "smtp_port", 1, 65535, "Port", errors)
        security = form.get("smtp_security", "starttls")
        if security not in ("starttls", "ssl", "none"):
            errors.append("Neznáme šifrovanie.")
        web_url = form.get("web_url", "").strip()
        if web_url and not web_url.startswith(("http://", "https://")):
            errors.append("Adresa Web UI musí začínať http:// alebo https://.")
        kuma = form.get("kuma_push_url", "").strip()
        if kuma and not kuma.startswith(("http://", "https://")):
            errors.append("Push URL musí začínať http:// alebo https://.")
        mods = raw.setdefault("modules", {})
        for k, m in MODULES.items():
            settings = mods.setdefault(k, m.default_settings())
            m.settings_parse(form, settings, prefix(k), errors)
            settings["enabled"] = prefix(k) + "enabled" in form
        if errors:
            raise Response("400 Bad Request", view_settings(ident, read_raw(), {}, errors, form))
        raw["admin_email"] = admin_email
        raw["web_url"] = web_url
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
        raw.pop("late_limit_hours", None)  # replaced by the event time of each module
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
    try:
        core.Mailer(resolved(raw)).send(raw["admin_email"], f"[{core.APP_NAME}] Testovací e-mail",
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
               "/admin/settings": save_settings, "/admin/test-mail": admin_test_mail,
               "/calendar/new": new_calendar_link}


def log_path(path):
    """Return the path for the log. The calendar token is a secret and stays out of the log."""
    return CAL_PREFIX + "***" if path.startswith(CAL_PREFIX) else path


def app(environ, start_response):
    path, method = environ.get("PATH_INFO", "/"), environ.get("REQUEST_METHOD", "GET")
    ident = Identity(environ)
    try:
        if path == "/healthz":
            raise Response("200 OK", "ok")
        if not trusted(environ):
            raise Response("403 Forbidden", "Prístup je povolený iba cez reverse proxy.")
        if path.startswith(CAL_PREFIX):  # no login: calendar applications cannot use Authelia
            token = path[len(CAL_PREFIX):]
            if method != "GET" or not token.endswith(".ics"):
                raise Response("404 Not Found", "Kalendár neexistuje.")
            raise Response("200 OK", calendar_feed(read_raw(), token[:-4]), ctype="text/calendar; charset=utf-8")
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
        log.exception("request failed: %s %s", method, log_path(path))
        resp = Response("500 Internal Server Error", f"Chyba servera: {e}")
    body = resp.body
    if not body.lstrip().startswith("<!doctype") and resp.status[:1] in "45":
        body = page(ident, "Chyba", f'<p class="err">{esc(body)}</p><p><a href="/">Späť</a></p>')
    ctype = resp.ctype or ("text/html; charset=utf-8" if body.lstrip().startswith("<!doctype")
                           else "text/plain; charset=utf-8")
    data = body.encode("utf-8")
    headers = [("Content-Type", ctype), ("Content-Length", str(len(data))),
               ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"),
               ("X-Content-Type-Options", "nosniff"), ("Referrer-Policy", "same-origin")] + resp.headers
    if path != "/healthz":
        log.info("%s %s user=%s status=%s", method, log_path(path), ident.user or "-", resp.status.split()[0])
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
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    host, port = LISTEN.rsplit(":", 1)
    web_secret()  # create the secret before the first request
    httpd = make_server(host, int(port), app, server_class=ThreadingServer, handler_class=QuietHandler)
    log.info("web UI listens on %s, config %s, admin group %s, user group %s, modules %s",
             LISTEN, CONFIG, ADMIN_GROUP, USER_GROUP or "(all)", ", ".join(MODULES))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
