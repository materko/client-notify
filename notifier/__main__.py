"""
- This file is the hourly run: python -m notifier.
- Cron or a systemd timer starts the run once per hour.
- The run calls every enabled module and sends one heartbeat to Uptime Kuma.
- state.json keeps the state of each module under modules.<key>.
- After the modules the run syncs the calendar invitations (channel "invite", state.json invites).
"""

import argparse
import datetime as dt
import os
import sys
import time
from zoneinfo import ZoneInfo

from . import core, invites
from .core import log
from .modules import MODULES


def run(cfg, args):
    tz = ZoneInfo(cfg.get("timezone", "Europe/Bratislava"))
    now = dt.datetime.fromisoformat(args.now).replace(tzinfo=tz) if args.now else dt.datetime.now(tz)
    mailer = core.Mailer(cfg, dry_run=args.dry_run)
    start = time.monotonic()
    force = {}
    for f in args.force or []:
        key, _, word = f.partition(".")
        force.setdefault(key, set()).add(word)
    ok, notes = True, []

    with core.Lock(cfg["state_file"] + ".lock"):
        state = core.load_json_or_empty(cfg["state_file"])

        if args.test_mail:
            mailer.send(cfg["admin_email"], f"[{core.APP_NAME}] Testovací e-mail",
                        "SMTP konfigurácia funguje.")
            return 0

        for key, m in MODULES.items():
            if args.module and key not in args.module:
                continue
            if cfg["modules"][key].get("enabled", True) is False:
                notes.append(f"{key}: off")
                continue
            mstate = state.setdefault("modules", {}).setdefault(key, {})
            ctx = core.RunContext(cfg, key, mstate, mailer, now, force.get(key, set()), args.dry_run,
                                  history=state.setdefault("history", []))
            try:
                mok, mnotes = m.run(ctx)
            except Exception as e:
                log.exception("module %s failed", key)
                mok, mnotes = False, [f"error: {e}"]
            ok = ok and mok
            notes.append(f"{key}: " + ", ".join(mnotes))

        if not args.module:  # a run of one module leaves the invitations as they are
            try:
                iok, inotes = invites.sync(cfg, state, mailer, now)
            except Exception as e:
                log.exception("invites failed")
                iok, inotes = False, [f"error: {e}"]
            ok = ok and iok
            notes.append("invites: " + ", ".join(inotes))

        core.trim_history(state)
        state["last_run"] = now.isoformat(timespec="seconds")
        if not args.dry_run:
            core.save_json(cfg["state_file"], state)

    msg = ("OK: " if ok else "ERROR: ") + "; ".join(notes)
    log.info("run finished: %s", msg)
    if not args.dry_run:
        core.kuma_push(cfg, ok, msg, (time.monotonic() - start) * 1000)
    return 0 if ok else 1


def list_dates(cfg, email, days):
    today = dt.date.today()
    for r in cfg.get("recipients", []):
        if r["email"] != email:
            continue
        for key, sub in r.get("subscriptions", {}).items():
            for d, label, src in MODULES[key].upcoming(cfg, sub, today, days):
                print(f"{d.isoformat()}  {core.WEEKDAYS[d.weekday()]:9}  {key:8} [{src:7}]  {label}")
        return 0
    print(f"No recipient {email} in config", file=sys.stderr)
    return 1


def main():
    words = ", ".join(f"{k}.{w}" for k, m in MODULES.items() for w in m.force_words)
    p = argparse.ArgumentParser(prog="python -m notifier", description="E-mail notifications")
    p.add_argument("-c", "--config", default=os.environ.get("NOTIFIER_CONFIG", "config.json"))
    p.add_argument("--dry-run", action="store_true", help="print mails, send nothing, keep state")
    p.add_argument("--now", help="simulate this local time, e.g. 2026-12-10T18:05")
    p.add_argument("--module", action="append", choices=sorted(MODULES), help="run only this module")
    p.add_argument("--force", action="append", metavar="MODULE.WORD",
                   help=f"do a periodic task now ({words})")
    p.add_argument("--test-mail", action="store_true", help="send a test mail to the admin")
    p.add_argument("--list", metavar="EMAIL", help="print the next events of a recipient")
    p.add_argument("--days", type=int, default=60, help="days for --list (default 60)")
    args = p.parse_args()

    if not os.path.exists(args.config):
        print(f"Config {args.config} does not exist. Open the web UI and save the settings.",
              file=sys.stderr)
        return 2
    cfg = core.load_config(args.config)
    core.validate(cfg)
    if args.list:
        return list_dates(cfg, args.list, args.days)
    core.setup_logging(cfg)
    try:
        return run(cfg, args)
    except SystemExit:
        raise
    except Exception as e:
        log.exception("run failed")
        if not args.dry_run:
            core.kuma_push(cfg, False, f"ERROR: {e}", 0)
        return 1


if __name__ == "__main__":
    sys.exit(main())
