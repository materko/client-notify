"""
- This file sends calendar invitations by e-mail for the subscriptions with the channel "invite".
- Each hourly run compares the events of the next INVITE_DAYS days with the invitations in state.json.
- A new event gets an invitation (REQUEST), a changed event an update (REQUEST, higher SEQUENCE).
- An event that is no longer in the schedule gets a cancel (CANCEL), so the calendar deletes it.
- A recipient without the channel, without the permission, disabled or deleted gets a cancel for every future event.
- A failed mail changes nothing in the state, so the next run tries it again.
- The web UI calls sync_now in the background after a change, so a cancel does not wait for the hourly run.
"""

import datetime as dt
import hashlib
from email.utils import parseaddr

from . import core, ics
from .core import fmt_date, log

INVITE_DAYS = 60
KEEP_PAST_DAYS = 2  # records of past events stay this long, then the state forgets them


def event_hash(ev):
    """Return a fingerprint of what the calendar shows: time, length, title, text and link."""
    parts = [ev["start"].isoformat(), str(ev.get("minutes", 1)), ev["summary"], ev.get("description", ""),
             ev.get("url", "")]
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


def wanted_events(cfg, r, now):
    """Return {uid: event} of the invite channel of one recipient that start in the next INVITE_DAYS days."""
    last = now + dt.timedelta(days=INVITE_DAYS)
    return {e["uid"]: e for e in core.recipient_calendar_events(cfg, r, now, "invite") if now < e["start"] <= last}


def message(method, ev, update):
    """Return the subject and the text of an invitation mail."""
    at = ev["start"]
    when = f"{fmt_date(at.date())} o {at.strftime('%H:%M')}"
    if method == "CANCEL":
        return (f"Zrušené: {ev['summary']} ({when})",
                f"Dobrý deň,\n\ntáto udalosť už neplatí a kalendár ju zmaže:\n\n{ev['summary']}\n{when}\n")
    word = "Zmena" if update else "Do kalendára"
    lines = ["Dobrý deň,", "", "udalosť pre váš kalendár:" if not update else "udalosť vo vašom kalendári sa zmenila:",
             "", ev["summary"], when, ""]
    if ev.get("description"):
        lines += [ev["description"], ""]
    lines.append("Kalendár pridá udalosť z pozvánky. Odpovedať na pozvánku netreba.")
    return f"{word}: {ev['summary']} ({when})", "\n".join(lines)


def send(mailer, method, ev, to, seq, organizer, update, now, history=None):
    """Send one invitation or cancel. Write it to the history, also when it fails."""
    subject, body = message(method, ev, update)
    text = ics.invite(method, ev, organizer, to, seq, now, core.APP_NAME)
    try:
        mailer.send(to, subject, body, calendar=(method, text))
    except Exception as e:
        core.record(history, now, "invite", to, subject, False, e)
        raise
    core.record(history, now, "invite", to, subject)


def cancel_future(mailer, rec, organizer, now, only=None, history=None):
    """Send a cancel for every future sent event of one record. Return (count, ok)."""
    count, ok = 0, True
    for uid, old in sorted(rec["events"].items()):
        if old["status"] != "sent" or (only is not None and uid not in only):
            continue
        start = dt.datetime.fromisoformat(old["start"])
        if start <= now:
            continue
        ev = {"uid": uid, "start": start, "minutes": old.get("minutes", 1), "summary": old["summary"]}
        try:
            send(mailer, "CANCEL", ev, rec["email"], old["seq"] + 1, organizer, False, now, history)
        except Exception as e:  # the next run tries again
            ok = False
            log.error("invite cancel to %s failed: %s", rec["email"], e)
            continue
        old.update(seq=old["seq"] + 1, status="cancelled")
        count += 1
    return count, ok


def sync(cfg, state, mailer, now, only=None):
    """Bring the invitations of every recipient in line with the schedule. Return (ok, [notes]).

    - only is a set of recipient keys. Without it the sync takes every recipient.
    """
    organizer = parseaddr(cfg["smtp"].get("from") or "")[1] or cfg["admin_email"]
    store = state.setdefault("invites", {})
    history = state.setdefault("history", [])
    current = {core.recipient_key(r): r for r in cfg.get("recipients", [])}
    ok, sent, updated, cancelled = True, 0, 0, 0
    for key in sorted(set(store) | set(current)):
        if only is not None and key not in only:
            continue
        r = current.get(key)
        wanted = wanted_events(cfg, r, now) if r else {}
        rec = store.get(key) or {"email": r["email"] if r else "", "events": {}}
        rec.setdefault("events", {})
        if r and rec["email"] and rec["email"] != r["email"]:  # new address: cancel at the old one, invite the new one
            n, c_ok = cancel_future(mailer, rec, organizer, now, history=history)
            cancelled, ok = cancelled + n, ok and c_ok
            if not c_ok:
                store[key] = rec
                continue
            rec["email"] = r["email"]
        if r:
            rec["email"] = r["email"]
        for uid, ev in sorted(wanted.items(), key=lambda x: (x[1]["start"], x[0])):
            h, old = event_hash(ev), rec["events"].get(uid)
            if old and old["status"] == "sent" and old["hash"] == h:
                continue
            seq = old["seq"] + 1 if old else 0
            update = bool(old and old["status"] == "sent")
            try:
                send(mailer, "REQUEST", ev, rec["email"], seq, organizer, update, now, history)
            except Exception as e:  # the next run tries again
                ok = False
                log.error("invite to %s failed: %s", rec["email"], e)
                continue
            rec["events"][uid] = {"seq": seq, "hash": h, "status": "sent", "start": ev["start"].isoformat(),
                                  "minutes": ev.get("minutes", 1), "summary": ev["summary"]}
            updated, sent = (updated + 1, sent) if update else (updated, sent + 1)
        gone = {uid for uid in rec["events"] if uid not in wanted}
        n, c_ok = cancel_future(mailer, rec, organizer, now, only=gone, history=history)
        cancelled, ok = cancelled + n, ok and c_ok
        forget = now - dt.timedelta(days=KEEP_PAST_DAYS)
        rec["events"] = {u: e for u, e in rec["events"].items() if dt.datetime.fromisoformat(e["start"]) >= forget}
        if rec["events"]:
            store[key] = rec
        else:
            store.pop(key, None)
    if sent or updated or cancelled:
        log.info("invites: %d new, %d changed, %d cancelled", sent, updated, cancelled)
    return ok, [f"{sent} new, {updated} changed, {cancelled} cancelled"]


def sync_now(cfg, keys, now=None):
    """Sync the invitations of some recipients at once and save the state. Return (ok, [notes]).

    - The function waits for the lock of the hourly run, so the two never write state.json together.
    """
    from zoneinfo import ZoneInfo
    now = now or dt.datetime.now(ZoneInfo(cfg.get("timezone", "Europe/Bratislava")))
    with core.Lock(cfg["state_file"] + ".lock", wait=True):
        state = core.load_json_or_empty(cfg["state_file"])
        ok, notes = sync(cfg, state, core.Mailer(cfg), now, only=set(keys))
        core.trim_history(state)
        core.save_json(cfg["state_file"], state)
    log.info("invites sync after a change: %s", ", ".join(notes))
    return ok, notes
