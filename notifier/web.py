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
import json
import logging
import os
import re
import secrets
import socketserver
import sys
import threading
import urllib.parse
import uuid
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from zoneinfo import ZoneInfo

from . import core, ics, invites
from .modules import MODULES
from .ui import checkbox, esc, hidden, mail_html, mail_note, mail_p, number_field, options, tabs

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


def same_email(a, b):
    """Return True when both e-mail addresses are the same, ignoring the case and spaces around."""
    return bool(a) and bool(b) and a.strip().casefold() == b.strip().casefold()


def login_of(r):
    """Return the Authelia e-mail that pairs the recipient with the login.

    - recipients[].login_email is the Authelia e-mail; the user cannot change it.
    - recipients[].email is the address for the notifications; the user can change it.
    - An older record without login_email is paired by its e-mail until the next save.
    """
    return r.get("login_email") or r.get("email") or ""


def find(raw, rid=None, email=None):
    """Return the recipient with the id, or with the login e-mail (the Authelia e-mail of the login)."""
    for r in raw["recipients"]:
        if (rid and r.get("id") == rid) or (email and same_email(login_of(r), email)):
            return r
    return None


def email_taken(raw, email, rid=None):
    """Return the other recipient (not the one with rid) that already has the login e-mail, or None."""
    for r in raw["recipients"]:
        if r.get("id") != rid and same_email(login_of(r), email):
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
        if feats is None and not admin and not core.module_allowed(r, k, m, cfg["modules"][k]):
            continue
        if feats is None or feats:
            out.append((k, m, feats))
    return out


def allowed_html(cfg, r, legend="Povolenia"):
    """Return the admin checkboxes that allow the features of every module to one recipient."""
    parts = []
    for k, m in MODULES.items():
        settings = cfg["modules"][k]
        feats = m.features(settings)
        granted = set(((r.get("allowed") or {}).get(k)) or [])
        title = m.title + ("" if settings.get("enabled", True) is not False else " (vypnutý)")
        boxes = "".join(checkbox(f"allow_{k}_{f}", t + ("" if on else " (vypnutá)"), f in granted)
                        for f, t, on in feats)
        parts.append(f'<div class="perm">{checkbox(f"allow_{k}", title, core.module_allowed(r, k, m, settings))}'
                     + (f'<div class="perm-f">{boxes}</div>' if boxes else "") + "</div>")
    if not parts:
        return ""
    return (f'<fieldset><legend>{esc(legend)}</legend><p class="muted">Používateľ vidí a dostáva iba '
            'povolené funkcionality. Nastavenia odberu sa zobrazia po uložení.</p>' + "".join(parts) + "</fieldset>")


def allowed_from_form(form, cfg):
    """Return recipients[].allowed from the admin checkboxes. A module without its checkbox has no key."""
    return {k: [f for f, _, _ in m.features(cfg["modules"][k]) if f"allow_{k}_{f}" in form]
            for k, m in MODULES.items() if f"allow_{k}" in form}


def allowed_errors(allowed, cfg):
    """Return errors for an allowed module with features but without an allowed feature."""
    return [f"Modul {m.title}: zaškrtnite aspoň jednu funkcionalitu alebo zrušte povolenie modulu."
            for k, m in MODULES.items() if k in allowed and m.features(cfg["modules"][k]) and not allowed[k]]


def has_permissions(r, cfg):
    """Return True when the admin allows at least one module to the recipient."""
    return any(core.module_allowed(r, k, m, cfg["modules"][k]) for k, m in MODULES.items())


def drop_unallowed(r, cfg):
    """Remove the subscriptions of features that the recipient may not use. Return the removed titles.

    - A module subscription without a feature left is removed too.
    """
    removed = []
    subs = r.get("subscriptions") or {}
    for k, m in MODULES.items():
        feats = {f: title for f, title, _ in m.features(cfg["modules"][k])}
        if not feats and k in subs and k not in (r.get("allowed") or {}):
            removed.append(m.title)
            del subs[k]
            continue
        if not feats or not isinstance(subs.get(k), dict):
            continue
        granted = set(((r.get("allowed") or {}).get(k)) or [])
        for f in [f for f in subs[k] if f in feats and f not in granted]:
            removed.append(f"{m.title} – {feats[f]}")
            del subs[k][f]
        if not subs[k]:
            del subs[k]
    return removed


# -------------------------------------------------------------- calendar ---

CAL_PREFIX = "/cal/"


def uses_calendar(r):
    """Return True when a subscription of the recipient has the calendar channel."""
    for sub in (r.get("subscriptions") or {}).values():
        subs = sub.values() if isinstance(sub, dict) and "types" not in sub else [sub]
        if any(isinstance(x, dict) and "calendar" in core.channels_of(x) for x in subs):
            return True
    return False


def uses_invite(r):
    """Return True when a subscription of the recipient has the invite channel."""
    for sub in ((r or {}).get("subscriptions") or {}).values():
        subs = sub.values() if isinstance(sub, dict) and "types" not in sub else [sub]
        if any(isinstance(x, dict) and "invite" in core.channels_of(x) for x in subs):
            return True
    return False


def run_later(fn, *args):
    """Run fn(*args) in a background thread. An exception goes to the log."""
    def work():
        try:
            fn(*args)
        except Exception:
            log.exception("background job %s failed", getattr(fn, "__name__", fn))
    threading.Thread(target=work, daemon=True).start()


def sync_invites_later(raw, recipients):
    """Sync the calendar invitations of the recipients in the background, for those with the invite channel.

    - Give the old and the new record, so a removed channel, feature, module or user gets its cancels at once.
    """
    keys = {core.recipient_key(r) for r in recipients if r and uses_invite(r)}
    cfg = resolved(raw)
    if keys and cfg["smtp"].get("host") and cfg["smtp"].get("from"):
        run_later(invites.sync_now, cfg, keys)


def uses_push(r):
    """Return True when a subscription of the recipient has the mobile channel (ntfy)."""
    for sub in ((r or {}).get("subscriptions") or {}).values():
        subs = sub.values() if isinstance(sub, dict) and "types" not in sub else [sub]
        if any(isinstance(x, dict) and "push" in core.channels_of(x) for x in subs):
            return True
    return False


def new_push_topic():
    """Return a new secret ntfy topic (letters, digits, - and _)."""
    return "cn-" + secrets.token_urlsafe(18)


NTFY_APPS = (("Android (Google Play)", "https://play.google.com/store/apps/details?id=io.heckel.ntfy"),
             ("Android (F-Droid)", "https://f-droid.org/packages/io.heckel.ntfy/"),
             ("iPhone (App Store)", "https://apps.apple.com/app/ntfy/id1625396347"))


def push_guide(cfg, r):
    """Return the subject and the text of the mail with the secret topic and the steps for the ntfy app."""
    server = cfg["ntfy"]["server"]
    lines = [f"Dobrý deň{', ' + r['name'] if r.get('name') else ''},", "",
             f"upozornenia z aplikácie {APP_TITLE} môžu chodiť do mobilu cez aplikáciu ntfy.", "",
             "1. Nainštalujte aplikáciu ntfy:"] + [f"   {t}: {u}" for t, u in NTFY_APPS] + [
             "2. V aplikácii stlačte + (Subscribe to topic) a zadajte tému:", f"   {r['push_topic']}",
             f"   Server: {server}" + (" (predvolený, netreba meniť)" if server == core.NTFY_SERVER else
                                       " (zapnite Use another server a zadajte ho)"), "",
             f"Alebo otvorte v mobile odkaz: {server}/{r['push_topic']}", "",
             "Téma je tajná. Kto ju pozná, dostáva vaše upozornenia. Tento e-mail nikomu nepreposielajte."]
    return f"{APP_TITLE} – upozornenia do mobilu", "\n".join(lines)


def push_guide_html(cfg, r):
    """Return the HTML version of the guide mail of push_guide()."""
    server = cfg["ntfy"]["server"]
    url = f"{server}/{r['push_topic']}"
    apps = "<br>".join(f'<a href="{esc(u)}" style="color:#166534;">{esc(t)}</a>' for t, u in NTFY_APPS)
    srv = ("Server ostáva predvolený, netreba ho meniť." if server == core.NTFY_SERVER else
           f"V aplikácii zapnite <i>Use another server</i> a zadajte {esc(server)}.")
    body = (f"<p style=\"margin:0 0 14px;\">Dobrý deň{', ' + esc(r['name']) if r.get('name') else ''},<br>"
            f"upozornenia z aplikácie {esc(APP_TITLE)} môžu chodiť do mobilu cez aplikáciu ntfy.</p>"
            f'<p style="margin:0 0 6px;font-weight:700;">1. Nainštalujte aplikáciu ntfy</p><p style="margin:0 0 14px;">{apps}</p>'
            '<p style="margin:0 0 6px;font-weight:700;">2. V aplikácii stlačte + a zadajte tému</p>'
            '<p style="margin:0 0 6px;"><span style="display:inline-block;font-family:Consolas,monospace;font-size:15px;'
            f'background:#f1f5f4;border:1px solid #e5e7eb;border-radius:6px;padding:8px 10px;">{esc(r["push_topic"])}</span></p>'
            f'<p style="margin:0 0 14px;font-size:14px;color:#6b7280;">{srv}</p>'
            + mail_note("<strong>Téma je tajná.</strong> Kto ju pozná, dostáva vaše upozornenia. "
                        "Tento e-mail nikomu nepreposielajte."))
    return mail_html("Upozornenia do mobilu", body, kicker=APP_TITLE,
                     preheader="Ako nastaviť aplikáciu ntfy pre upozornenia do mobilu.",
                     button=("Otvoriť tému v mobile", url),
                     footer=f"Tento e-mail ste si vyžiadali v nastaveniach aplikácie {APP_TITLE}.")


def push_html(ident, raw, r, admin_view):
    """Return the ntfy topic, the steps and the buttons, or "" without the mobile channel."""
    if not uses_push(r) or not r.get("push_topic"):
        return ""
    server = resolved(raw)["ntfy"]["server"]
    url = f"{server}/{r['push_topic']}"
    apps = " · ".join(f'<a href="{esc(u)}">{esc(t)}</a>' for t, u in NTFY_APPS)
    note = ("" if server == core.NTFY_SERVER else
            f" V aplikácii zapnite <i>Use another server</i> a zadajte <code>{esc(server)}</code>.")
    return f"""
<fieldset><legend>Mobil (ntfy)</legend>
<p>1. Nainštalujte aplikáciu ntfy: {apps}</p>
<p>2. V aplikácii stlačte <b>+</b> a zadajte tému:<br><input type="text" readonly value="{esc(r["push_topic"])}" style="width:100%" onclick="this.select()">{note}</p>
<p>Alebo otvorte v mobile odkaz: <a href="{esc(url)}">{esc(url)}</a></p>
<p class="muted">Téma je tajná. Kto ju pozná, dostáva vaše upozornenia.</p>
<button type="submit" class="secondary" form="pushform">Poslať návod e-mailom</button>
<button type="submit" class="secondary" form="pushform" formaction="/push/test">Poslať skúšobnú notifikáciu</button>
</fieldset>"""


def push_form(ident, r, admin_view):
    """Return the form of the mobile buttons. It stays outside the main form."""
    return (f'<form id="pushform" method="post" action="/push/guide">'
            f'{hidden("csrf", csrf_token(ident.user))}{hidden("id", r.get("id", ""))}'
            f'{hidden("admin_view", "1" if admin_view else "")}</form>')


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
    """Return the ICS events of every allowed subscription of one recipient with the calendar channel."""
    return core.recipient_calendar_events(cfg, r, now, "calendar")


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
<button type="submit" class="secondary" form="calnew">Vytvoriť nový odkaz</button>
</fieldset>"""


def calendar_form(ident, r, admin_view):
    """Return the form for a new calendar link. It stays outside the main form, its button is in the Kalendár tab."""
    return (f'<form id="calnew" method="post" action="/calendar/new" '
            f'onsubmit="return confirm(\'Starý odkaz prestane fungovať. Pokračovať?\')">'
            f'{hidden("csrf", csrf_token(ident.user))}{hidden("id", r.get("id", ""))}'
            f'{hidden("admin_view", "1" if admin_view else "")}</form>')


# -------------------------------------------------------------- identity ---

class Identity:
    def __init__(self, environ):
        self.user = environ.get("HTTP_REMOTE_USER", "").strip()
        self.email = environ.get("HTTP_REMOTE_EMAIL", "").strip().lower()  # the own record is paired by it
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
.nav{order:1;display:flex;gap:.3rem;overflow-x:auto;scrollbar-width:none}
.nav a{padding:.45rem .8rem;border-radius:999px;color:var(--muted);text-decoration:none;white-space:nowrap;font-weight:500}
.nav a:hover{background:var(--bg);color:var(--text)}
.nav a.on{background:var(--brand-soft);color:var(--brand)}
.who{order:2;margin-left:auto;color:var(--muted);font-size:.88rem;white-space:nowrap}
.navbtn{display:none}
dialog.confirm{border:0;border-radius:14px;padding:1.2rem 1.3rem 1rem;max-width:min(26rem,calc(100vw - 2rem));
background:var(--card);color:var(--text);box-shadow:0 20px 50px rgba(0,0,0,.3)}
dialog.confirm::backdrop{background:rgba(0,0,0,.45)}
dialog.confirm p{margin:0 0 .5rem}dialog.confirm .c-q{font-weight:600;font-size:1.05rem}
.c-act{display:flex;gap:.6rem;justify-content:flex-end;margin-top:1rem}
.c-act .c-ok{background:var(--danger);color:#fff;border-color:var(--danger)}.c-act .c-ok:hover{background:var(--danger);filter:brightness(1.1)}
.who b{display:inline-block;padding:.15rem .5rem;margin-left:.3rem;border-radius:999px;background:var(--brand-soft);color:var(--brand);font-size:.75rem}
main{max-width:1040px;margin:0 auto;padding:clamp(1rem,3vw,2rem) clamp(.8rem,3vw,1.5rem) 5rem}
h1{font-size:clamp(1.4rem,3.5vw,1.9rem);line-height:1.2;margin:.2rem 0 1.2rem}
h2{font-size:1.2rem;margin:2rem 0 .8rem}
h3{font-size:.95rem;margin:1.2rem 0 .4rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
fieldset{background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow);margin:0 0 1rem;padding:1rem clamp(1rem,3vw,1.5rem) 1.2rem;min-width:0}
legend{float:left;width:100%;padding:0 0 .4rem;margin:0 0 .6rem;font-weight:700;font-size:1.1rem;border-bottom:1px solid var(--line)}
legend~*{clear:both}
fieldset fieldset{box-shadow:none;background:var(--bg);margin-top:1rem}
fieldset fieldset legend{font-size:1rem}
label{display:flex;flex-direction:column;gap:.3rem;margin:.6rem 0;font-weight:500;max-width:34rem}
label br{display:none}
label:has(>input[type=checkbox]){flex-direction:row;align-items:center;gap:.6rem;font-weight:400;min-height:44px;margin:.1rem 0;cursor:pointer}
input[type=checkbox]{width:1.25rem;height:1.25rem;accent-color:var(--brand);flex:none;margin:0}
input:not([type=checkbox]):not([type=radio]):not([type=hidden]),select{width:100%;min-height:44px;padding:.55rem .75rem;font:inherit;color:var(--text);
background:var(--input);border:1px solid var(--line);border-radius:10px}
input:focus-visible,select:focus-visible,button:focus-visible,a:focus-visible{outline:3px solid color-mix(in srgb,var(--brand) 45%,transparent);outline-offset:2px}
input[readonly]{background:var(--bg);font-family:ui-monospace,Consolas,monospace;font-size:.85rem}
input:disabled{background:var(--bg);color:var(--muted);cursor:not-allowed;opacity:1}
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
.tabs{margin:0 0 1rem}
details.add{margin:0 0 1.2rem}details.add>summary{list-style:none;cursor:pointer;width:max-content}details.add>summary::-webkit-details-marker{display:none}details[open].add>summary{margin-bottom:1rem}.add-act{margin:0 0 .5rem}
.ok{color:var(--brand);font-weight:600}.bad{color:#b91c1c;font-weight:600}
.ovr-list{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden;margin:.6rem 0}
.ovr-h,.ovr>summary{display:grid;grid-template-columns:8.5rem 9.5rem minmax(5rem,1fr) 8.5rem minmax(0,1.6fr);gap:.8rem;padding:.5rem .9rem;align-items:center}
.ovr-h{font-size:.78rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em;font-weight:600;border-bottom:1px solid var(--line)}
.ovr{border-bottom:1px solid var(--line)}.ovr:last-child{border-bottom:0}
.ovr>summary{list-style:none;cursor:pointer;min-height:44px}.ovr>summary::-webkit-details-marker{display:none}
.ovr>summary:hover{background:var(--bg)}.ovr[open]>summary{background:var(--brand-soft);font-weight:600}
.ovr>summary span:last-child{color:var(--muted);font-size:.88rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ovr.past>summary{color:var(--muted)}
.ovr-e{display:grid;grid-template-columns:repeat(auto-fit,minmax(11rem,1fr));gap:0 1rem;padding:.3rem .9rem .8rem;background:var(--bg);border-top:1px solid var(--line)}
.ovr-e .wide{grid-column:1/-1;max-width:none}.ovr-t{display:flex;flex-wrap:wrap;gap:0 1.2rem}.ovr-x{color:var(--danger)}
.ovr-empty{margin:0;padding:.8rem .9rem}
.field-act{display:flex;flex-wrap:wrap;align-items:center;gap:.4rem .8rem;margin:-.3rem 0 1rem}
.perm{margin:0 0 .8rem}.perm>label{font-weight:700}.perm-f{margin:.2rem 0 0 1.7rem}
.perm:has(>label input:not(:checked))>.perm-f{display:none}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(15rem,1fr));gap:1rem;margin:0 0 1.2rem}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow);padding:.9rem 1.1rem}
.card h3{margin:0 0 .4rem}
.card p{margin:0;line-height:1.7}
.pill{display:inline-flex;align-items:center;padding:.1rem .6rem;border-radius:999px;font-size:.85rem;font-weight:600;white-space:nowrap;
color:var(--c);background:color-mix(in srgb,var(--c) 13%,transparent);border:1px solid color-mix(in srgb,var(--c) 40%,transparent)}
@media (prefers-color-scheme:dark){.pill{color:color-mix(in srgb,var(--c) 55%,#fff)}}
.dot{display:inline-block;width:.8rem;height:.8rem;border-radius:50%;background:var(--c);margin-right:.45rem;vertical-align:-.05rem;
box-shadow:0 0 0 2px var(--card),0 0 0 3px var(--line)}
td .what{display:block}
td small{display:block;font-size:.78rem}
.dirty .actions::before{content:"Máte neuložené zmeny";flex:1 1 100%;color:var(--danger);font-weight:600;font-size:.9rem}
.tab-r{position:absolute;opacity:0;width:1px;height:1px;pointer-events:none}
.tab-bar{display:flex;gap:.2rem;overflow-x:auto;scrollbar-width:none;border-bottom:1px solid var(--line);margin:0 0 1rem}
label.tab-l{flex:none;flex-direction:row;align-items:center;gap:.4rem;margin:0;max-width:none;min-height:44px;padding:.6rem 1rem;
border-bottom:3px solid transparent;color:var(--muted);font-weight:600;cursor:pointer;white-space:nowrap}
label.tab-l:hover{color:var(--text)}
.tab-p{display:none}
.tab-b{display:inline-grid;place-items:center;min-width:1.35rem;height:1.35rem;padding:0 .3rem;border-radius:999px;font-size:.75rem;background:var(--bg);color:var(--muted)}
.tab-b-ok{background:var(--brand-soft);color:var(--brand)}
.tab-b-err{background:var(--danger-soft);color:var(--danger)}
.tab-p .tab-bar{border:0;gap:.4rem}
.tab-p label.tab-l{min-height:38px;padding:.35rem .9rem;border:1px solid var(--line);border-radius:999px}
@media (min-width:641px){td.nw{white-space:nowrap}}
@media (min-width:641px){table.list td,table.list th{padding:.45rem .8rem;vertical-align:middle}td.act{width:1%;white-space:nowrap}td.act .row-actions{flex-wrap:nowrap;justify-content:flex-end}td.act .row-actions .btn,td.act .row-actions button{min-height:32px;padding:.2rem .7rem}}
@media (max-width:640px){
.ovr-h{display:none}.ovr>summary{grid-template-columns:1fr 1fr;gap:.1rem .8rem}
.ovr>summary span:nth-child(n+3){font-size:.85rem;color:var(--muted)}.ovr>summary span:last-child{grid-column:1/-1}
.tab-bar{-webkit-mask-image:linear-gradient(90deg,#000 80%,transparent);mask-image:linear-gradient(90deg,#000 80%,transparent)}
.cards{grid-template-columns:1fr 1fr;gap:.6rem}.card{padding:.7rem .8rem}.card:first-child{grid-column:1/-1}
.card p{font-size:.92rem}.card .pill{white-space:normal}
.who{order:2;margin-left:auto}.nav{order:4;width:100%;flex-direction:column;overflow:visible}
.navbtn{order:3;display:grid;place-items:center;width:44px;height:44px;border:1px solid var(--line);border-radius:10px;
cursor:pointer;font-size:1.3rem;color:var(--text);user-select:none}
.navt:checked+.navbtn{background:var(--brand-soft);color:var(--brand)}
.navt~.nav{display:none}.navt:checked~.nav{display:flex;padding:.3rem 0 .2rem;border-top:1px solid var(--line)}
.navt~.nav a{padding:.75rem .8rem;border-radius:10px}
.actions{position:sticky;bottom:0;margin:1rem -.8rem 0;padding:.7rem .8rem calc(.7rem + env(safe-area-inset-bottom));
background:var(--card);border-top:1px solid var(--line);box-shadow:0 -4px 16px rgba(0,0,0,.08)}
.actions button,.actions .btn{flex:1 1 9rem;padding:.5rem .7rem}
table.list thead,table.list tr.head{display:none}
table.list tr{display:block;padding:.6rem .9rem;border-bottom:1px solid var(--line)}
table.list tr:last-child{border-bottom:0}
table.list td{display:flex;gap:1rem;justify-content:space-between;padding:.25rem 0;border:0;text-align:right}
table.list td::before{content:attr(data-label);color:var(--muted);text-align:left;font-size:.85rem}
table.list td[data-label=""]::before{content:none}
table.list.users tr{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:.1rem .8rem;padding:.6rem .9rem;align-items:center}
table.list.users tr.head{display:none}
table.list.users td{display:block;grid-column:1;padding:0;text-align:left;overflow-wrap:anywhere}
table.list.users td::before{content:none}
table.list.users td:empty,table.list.users td.u-on{display:none}
table.list.users td.u-name{order:1;font-weight:600}
table.list.users td.u-mail{order:2;color:var(--muted);font-size:.88rem}
table.list.users td.u-subs{order:3;font-size:.85rem;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
table.list.users td.u-off{order:4;color:var(--danger);font-size:.85rem;font-weight:600}
table.list.users td.u-off::before{content:"Aktívny: "}
table.list.users td.act{grid-column:2;grid-row:1/span 4}
table.list.users .row-actions{flex-direction:column;gap:.3rem}
table.list.users .row-actions .btn,table.list.users .row-actions button{min-height:34px;padding:.2rem .7rem;font-size:.85rem;width:100%}
.kv td:first-child{width:auto}
}
"""


def nav_links(ident, title):
    """Return the navigation links. The link of the current page is marked."""
    links = [("/", "Moje nastavenia", not title.startswith(("Používatel", "Upraviť", "Nastavenia", "Logy")))]
    if ident.admin:
        links += [("/admin/users", "Používatelia", title.startswith(("Používatel", "Upraviť"))),
                  ("/admin/logs", "Logy", title == "Logy"),
                  ("/admin/settings", "Nastavenia", title == "Nastavenia")]
    mark = ' class="on" aria-current="page"'
    return "".join(f'<a href="{href}"{mark if on else ""}>{esc(text)}</a>' for href, text, on in links)


# Warn before leaving a page with unsaved changes in a form with data-guard.
# - The script compares the form with its state at load time, so undoing a change clears the warning.
# - The tab radios (tab_*) do not count as changes. A page with errors starts as changed (the input is not saved).
# A form with data-confirm opens the confirm dialog before it is sent (fallback: the browser confirm).
CONFIRM_HTML = """<dialog id="confirm" class="confirm" aria-labelledby="confirm-q"><form method="dialog">
<p id="confirm-q" class="c-q"></p><p class="c-d muted"></p><p class="muted">Táto akcia sa nedá vrátiť.</p>
<div class="c-act"><button value="no" class="secondary" autofocus>Zrušiť</button><button value="yes" class="danger c-ok">Zmazať</button></div>
</form></dialog>"""
CONFIRM_JS = """(()=>{const d=document.getElementById('confirm');let f=null;
document.addEventListener('submit',e=>{const t=e.target;if(!t.dataset||!t.dataset.confirm)return;
if(!d||!d.showModal){if(!confirm(t.dataset.confirm))e.preventDefault();return;}
e.preventDefault();f=t;d.querySelector('.c-q').textContent=t.dataset.confirm;
d.querySelector('.c-d').textContent=t.dataset.detail||'';d.querySelector('.c-ok').textContent=t.dataset.okLabel||'Potvrdiť';
d.returnValue='';d.showModal();},true);
if(d){d.addEventListener('close',()=>{if(d.returnValue==='yes'&&f)f.submit();f=null;});
d.addEventListener('click',e=>{if(e.target===d)d.close('no');});}})();"""

GUARD_JS = """(()=>{const fs=[...document.querySelectorAll('form[data-guard]')];if(!fs.length)return;
const snap=f=>JSON.stringify([...new FormData(f)].filter(([k])=>!k.startsWith('tab_')));
const start=new Map(fs.map(f=>[f,document.querySelector('.err')?null:snap(f)]));let leaving=false;
const dirty=()=>fs.some(f=>start.get(f)!==snap(f));
const mark=()=>document.body.classList.toggle('dirty',dirty());
fs.forEach(f=>{f.addEventListener('input',mark);f.addEventListener('change',mark);
f.addEventListener('submit',()=>{leaving=true})});
addEventListener('beforeunload',e=>{if(!leaving&&dirty()){e.preventDefault();e.returnValue=''}});
document.addEventListener('invalid',e=>{for(let p=e.target.closest('.tab-p');p;p=p.parentElement.closest('.tab-p')){
const r=p.closest('.tabs').querySelector(':scope>.tab-r[value="'+p.dataset.tab+'"]');if(r)r.checked=true}},true);mark()})();"""


ADD_ROW_JS = """document.addEventListener('click',e=>{const b=e.target.closest('[data-add-row]');if(!b)return;e.preventDefault();
const t=document.getElementById(b.dataset.addRow),l=document.getElementById(b.dataset.list),c=document.querySelector('input[name="'+b.dataset.counter+'"]');
if(!t||!l||!c)return;const i=c.value;l.insertAdjacentHTML('beforeend',t.innerHTML.split('__I__').join(i));c.value=+i+1;
const em=l.querySelector('.ovr-empty');if(em)em.remove();const r=l.lastElementChild;r.open=true;
const f=r.querySelector('input:not([type=hidden])');if(f)f.focus();c.dispatchEvent(new Event('change',{bubbles:true}));});"""


def page(ident, title, body, msg="", errors=()):
    notes = f'<p class="msg" role="status">{esc(msg)}</p>' if msg else ""
    if errors:
        notes += '<div class="err" role="alert"><b>Chyby:</b><ul>' + "".join(
            f"<li>{esc(e)}</li>" for e in errors) + "</ul></div>"
    admin = " <b>admin</b>" if ident.admin else ""
    # On a narrow screen the admin links fold into a menu: the button toggles a hidden checkbox (no JS).
    menu_button = ('<input type="checkbox" id="navt" class="navt" hidden>'
                   '<label for="navt" class="navbtn" aria-label="Menu" title="Menu">☰</label>' if ident.admin else "")
    script = f"<script>{GUARD_JS}</script>" if "data-guard" in body else ""
    if "data-confirm" in body:
        script += f"{CONFIRM_HTML}<script>{CONFIRM_JS}</script>"
    if "data-add-row" in body:
        script += f"<script>{ADD_ROW_JS}</script>"
    return f"""<!doctype html><html lang="sk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#166534">
<title>{esc(title)} – {APP_TITLE}</title><style>{CSS}</style></head><body>
<header class="top"><div class="top-in"><a class="brand" href="/"><i aria-hidden="true">✓</i>{APP_TITLE}</a>
<span class="who">{esc(ident.user)}{admin}</span>{menu_button}
<nav class="nav" aria-label="Hlavná navigácia">{nav_links(ident, title)}</nav></div></header>
<main><h1>{esc(title)}</h1>{notes}{body}</main>{script}</body></html>"""


def recipient_form(ident, raw, r, admin_view, active=None, errors=()):
    cfg = resolved(raw)
    if admin_view:
        login_field = (f'<label>E-mail prihlásenia (Authelia)<br>'
                       f'<input type="email" name="login_email" required value="{esc(login_of(r))}"></label>')
    else:  # the own record is paired by the Authelia e-mail, so the user cannot change it
        login_field = (f'<label>E-mail prihlásenia (Authelia, nedá sa zmeniť)<br>'
                       f'<input type="email" disabled value="{esc(ident.email or login_of(r))}"></label>')
    notify = r.get("email") or (login_of(r) if admin_view else ident.email or login_of(r))
    email_field = (f'{login_field}<label>E-mail na upozornenia (predvolene e-mail prihlásenia)<br>'
                   f'<input type="email" name="email" required value="{esc(notify)}"></label>')
    manage = admin_view  # the own page of an admin is the same as the page of every user
    shown = visible_modules(cfg, r, False)  # everybody sees only the allowed modules and features, also the admin
    modules = "".join(
        f'<fieldset><legend>{esc(m.title)}</legend>'
        f'{m.form_html(cfg, (r.get("subscriptions") or {}).get(k), prefix(k), feats)}</fieldset>'
        for k, m, feats in shown)
    contact = f"""<fieldset><legend>Kontakt</legend>
{email_field}
<p class="field-act"><button type="submit" class="secondary" formaction="/test-mail">Poslať testovací e-mail</button>
<span class="muted">Na adresu v poli, aj pred uložením.</span></p>
<label>Meno (oslovenie v e-maile)<br><input type="text" name="name" value="{esc(r.get("name", ""))}"></label>
{checkbox("enabled", "Posielať upozornenia", r.get("enabled", True))}
</fieldset>"""
    subscribed = any(MODULES[k].summary(s) for k, s in (r.get("subscriptions") or {}).items() if k in MODULES)
    items = [("kontakt", "Kontakt", contact, "")]
    if shown:  # without an allowed module the page has no dates and no subscriptions
        items[:0] = [("terminy", "Termíny", upcoming(raw, r) or '<p class="muted">Zatiaľ nemáte žiadny odber.</p>', ""),
                     ("odbery", "Odbery", modules, "ok" if subscribed else "off")]
    perms = allowed_html(cfg, r) if manage else ""
    note = ""
    if not shown:
        if perms:
            note = '<p class="muted">Najprv zaškrtnite moduly a funkcionality v tabe Povolenia a uložte.</p>'
        elif ident.admin and r.get("id"):
            note = (f'<p class="muted">Nemáte povolený žiadny modul. Povoľte si ho v '
                    f'<a href="/admin/user?id={esc(r["id"])}&amp;tab=povolenia">Používatelia → váš účet → Povolenia</a>.</p>')
        else:
            note = '<p class="muted">Admin vám zatiaľ nepovolil žiadne upozornenia.</p>' + ""
    if perms:
        items.insert(0, ("povolenia", "Povolenia", perms, "ok" if has_permissions(r, cfg) else "off"))
    cal = calendar_html(ident, raw, r, admin_view)
    if cal:
        items.append(("kalendar", "Kalendár", cal, ""))
    mobile = push_html(ident, raw, r, admin_view)
    if mobile:
        items.append(("mobil", "Mobil", mobile, ""))
    if errors:
        bad = error_tab(errors)
        items = [(k, t, b, "err" if k == bad else badge) for k, t, b, badge in items]
        active = bad
    active = active or ("terminy" if subscribed else "odbery" if shown else "povolenia" if perms else "kontakt")
    return f"""{summary_html(cfg, r)}{note}
<form method="post" action="/save" data-guard>
{hidden("csrf", csrf_token(ident.user))}{hidden("id", r.get("id", ""))}{hidden("admin_view", "1" if admin_view else "")}
{tabs("page", items, active)}
<div class="actions"><button type="submit">Uložiť</button></div>
</form>{calendar_form(ident, r, admin_view) if cal else ""}{push_form(ident, r, admin_view) if mobile else ""}"""


def error_tab(errors):
    """Return the tab of the recipient form that shows the first problem of the errors."""
    text = " ".join(errors)
    if re.search(r"Formulár \(", text):
        return "odbery"
    return "kontakt"


def channel_codes(r):
    """Return the set of channels in the subscriptions of the recipient that have at least one type."""
    used = set()
    for sub in ((r or {}).get("subscriptions") or {}).values():
        subs = sub.values() if isinstance(sub, dict) and "types" not in sub else [sub]
        for x in subs:
            if isinstance(x, dict) and x.get("types"):
                used |= set(core.channels_of(x))
    return used


def channels_used(r):
    """Return the labels of the channels in all subscriptions of the recipient."""
    used = channel_codes(r)
    return [label for c, label in core.CHANNELS.items() if c in used]


def pill(text, color):
    return f'<span class="pill" style="--c:{esc(color or "#637069")}">{esc(text)}</span>'


def dot(color):
    return f'<span class="dot" style="--c:{esc(color)}" aria-hidden="true"></span>' if color else ""


def summary_html(cfg, r):
    """Return the summary cards: next date, subscriptions and channels."""
    if not r.get("subscriptions") or core.recipient_errors(r, cfg):
        return ""
    items = upcoming_items(cfg, r, 30)
    if items:
        i = items[0]
        nxt = (f'<b>{esc(core.when_words(i["date"], dt.date.today()).capitalize())}</b>, {esc(core.fmt_date(i["date"]))}'
               f'<br>{pill(i["place"], i["place_color"]) + "<br>" if i["place"] else ""}'
               f'<span class="what">{dot(i["color"])}{esc(i["what"])}</span>')
    else:
        nxt = '<span class="muted">Žiadny termín v najbližších 30 dňoch.</span>'
    places = sorted({(i["place"], i["place_color"]) for i in upcoming_items(cfg, r, 400) if i["place"]})
    subs = " ".join(pill(p, c) for p, c in places) or esc("; ".join(
        MODULES[k].summary(s) for k, s in r["subscriptions"].items() if k in MODULES))
    chans = ", ".join(channels_used(r)) or "–"
    return (f'<div class="cards"><div class="card"><h3>Najbližší termín</h3><p>{nxt}</p></div>'
            f'<div class="card"><h3>Odbery</h3><p>{subs}</p></div>'
            f'<div class="card"><h3>Spôsob upozornenia</h3><p>{esc(chans)}</p></div></div>')


def upcoming_items(cfg, r, days):
    """Return the next events of every allowed subscription as dicts with the module title."""
    today = dt.date.today()
    rows = []
    for key, sub in (r.get("subscriptions") or {}).items():
        if key in MODULES:
            m = MODULES[key]
            feats = form_features(cfg, r, key, m, admin=False)  # the run sends only allowed features
            rows += [dict(x, module=m.title) for x in m.upcoming_detail(cfg, sub, today, days, feats)]
    return sorted(rows, key=lambda x: (x["date"], x["place"], x["what"]))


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
    rows = upcoming_items(cfg, r, days)
    if not rows:
        return f'<h2>Najbližšie termíny</h2><p class="muted">Žiadne termíny v najbližších {days} dňoch.</p>'
    body = "".join(f'<tr><td data-label="Dátum" class="nw">{esc(core.fmt_date(i["date"]))}</td>'
                   f'<td data-label="Kde" class="nw">{pill(i["place"] or i["module"], i["place_color"])}</td>'
                   f'<td data-label="Termín"><span class="what">{dot(i["color"])}{esc(i["what"])}</span>'
                   f'<small class="muted">{esc(i["module"])}</small></td>'
                   f'<td data-label="Zdroj" class="nw muted">{esc(i["source"])}</td></tr>'
                   for i in rows)
    return (f'<h2>Najbližšie termíny ({days} dní)</h2><div class="table-wrap"><table class="list">'
            f'<tr class="head"><th>Dátum</th><th>Kde</th><th>Termín</th><th>Zdroj</th></tr>{body}</table></div>')


# ----------------------------------------------------------------- forms ---

def recipient_from_form(form, old, cfg, admin_view, admin=False):
    """Return the recipient from the form.

    - admin_view: an admin edits another user, the permission checkboxes set recipients[].allowed.
    - admin without admin_view: the own record of an admin works like the record of every user.
    - The form shows and parses only the allowed modules and features, also for an admin.
    """
    r = dict(old)
    r.pop("username", None)  # older versions paired the user by the Authelia login; now login_email does it
    r["email"] = form.get("email", "").strip().lower() or login_of(old)  # empty = the login e-mail
    r["name"] = form.get("name", "").strip()
    r["enabled"] = "enabled" in form
    if admin_view:
        r["login_email"] = form.get("login_email", "").strip().lower() or login_of(old) or r["email"]
        r["allowed"] = allowed_from_form(form, cfg)
    subs = json.loads(json.dumps(old.get("subscriptions") or {}))
    for key, m, feats in visible_modules(cfg, old, False):
        sub = m.form_parse(form, subs.get(key), cfg, prefix(key), feats)
        if sub is None:
            subs.pop(key, None)
        else:
            subs[key] = sub
    r["subscriptions"] = subs
    if admin_view:
        drop_unallowed(r, cfg)  # a feature without permission is not shown, so its subscription goes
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


def with_tab(location, tab):
    """Return the location with the tab to open (only letters, digits and _)."""
    if not tab or not re.fullmatch(r"\w+", tab):
        return location
    return location + ("&" if "?" in location else "?") + "tab=" + tab


def redirect(location, msg=""):
    if msg:
        location += ("&" if "?" in location else "?") + "msg=" + urllib.parse.quote(msg)
    raise Response("303 See Other", "", [("Location", location)])


def require_admin(ident):
    if not ident.admin:
        raise Response("403 Forbidden", "Táto stránka je iba pre admina.")


def view_own(ident, raw, query):
    r = find(raw, email=ident.email)
    note = ""
    if r is None:
        r = {"login_email": ident.email, "email": ident.email, "name": ident.name, "enabled": True,
             "subscriptions": {}}
        note = '<p class="muted">Zatiaľ nemáte odber. Vyplňte formulár a uložte ho.</p>'
    body = note + recipient_form(ident, raw, r, admin_view=False, active=query.get("tab"))
    return page(ident, "Moje nastavenia", body, query.get("msg", ""))


def save_recipient(ident, form, test_only=False):
    with config_lock():
        raw = read_raw()
        cfg = resolved(raw)
        admin_view = ident.admin and form.get("admin_view") == "1"
        rid = form.get("id", "")
        own = find(raw, email=ident.email)
        if admin_view:
            old = find(raw, rid=rid) if rid else None
            if old is None:
                raise Response("404 Not Found", "Používateľ neexistuje.")
        else:
            if rid and (own is None or own.get("id") != rid):
                raise Response("403 Forbidden", "Môžete meniť iba vlastné nastavenia.")
            old = own or {"id": uuid.uuid4().hex[:12], "login_email": ident.email, "email": ident.email}
        r = recipient_from_form(form, old, cfg, admin_view, ident.admin)
        if not admin_view:
            r["login_email"] = ident.email  # the own record keeps the Authelia e-mail, else the next login would not find it
        errors = core.recipient_errors(r, cfg, "Formulár")
        if admin_view:
            errors += allowed_errors(r["allowed"], cfg)
            if not core.valid_email(r["login_email"]):
                errors.append("Formulár: e-mail prihlásenia chýba alebo nie je platný")
        other = email_taken(raw, r["login_email"], r.get("id"))
        if other:
            errors.append(f"E-mail prihlásenia {r['login_email']} už má iný používateľ "
                          f"({other.get('name') or other.get('id')}).")
        if errors:
            title = "Upraviť používateľa" if admin_view else "Moje nastavenia"
            body = recipient_form(ident, raw, r, admin_view, errors=errors)
            raise Response("400 Bad Request", page(ident, title, body, errors=errors))
        back = with_tab(f"/admin/user?id={r['id']}" if admin_view else "/", form.get("tab_page"))
        if test_only:
            send_test_mail(raw, r)
            redirect(back, f"Testovací e-mail odišiel na {r['email']}. Nastavenia sa neuložili.")
        if uses_calendar(r) and not r.get("calendar_token"):
            r["calendar_token"] = new_calendar_token()
        if uses_push(r) and not r.get("push_topic"):
            r["push_topic"] = new_push_topic()
        if old in raw["recipients"]:
            raw["recipients"][raw["recipients"].index(old)] = r
        else:
            raw["recipients"].append(r)
        write_raw(raw)
    log.info("recipient saved by=%s id=%s email=%s", ident.user, r["id"], r["email"])
    sync_invites_later(raw, [old, r])
    redirect(back, "Nastavenia sú uložené.")


def new_calendar_link(ident, form):
    """Replace the calendar token of the own record, or of any recipient in the admin view."""
    with config_lock():
        raw = read_raw()
        admin_view = ident.admin and form.get("admin_view") == "1"
        r = find(raw, rid=form.get("id", "")) if admin_view else find(raw, email=ident.email)
        if r is None or (not admin_view and r.get("id") != form.get("id", "")):
            raise Response("404 Not Found", "Používateľ neexistuje.")
        r["calendar_token"] = new_calendar_token()
        write_raw(raw)
    log.info("calendar link replaced by=%s id=%s", ident.user, r["id"])
    back = with_tab(f"/admin/user?id={r['id']}" if admin_view else "/", "kalendar")
    redirect(back, "Nový odkaz na kalendár je vytvorený. Starý odkaz už nefunguje.")


def push_action(ident, form, test=False):
    """Send the guide mail with the secret topic, or a test notification, for the own record or in the admin view."""
    raw = read_raw()
    admin_view = ident.admin and form.get("admin_view") == "1"
    r = find(raw, rid=form.get("id", "")) if admin_view else find(raw, email=ident.email)
    if r is None or (not admin_view and r.get("id") != form.get("id", "")) or not r.get("push_topic"):
        raise Response("404 Not Found", "Používateľ alebo téma neexistuje.")
    cfg = resolved(raw)
    back = with_tab(f"/admin/user?id={r['id']}" if admin_view else "/", "mobil")
    try:
        if test:
            core.Pusher(cfg).send(r["push_topic"], f"{APP_TITLE}: skúšobná notifikácia",
                                  "Upozornenia do mobilu fungujú.", click=cfg.get("web_url") or "")
        else:
            if not cfg["smtp"].get("host") or not cfg["smtp"].get("from"):
                raise Response("400 Bad Request", "SMTP ešte nie je nastavené. Požiadajte admina.")
            subject, body = push_guide(cfg, r)
            core.Mailer(cfg).send(r["email"], subject, body, html=push_guide_html(cfg, r))
    except Response:
        raise
    except Exception as e:
        log.error("push %s for id=%s failed: %s", "test" if test else "guide", r["id"], e)
        raise Response("502 Bad Gateway", f"Odoslanie zlyhalo: {e}")
    log.info("push %s by=%s id=%s", "test" if test else "guide", ident.user, r["id"])
    redirect(back, "Skúšobná notifikácia odišla." if test else f"Návod odišiel na {r['email']}.")


def test_mail_html(cfg, r, rows):
    """Return the HTML version of the test mail with the dates of the next 14 days."""
    items = "".join(
        '<tr><td style="padding:8px 0;border-bottom:1px solid #e5e7eb;font-size:15px;white-space:nowrap;width:1%;'
        f'vertical-align:top;font-weight:600;">{esc(core.fmt_date(d))}</td>'
        f'<td style="padding:8px 0 8px 14px;border-bottom:1px solid #e5e7eb;font-size:15px;">{esc(label)}'
        f'<br><span style="font-size:13px;color:#6b7280;">{esc(title)}</span></td></tr>'
        for d, title, label, _ in rows)
    dates = (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 14px;">{items}</table>'
             if items else mail_p("Na najbližších 14 dní nemáte žiadny termín.", "color:#6b7280;"))
    name = r.get("name")
    body = (f'<p style="margin:0 0 14px;">Dobrý deň{", " + esc(name) if name else ""},<br>'
            f"e-maily z aplikácie {esc(APP_TITLE)} k vám chodia.</p>"
            + mail_note("<strong>Test prebehol.</strong> Nastavenia sa nezmenili.")
            + '<p style="margin:0 0 6px;font-weight:700;">Termíny na najbližších 14 dní</p>' + dates)
    return mail_html("Testovací e-mail", body, kicker=APP_TITLE, preheader="E-maily z aplikácie k vám chodia.",
                     button=("Otvoriť nastavenia", cfg.get("web_url") or ""),
                     footer=f"Tento e-mail ste si poslali z nastavení aplikácie {APP_TITLE}.")


def send_test_mail(raw, r):
    cfg = resolved(raw)
    if not cfg["smtp"].get("host") or not cfg["smtp"].get("from"):
        raise Response("400 Bad Request", "SMTP ešte nie je nastavené. Požiadajte admina.")
    rows = upcoming_rows(cfg, r, 14)
    lines = [f"  {core.fmt_date(d)}: {title} – {label}" for d, title, label, _ in rows]
    body = (f"Toto je testovací e-mail z aplikácie {APP_TITLE}.\n\n"
            "Termíny na najbližších 14 dní:\n" + ("\n".join(lines) or "  žiadne"))
    try:
        core.Mailer(cfg).send(r["email"], f"{APP_TITLE} – testovací e-mail", body, html=test_mail_html(cfg, r, rows))
    except Exception as e:
        log.error("test mail to %s failed: %s", r["email"], e)
        raise Response("502 Bad Gateway", f"E-mail sa nepodarilo odoslať: {e}")


def view_users(ident, raw, query):
    require_admin(ident)
    cfg = resolved(raw)
    rows = ""
    for r in sorted(raw["recipients"], key=lambda x: login_of(x).casefold()):
        subs = "; ".join(MODULES[k].summary(s) for k, s in r.get("subscriptions", {}).items() if k in MODULES)
        if not has_permissions(r, cfg):
            subs = (subs + " " if subs else "") + "(bez povolení)"
        on = r.get("enabled", True)
        notify = ("" if not r.get("email") or same_email(r["email"], login_of(r))
                  else f'<br><span class="muted">upozornenia: {esc(r.get("email"))}</span>')
        rows += f"""<tr><td data-label="E-mail" class="u-mail">{esc(login_of(r))}{notify}</td>
<td data-label="Meno" class="u-name">{esc(r.get("name", ""))}</td><td data-label="Odber" class="u-subs">{esc(subs)}</td><td data-label="Aktívny" class="{"u-on" if on else "u-off"}">{"áno" if on else "nie"}</td>
<td data-label="" class="act"><div class="row-actions"><a class="btn secondary" href="/admin/user?id={esc(r["id"])}">Upraviť</a>
<form class="inline" method="post" action="/admin/users/delete" data-confirm="Naozaj chcete zmazať používateľa {esc(r.get("name") or r.get("email"))}?" data-detail="{esc(r.get("email"))}" data-ok-label="Zmazať">
{hidden("csrf", csrf_token(ident.user))}{hidden("id", r["id"])}<button type="submit" class="danger">Zmazať</button></form></div></td></tr>"""
    add_open = " open" if not raw["recipients"] else ""  # without users the form is open at once
    body = f"""<details class="add"{add_open}><summary class="btn">+ Pridať používateľa</summary>
<form method="post" action="/admin/users/add">{hidden("csrf", csrf_token(ident.user))}<fieldset><legend>Nový používateľ</legend>
<label>E-mail prihlásenia (rovnaký ako v Authelia)<br><input type="email" name="login_email" required></label>
<label>E-mail na upozornenia (prázdne = e-mail prihlásenia)<br><input type="email" name="email"></label>
<label>Meno<br><input type="text" name="name"></label>
</fieldset>{allowed_html(cfg, {}, "Moduly a funkcionality")}<div class="add-act"><button type="submit">Pridať</button></div></form>
</details>
<div class="table-wrap"><table class="list users"><tr class="head"><th>E-mail</th><th>Meno</th><th>Odber</th><th>Aktívny</th><th></th></tr>
{rows or '<tr><td colspan="5" class="muted">Žiadni používatelia.</td></tr>'}</table></div>"""
    return page(ident, "Používatelia", body, query.get("msg", ""))


def add_user(ident, form):
    require_admin(ident)
    with config_lock():
        raw = read_raw()
        cfg = resolved(raw)
        login = form.get("login_email", "").strip().lower()
        r = {"id": uuid.uuid4().hex[:12], "login_email": login, "email": form.get("email", "").strip().lower() or login,
             "name": form.get("name", "").strip(), "enabled": True, "subscriptions": {},
             "allowed": allowed_from_form(form, cfg)}
        errors = core.recipient_errors(r, cfg, "Nový používateľ") + allowed_errors(r["allowed"], cfg)
        if not core.valid_email(login):
            errors.append("Nový používateľ: e-mail prihlásenia chýba alebo nie je platný")
        elif email_taken(raw, login):
            errors.append(f"E-mail prihlásenia {login} už existuje.")
        if errors:
            raise Response("400 Bad Request", page(ident, "Používatelia", "", errors=errors))
        raw["recipients"].append(r)
        write_raw(raw)
    log.info("recipient added by=%s id=%s email=%s", ident.user, r["id"], r["email"])
    if has_permissions(r, cfg):
        redirect(f"/admin/user?id={r['id']}&tab=odbery", "Používateľ je pridaný. Nastavte mu odber.")
    redirect(f"/admin/user?id={r['id']}&tab=povolenia", "Používateľ je pridaný. Povoľte mu moduly a funkcionality.")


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
    sync_invites_later(raw, [r])
    redirect("/admin/users", f"Používateľ {r.get('email')} je zmazaný.")


def user_label(r):
    """Return the name of a recipient for the user switch: name, login e-mail and a different notification e-mail."""
    other = f"upozornenia {r['email']}" if r.get("email") and not same_email(r["email"], login_of(r)) else ""
    parts = [r.get("name"), login_of(r), other]
    return " · ".join(p for p in parts if p) or r.get("id", "")


def view_user(ident, raw, query):
    require_admin(ident)
    r = find(raw, rid=query.get("id", ""))
    if r is None:
        raise Response("404 Not Found", "Používateľ neexistuje.")
    switch = options([(x["id"], user_label(x)) for x in raw["recipients"]], r["id"])
    body = (f'<form method="get" action="/admin/user"><label>Prepnúť na používateľa<br>'
            f'<select name="id" onchange="this.form.submit()">{switch}</select></label></form>'
            + recipient_form(ident, raw, r, admin_view=True, active=query.get("tab")))
    return page(ident, f"Upraviť používateľa {r.get('email')}", body, query.get("msg", ""))


LOG_ROWS = 40
LOG_CHANNELS = {"email": ("E-mail", "#1d4ed8"), "push": ("Mobil", "#7c3aed"), "invite": ("Pozvánka", "#0f766e"),
                "admin": ("Admin", "#c2410c"), "api": ("API", "#4d7c0f")}


def log_time(v):
    """Return the time of a history record as 3.12.2026 20:05, or the text as it is."""
    try:
        t = dt.datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return v or "–"
    return f"{t.day}.{t.month}.{t.year} {t:%H:%M}"


def view_logs(ident, raw, query):
    """Return the page with the last LOG_ROWS sent or failed notifications, the newest first."""
    require_admin(ident)
    cfg = resolved(raw)
    history = core.load_json_or_empty(cfg["state_file"]).get("history") or []
    names = {x.get("email"): x.get("name") for x in raw["recipients"]}
    rows = ""
    for e in list(reversed(history))[:LOG_ROWS]:
        label, color = LOG_CHANNELS.get(e.get("channel"), (e.get("channel", "?"), ""))
        to = e.get("to", "")
        who = f'{esc(names[to])}<small class="muted">{esc(to)}</small>' if names.get(to) else esc(to)
        state = ('<span class="ok">odoslané</span>' if e.get("ok", True) else
                 f'<span class="bad">zlyhalo</span><small class="muted">{esc(e.get("error", ""))}</small>')
        rows += (f'<tr><td data-label="Čas" class="nw">{esc(log_time(e.get("at", "")))}</td>'
                 f'<td data-label="Spôsob" class="nw">{pill(label, color)}</td>'
                 f'<td data-label="Komu">{who}</td><td data-label="Čo">{esc(e.get("what", ""))}</td>'
                 f'<td data-label="Stav">{state}</td></tr>')
    if not rows:
        body = '<p class="muted">Zatiaľ neodišla žiadna notifikácia.</p>'
    else:
        body = (f'<p class="muted">Posledných {min(len(history), LOG_ROWS)} notifikácií, najnovšia hore. '
                'Testovacie e-maily a skúšobné notifikácie z webu tu nie sú.</p>'
                '<div class="table-wrap"><table class="list"><tr class="head"><th>Čas</th><th>Spôsob</th>'
                f'<th>Komu</th><th>Čo</th><th>Stav</th></tr>{rows}</table></div>')
    return page(ident, "Logy", body, query.get("msg", ""))


def fmt_ts(v):
    return v.replace("T", " ")[:16] if v else "–"


def view_settings(ident, raw, query, errors=(), form=None):
    require_admin(ident)
    cfg = resolved(raw)
    smtp = raw.get("smtp", {})
    has_pw = bool(cfg["smtp"].get("password_file")) and os.path.exists(cfg["smtp"]["password_file"])
    has_ntfy_token = os.path.exists(cfg["ntfy"]["token_file"])
    has_api_token = bool(api_token())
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
    general = f"""<fieldset><legend>Admin</legend>
<label>E-mail admina (chyby, zmeny v zdrojoch)<br><input type="email" name="admin_email" required value="{val("admin_email", raw.get("admin_email", ""))}"></label>
<label>Adresa Web UI (odkaz na nastavenia odberu v e-mailoch, prázdne = bez odkazu)<br><input type="url" name="web_url" value="{val("web_url", raw.get("web_url", ""))}" placeholder="https://client-notify.example.com/"></label>
</fieldset>"""
    smtp_html = f"""<fieldset><legend>SMTP</legend>
<label>Server<br><input type="text" name="smtp_host" value="{val("smtp_host", smtp.get("host", ""))}"></label>
<label>Port<br><input type="number" name="smtp_port" value="{val("smtp_port", smtp.get("port", 587))}"></label>
<label>Šifrovanie<br><select name="smtp_security">{options(sec, f.get("smtp_security", smtp.get("security", "starttls")))}</select></label>
<label>Používateľ (prázdne = bez prihlásenia)<br><input type="text" name="smtp_username" value="{val("smtp_username", smtp.get("username", ""))}"></label>
<label>Heslo {"(uložené, prázdne pole = nemeniť)" if has_pw else "(nie je uložené)"}<br><input type="password" name="smtp_password" autocomplete="new-password"></label>
{checkbox("smtp_password_clear", "Zmazať uložené heslo", False)}
<label>Odosielateľ (From)<br><input type="text" name="smtp_from" value="{val("smtp_from", smtp.get("from", ""))}" placeholder="Upozornenia &lt;upozornenia@example.com&gt;"></label>
</fieldset>"""
    ntfy_html = f"""<fieldset><legend>Mobil (ntfy)</legend>
<label>Server ntfy (predvolený {core.NTFY_SERVER})<br><input type="url" name="ntfy_server" value="{val("ntfy_server", (raw.get("ntfy") or {}).get("server") or core.NTFY_SERVER)}"></label>
<label>Prístupový token {"(uložený, prázdne pole = nemeniť)" if has_ntfy_token else "(nie je uložený, verejný server ho nepotrebuje)"}<br><input type="password" name="ntfy_token" autocomplete="off"></label>
{checkbox("ntfy_token_clear", "Zmazať token", False)}
<p class="muted">Server ntfy.sh je verejný: vidí text upozornení. Téma každého používateľa je tajná a náhodná.</p>
</fieldset>"""
    api_html = f"""<fieldset><legend>API</legend>
<p class="muted">API mení údaje modulov bez prihlásenia cez Authelia, napríklad náhradné termíny odpadu
(<code>/api/odpad/overrides</code>). Bez tokenu je API vypnuté. Každá požiadavka posiela hlavičku
<code>Authorization: Bearer &lt;token&gt;</code>. Token vytvorte napríklad príkazom <code>openssl rand -hex 32</code>.</p>
<label>Token API {"(uložený, prázdne pole = nemeniť)" if has_api_token else "(nie je uložený, API je vypnuté)"}<br><input type="password" name="api_token" autocomplete="off" minlength="{API_TOKEN_MIN}"></label>
{checkbox("api_token_clear", "Zmazať token a vypnúť API", False)}
</fieldset>"""
    items = [("stav", "Stav", f'<div class="table-wrap"><table class="kv">{status_html}</table></div>', ""),
             ("vseobecne", "Všeobecné", general, ""), ("smtp", "SMTP", smtp_html, "ok" if smtp.get("host") else "off"),
             ("moduly", "Moduly", modules, ""), ("mobil", "Mobil", ntfy_html, ""),
             ("api", "API", api_html, "ok" if has_api_token else "off")]
    active = f.get("tab_settings") or query.get("tab")
    body = f"""<form method="post" action="/admin/settings" data-guard>{hidden("csrf", csrf_token(ident.user))}
{tabs("settings", items, active)}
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
        ntfy_server = (form.get("ntfy_server", "").strip() or core.NTFY_SERVER).rstrip("/")
        if not ntfy_server.startswith(("http://", "https://")):
            errors.append("Server ntfy musí začínať http:// alebo https://.")
        new_api_token = form.get("api_token", "").strip()
        if new_api_token and (len(new_api_token) < API_TOKEN_MIN or not re.fullmatch(r"[\x21-\x7e]+", new_api_token)):
            errors.append(f"Token API musí mať aspoň {API_TOKEN_MIN} znakov bez medzier a diakritiky.")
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
        ntfy = raw.setdefault("ntfy", {})
        ntfy["server"] = ntfy_server
        ntfy.setdefault("token_file", "ntfy_token")
        token_path = resolved(raw)["ntfy"]["token_file"]
        if form.get("ntfy_token"):
            write_secret_file(token_path, form["ntfy_token"])
        elif "ntfy_token_clear" in form and os.path.exists(token_path):
            os.remove(token_path)
        if new_api_token:
            write_secret_file(API_TOKEN_FILE, new_api_token)
        elif "api_token_clear" in form and os.path.exists(API_TOKEN_FILE):
            os.remove(API_TOKEN_FILE)
        write_raw(raw)
    log.info("settings saved by=%s", ident.user)
    sync_invites_later(raw, raw["recipients"])
    redirect(with_tab("/admin/settings", form.get("tab_settings")), "Nastavenia sú uložené.")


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
    redirect(with_tab("/admin/settings", form.get("tab_settings")), f"Testovací e-mail odišiel na {raw['admin_email']}.")


# ------------------------------------------------------------------- API ---

API_PREFIX = "/api/"
API_TOKEN_FILE = os.path.join(DATA_DIR, "api_token")
API_TOKEN_MIN = 32


def api_token():
    """Return the API token from data/api_token, or "" when the API is off."""
    try:
        with open(API_TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def client_ip(environ):
    """Return the client address that Traefik sends, else the address of the connection."""
    fwd = environ.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip()
    return environ.get("HTTP_X_REAL_IP") or fwd or environ.get("REMOTE_ADDR", "")


def json_response(status, obj, headers=None):
    return Response(status, json.dumps(obj, ensure_ascii=False), headers, "application/json; charset=utf-8")


def record_api_change(raw, what):
    """Write one API change to the history of state.json (admin Logs). The lock of the hourly run protects it."""
    cfg = resolved(raw)
    with core.Lock(cfg["state_file"] + ".lock", wait=True):
        state = core.load_json_or_empty(cfg["state_file"])
        core.record(state.setdefault("history", []), dt.datetime.now(ZoneInfo(cfg.get("timezone", "Europe/Bratislava"))),
                    "api", "API", what)
        core.trim_history(state)
        core.save_json(cfg["state_file"], state)


def api_request(environ, path, method):
    """Handle /api/<module>/...: the token in the Authorization header replaces the Authelia login.

    - Without data/api_token the API is off and every request gets 404.
    - A wrong or missing token gets 401. The token never goes to the log.
    - A change saves config.json, writes a record to the admin Logs and syncs the invitations.
    """
    token = api_token()
    if not token:
        raise json_response("404 Not Found", {"error": "API je vypnuté."})
    auth = environ.get("HTTP_AUTHORIZATION", "")
    given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not given or not hmac.compare_digest(given.encode(), token.encode()):
        log.warning("api: bad token from %s for %s %s", client_ip(environ), method, path)
        raise json_response("401 Unauthorized", {"error": "Chýba platný token (Authorization: Bearer)."},
                            [("WWW-Authenticate", 'Bearer realm="client-notify"')])
    parts = [x for x in path[len(API_PREFIX):].split("/") if x]
    m = MODULES.get(parts[0]) if parts else None
    if m is None:
        raise json_response("404 Not Found", {"error": "Neznámy modul.", "modules": sorted(MODULES)})
    body = None
    if method in ("POST", "PUT", "PATCH"):
        size = int(environ.get("CONTENT_LENGTH") or 0)
        if size > 100_000:
            raise json_response("413 Payload Too Large", {"error": "Telo požiadavky je príliš veľké."})
        try:
            body = json.loads(environ["wsgi.input"].read(size).decode("utf-8") or "null")
        except (ValueError, UnicodeDecodeError) as e:
            raise json_response("400 Bad Request", {"error": f"Neplatný JSON: {e}"})
    try:
        with config_lock():
            raw = read_raw()
            settings = raw.setdefault("modules", {}).setdefault(m.key, m.default_settings())
            status, obj, changed = m.api(method, parts[1:], body, settings)
            if changed:
                write_raw(raw)
    except core.ApiError as e:
        raise json_response(e.status, {"error": str(e)})
    if changed:
        what = f"{method} {path}" + (f" {json.dumps(body, ensure_ascii=False)}" if body is not None else "")
        log.info("api change from %s: %s", client_ip(environ), what)
        run_later(record_api_change, raw, what[:300])
        sync_invites_later(raw, raw["recipients"])
    raise json_response(status, obj)


GET_ROUTES = {"/": view_own, "/admin/users": view_users, "/admin/user": view_user,
              "/admin/settings": view_settings, "/admin/logs": view_logs}
POST_ROUTES = {"/save": lambda i, f: save_recipient(i, f),
               "/test-mail": lambda i, f: save_recipient(i, f, test_only=True),
               "/admin/users/add": add_user, "/admin/users/delete": delete_user,
               "/admin/settings": save_settings, "/admin/test-mail": admin_test_mail,
               "/calendar/new": new_calendar_link,
               "/push/guide": push_action, "/push/test": lambda i, f: push_action(i, f, test=True)}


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
        if path.startswith(API_PREFIX):  # no login: the API token replaces Authelia
            api_request(environ, path, method)
        if path.startswith(CAL_PREFIX):  # no login: calendar applications cannot use Authelia
            token = path[len(CAL_PREFIX):]
            if method != "GET" or not token.endswith(".ics"):
                raise Response("404 Not Found", "Kalendár neexistuje.")
            raise Response("200 OK", calendar_feed(read_raw(), token[:-4]), ctype="text/calendar; charset=utf-8")
        if not ident.user:
            raise Response("401 Unauthorized", "Chýba prihlásenie cez Authelia (hlavička Remote-User).")
        if not ident.email:  # the own record is paired by the e-mail
            raise Response("401 Unauthorized", "Chýba e-mail z prihlásenia cez Authelia (hlavička Remote-Email).")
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
    if resp.ctype is None and not body.lstrip().startswith("<!doctype") and resp.status[:1] in "45":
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
