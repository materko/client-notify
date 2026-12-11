"""
- This file holds the parts that all notification modules share.
- It loads and validates the config, keeps the state file and holds the run lock.
- It sends e-mail over SMTP, mobile notifications over ntfy and the heartbeat to Uptime Kuma.
- It computes when a reminder is due from the reminder rows of a subscription.
- Module is the base class of a notification module.
"""

import datetime as dt
import hashlib
import json
import logging
import logging.handlers
import os
import re
import smtplib
import sys
import tempfile
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

try:
    import fcntl
except ImportError:  # Windows: no lock, local tests only
    fcntl = None

log = logging.getLogger("notifier")

APP_NAME = "client-notify"
USER_AGENT = f"{APP_NAME}/2.0 (+e-mail reminders)"
EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
WEEKDAYS = ["pondelok", "utorok", "streda", "štvrtok", "piatok", "sobota", "nedeľa"]


# ----------------------------------------------------------------- texts ---

def fmt_date(d):
    return f"{WEEKDAYS[d.weekday()]} {d.day}.{d.month}.{d.year}"


def when_words(d, today):
    n = (d - today).days
    return {0: "dnes", 1: "zajtra", 2: "pozajtra"}.get(n, f"o {n} dní")


def valid_email(v):
    return bool(EMAIL_RE.fullmatch(v or ""))


# ----------------------------------------------------------------- files ---

def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_json_or_empty(path):
    return load_json(path) if os.path.exists(path) else {}


def save_json(path, data):
    """Write the file atomically."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".tmp-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def resolve(base_dir, path):
    if not path:
        return path
    return path if os.path.isabs(path) else os.path.join(base_dir, path)


class Lock:
    """Exclusive file lock. wait=False ends the run when another run holds the lock."""

    def __init__(self, path, wait=False):
        self.path, self.wait, self.f = path, wait, None

    def __enter__(self):
        if fcntl is None:
            return self
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        self.f = open(self.path, "w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | (0 if self.wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise SystemExit("Another run holds the lock " + self.path)
        return self

    def __exit__(self, *exc):
        if self.f:
            self.f.close()


# ---------------------------------------------------------------- config ---

def default_config():
    from .modules import MODULES
    return {
        "timezone": "Europe/Bratislava",
        "admin_email": "",
        "web_url": "",
        "smtp": {"host": "", "port": 587, "security": "starttls", "username": "",
                 "password_file": "smtp_password", "from": ""},
        "kuma": {"push_url": ""},
        "ntfy": {"server": NTFY_SERVER, "token_file": "ntfy_token"},
        "logging": {"level": "INFO", "syslog": False},
        "modules": {k: m.default_settings() for k, m in MODULES.items()},
        "recipients": [],
    }


def load_config(path):
    return resolve_config(load_json(path), os.path.dirname(os.path.abspath(path)))


def migrate(raw):
    """Change an older raw config to the current format in place. Return raw."""
    from .modules import MODULES
    for m in MODULES.values():
        m.migrate(raw)
    return raw


def allowed_features(r, key, module, settings, admin=False):
    """Return the feature keys of a module that a recipient may use, or None for a module without features.

    - An admin may use every enabled feature.
    - Other users may use the enabled features in recipients[].allowed.<module>.
    """
    feats = module.features(settings)
    if not feats:
        return None
    enabled = [k for k, _, on in feats if on]
    if admin:
        return enabled
    granted = set(((r.get("allowed") or {}).get(key)) or [])
    return [k for k in enabled if k in granted]


def module_allowed(r, key, module, settings):
    """Return True when the admin allows the module to the recipient.

    - A module with features is allowed with at least one allowed feature.
    - A module without features is allowed when recipients[].allowed has its key.
    """
    allowed = r.get("allowed") or {}
    if module.features(settings):
        return bool(allowed.get(key))
    return key in allowed


def resolve_config(raw, base):
    """Return a migrated copy of the config with absolute paths and the settings of every module."""
    from .modules import MODULES
    cfg = migrate(json.loads(json.dumps(raw)))
    cfg["_base_dir"] = base
    cfg["state_file"] = resolve(base, cfg.get("state_file", "state.json"))
    smtp = cfg.setdefault("smtp", {})
    smtp["password_file"] = resolve(base, smtp.get("password_file", ""))
    log_cfg = cfg.setdefault("logging", {})
    log_cfg["file"] = resolve(base, log_cfg.get("file", ""))
    ntfy = cfg.setdefault("ntfy", {})
    ntfy["server"] = (ntfy.get("server") or NTFY_SERVER).rstrip("/")
    ntfy["token_file"] = resolve(base, ntfy.get("token_file", "ntfy_token"))
    mods = cfg.setdefault("modules", {})
    for key, m in MODULES.items():
        mcfg = mods.setdefault(key, m.default_settings())
        m.resolve_settings(mcfg, os.path.dirname(cfg["state_file"]))
    for r in cfg.setdefault("recipients", []):
        r.setdefault("subscriptions", {})
    return cfg


CHANNELS = {"email": "E-mail", "push": "Mobil (ntfy)", "invite": "Pozvánka do kalendára (e-mail)",
            "calendar": "Kalendár (odkaz)"}
NTFY_SERVER = "https://ntfy.sh"
DEFAULT_CHANNELS = ["email"]


def channels_of(sub):
    """Return the channels of a subscription (channels, default e-mail only)."""
    ch = sub.get("channels") if isinstance(sub, dict) else None
    return list(ch) if isinstance(ch, list) else list(DEFAULT_CHANNELS)


def check_channels(who, sub, errors):
    """Check the channels of a subscription: a list with at least one known channel."""
    ch = sub.get("channels") if isinstance(sub, dict) else None
    if ch is None:
        return
    if not isinstance(ch, list) or not ch:
        errors.append(f"{who}: vyberte aspoň jeden spôsob upozornenia (e-mail alebo kalendár)")
        return
    for c in ch:
        if c not in CHANNELS:
            errors.append(f"{who}: neznámy spôsob upozornenia '{c}' (povolené: {sorted(CHANNELS)})")


def check_reminders(who, rems, errors):
    """Check reminder rows of the form {"days_before": n, "at": "HH:MM"}."""
    if not rems:
        errors.append(f"{who}: chýba aspoň jedna pripomienka")
    for rem in rems or []:
        try:
            int(rem["days_before"])
            dt.time.fromisoformat(rem.get("at", "18:00"))
        except (KeyError, ValueError, TypeError):
            errors.append(f"{who}: neplatná pripomienka {rem}")


def recipient_errors(r, cfg, who=None):
    """Return a list of errors for one recipient and all of its subscriptions."""
    from .modules import MODULES
    errors = []
    who = who or r.get("email") or "recipient"
    if not valid_email(r.get("email")):
        errors.append(f"{who}: e-mail chýba alebo nie je platný")
    for key, sub in (r.get("subscriptions") or {}).items():
        if key not in MODULES:
            errors.append(f"{who}: neznámy modul '{key}' (povolené: {sorted(MODULES)})")
            continue
        errors += MODULES[key].subscription_errors(sub, cfg["modules"][key], f"{who} ({key})")
    return errors


def validate(cfg):
    errors = []
    if not cfg.get("admin_email"):
        errors.append("admin_email is missing")
    for i, r in enumerate(cfg.get("recipients", [])):
        errors += recipient_errors(r, cfg, r.get("email") or f"recipients[{i}]")
    if errors:
        raise SystemExit("Config error:\n  " + "\n  ".join(errors))


def setup_logging(cfg):
    log_cfg = cfg.get("logging", {})
    log.setLevel(getattr(logging, str(log_cfg.get("level", "INFO")).upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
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
        sh.ident = f"{APP_NAME}: "
        sh.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
        log.addHandler(sh)


def subscribers(cfg, key):
    """Return [(recipient, subscription)] for the enabled recipients of one module."""
    from .modules import MODULES
    m, settings = MODULES.get(key), cfg["modules"].get(key, {})
    featureless = m is not None and not m.features(settings)  # a module with features checks them itself
    return [(r, r["subscriptions"][key]) for r in cfg.get("recipients", [])
            if r.get("enabled", True) is not False and key in (r.get("subscriptions") or {})
            and not (featureless and key not in (r.get("allowed") or {}))]


def recipient_key(r):
    return r.get("id") or r["email"]


# ------------------------------------------------------------- schedules ---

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


def sorted_reminders(rems):
    return sorted(rems, key=lambda x: (-int(x["days_before"]), dt.time.fromisoformat(x.get("at", "18:00"))))


def last_reminder_before(d, rems, moment):
    """Return the index of the last reminder row for the event date d that is due at moment, or None.

    - rems must come from sorted_reminders().
    """
    due_idx = None
    for idx, rem in enumerate(rems):
        at = dt.time.fromisoformat(rem.get("at", "18:00"))
        notify_at = dt.datetime.combine(d - dt.timedelta(days=int(rem["days_before"])), at,
                                        tzinfo=moment.tzinfo)
        if notify_at <= moment:
            due_idx = idx
    return due_idx


def due_reminder(d, rems, now, deadline):
    """Return the index of the last reminder row that is due now for the event date d, or None.

    - rems must come from sorted_reminders().
    - A reminder is sent at any time before deadline, e.g. after a failed SMTP attempt.
    - At deadline and later the reminder is not sent.
    """
    if now >= deadline:
        return None
    return last_reminder_before(d, rems, now)


# ------------------------------------------------------------------ http ---

def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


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


# ------------------------------------------------------------------ mail ---

class Mailer:
    def __init__(self, cfg, dry_run=False):
        self.cfg = cfg["smtp"]
        self.dry_run = dry_run

    def _password(self):
        if os.environ.get("NOTIFIER_SMTP_PASSWORD"):
            return os.environ["NOTIFIER_SMTP_PASSWORD"]
        if self.cfg.get("password_file"):
            with open(self.cfg["password_file"], encoding="utf-8") as f:
                return f.read().strip()
        return self.cfg.get("password", "")

    def send(self, to, subject, body, html=None, calendar=None):
        """Send a text mail.

        - With html the mail is multipart/alternative: text first, then HTML.
        - calendar = (method, ics text) adds a text/calendar part: an invitation (REQUEST) or a cancel (CANCEL).
        """
        msg = EmailMessage()
        msg["From"] = self.cfg["from"]
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)  # RFC 5322 needs Date; without it Gmail rates the mail as spam
        msg["Message-ID"] = make_msgid(domain=self.cfg["from"].split("@")[-1].strip(">"))
        msg.set_content(body)
        if html:
            msg.add_alternative(html, subtype="html")
        if calendar:
            msg.add_alternative(calendar[1], subtype="calendar", params={"method": calendar[0]})
        if self.dry_run:
            extra = f"\n[HTML časť: {len(html)} znakov]" if html else ""
            extra += f"\n[Kalendár: {calendar[0]}]" if calendar else ""
            print(f"----- DRY RUN mail to {to}\nSubject: {subject}\n\n{body}{extra}\n-----")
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


class Pusher:
    """Send a notification to the mobile app ntfy: a JSON message to the topic of the recipient.

    - The topic is a secret of the recipient (recipients[].push_topic), whoever knows it gets the messages.
    - A server with access control needs a token in the token file.
    """

    def __init__(self, cfg, dry_run=False):
        self.cfg = cfg.get("ntfy") or {}
        self.dry_run = dry_run

    def server(self):
        return (self.cfg.get("server") or NTFY_SERVER).rstrip("/")

    def _token(self):
        path = self.cfg.get("token_file")
        if path and os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return f.read().strip()
        return ""

    def send(self, topic, title, message, click="", tags=()):
        data = {"topic": topic, "title": title, "message": message, "tags": list(tags)}
        if click:
            data["click"] = click
        if self.dry_run:
            print(f"----- DRY RUN push to {topic[:6]}***\nTitle: {title}\n\n{message}\n-----")
            return
        headers = {"User-Agent": USER_AGENT, "Content-Type": "application/json"}
        token = self._token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.server(), data=json.dumps(data).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
        log.info("push sent to=%s*** title=%r", topic[:6], title)


HISTORY_MAX = 200  # state.json keeps this many records of sent notifications


def record(history, now, channel, to, what, ok=True, error=""):
    """Append one sent or failed notification to the history list of state.json (None = no history)."""
    if history is None:
        return
    entry = {"at": now.isoformat(timespec="seconds"), "channel": channel, "to": to, "what": what, "ok": ok}
    if error:
        entry["error"] = f"{type(error).__name__}: {error}"[:300] if isinstance(error, Exception) else str(error)[:300]
    history.append(entry)


def trim_history(state):
    """Keep only the last HISTORY_MAX records of the history in state.json."""
    h = state.get("history")
    if isinstance(h, list) and len(h) > HISTORY_MAX:
        state["history"] = h[-HISTORY_MAX:]


def recipient_calendar_events(cfg, r, now, channel):
    """Return the calendar events of every allowed subscription of one recipient with the channel.

    - A disabled recipient has no events.
    - The uid gets a part from the recipient key, so it is unique in every calendar.
    """
    from .modules import MODULES
    if r.get("enabled", True) is False:
        return []
    uid_base = hashlib.sha256(recipient_key(r).encode()).hexdigest()[:12]
    events = []
    for key, sub in (r.get("subscriptions") or {}).items():
        if key not in MODULES or cfg["modules"][key].get("enabled", True) is False:
            continue
        m = MODULES[key]
        feats = allowed_features(r, key, m, cfg["modules"][key])  # only allowed features
        if (feats is not None and not feats) or not module_allowed(r, key, m, cfg["modules"][key]):
            continue
        for ev in m.calendar_events(cfg, sub, now, feats, channel):
            events.append(dict(ev, uid=f"{ev['uid']}-{uid_base}@{APP_NAME}"))
    return events


# ---------------------------------------------------------------- module ---

class RunContext:
    """What a module gets for one run."""

    def __init__(self, cfg, key, state, mailer, now, force, dry_run, history=None):
        self.cfg = cfg
        self.history = [] if history is None else history  # the history list of state.json
        self.key = key
        self.settings = cfg["modules"][key]
        self.state = state  # the module part of state.json, the module changes it in place
        self.mailer = mailer
        self.pusher = Pusher(cfg, dry_run)
        self.now = now
        self.today = now.date()
        self.force = force  # set of words from --force <module>.<word>
        self.dry_run = dry_run
        self.admin_email = cfg["admin_email"]
        self.web_url = (cfg.get("web_url") or "").strip()  # link to the Web UI in the mails, may be empty
        self.subscribers = subscribers(cfg, key)

    def admin_mail(self, subject, body):
        try:
            self.mailer.send(self.admin_email, f"[{APP_NAME}] {subject}", body)
        except Exception as e:
            record(self.history, self.now, "admin", self.admin_email, subject, False, e)
            raise
        record(self.history, self.now, "admin", self.admin_email, subject)


class ApiError(Exception):
    """An API request of a module failed. status is the HTTP status line, for example "400 Bad Request"."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Module:
    """Base class of a notification module. A module overrides the methods it needs.

    - key is the name in the config (modules.<key>, recipients[].subscriptions.<key>).
    - title is the name of the module in the web UI and in the admin mails.
    """

    key = ""
    title = ""
    force_words = ()  # words for --force <key>.<word>, for example "page"

    # config
    def default_settings(self):
        return {"enabled": True}

    def resolve_settings(self, settings, data_dir):
        """Make paths in the module settings absolute. data_dir is the directory of state.json."""

    def migrate(self, raw):
        """Change an older raw config (settings and subscriptions of this module) to the current format."""

    def features(self, settings):
        """Return [(key, title, enabled)] of the features an admin can allow per user.

        - An empty list means the module has no features: every user can use the whole module.
        """
        return []

    def subscription_errors(self, sub, settings, who):
        return []

    # run
    def run(self, ctx):
        """Do the work of one run. Return (ok, [short notes]). ok=False shows "down" in Kuma."""
        return True, []

    def upcoming(self, cfg, sub, today, days, features=None):
        """Return [(date, label, source)] with the next events of one subscription.

        - features is None for a module without features, else the list of allowed feature keys.
        """
        return []

    def calendar_events(self, cfg, sub, now, features=None, channel="calendar"):
        """Return the calendar events of one subscription with the channel (calendar = ICS link, invite = e-mail).

        - Each event is a dict: uid, start (aware datetime), minutes, summary, description, url.
        - uid is unique inside the subscription and stays the same when only the time changes.
        """
        return []

    def upcoming_detail(self, cfg, sub, today, days, features=None):
        """Return the next events as dicts for the colour table of the web UI.

        - Keys: date, place, place_color, what, color (colour of the dot), source.
        - The default takes upcoming() without place and colours.
        """
        return [{"date": d, "place": "", "place_color": "", "what": label, "color": "", "source": src}
                for d, label, src in self.upcoming(cfg, sub, today, days, features)]

    # web UI
    def summary(self, sub):
        """Return a short text for the list of users."""
        return self.title

    def form_html(self, cfg, sub, prefix, features=None):
        """Return the HTML inputs of a subscription. Every input name starts with prefix."""
        return ""

    def form_parse(self, form, old_sub, cfg, prefix, features=None):
        """Return the subscription from the form, or None when the user does not subscribe.

        - The subscription of a feature outside features stays as it is in old_sub.
        """
        return None

    def settings_html(self, settings, form, prefix):
        """Return the HTML inputs of the admin settings of the module."""
        return ""

    def settings_parse(self, form, settings, prefix, errors):
        """Update settings from the form. Append error texts to errors."""

    def status_rows(self, cfg, state):
        """Return [(label, text)] for the status table on the admin page."""
        return []

    # API
    def api(self, method, parts, body, settings):
        """Handle a request to /api/<key>/<parts>. Return (status, JSON object, changed).

        - body is the parsed JSON body or None. settings are the raw module settings.
        - changed=True makes the web UI save the config. An error raises ApiError.
        """
        raise ApiError("404 Not Found", "Modul nemá API.")
