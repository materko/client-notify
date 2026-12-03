"""
- This file writes an iCalendar (RFC 5545) feed for the calendar channel.
- A calendar application downloads the feed again and again, so the feed always shows the current dates.
- An event that is no longer in the feed disappears from the calendar application.
- An event with the same UID and a new time moves in the calendar application.
"""

import datetime as dt

PRODID = "-//client-notify//ICS feed//SK"
REFRESH = "PT15M"  # a hint for the calendar application, each application uses its own interval


def text(value):
    """Escape a TEXT value."""
    return (str(value).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
            .replace("\r\n", "\\n").replace("\n", "\\n"))


def fold(line):
    """Fold a content line to 75 octets. A continuation line starts with one space."""
    out, cur, size = [], "", 0
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > (75 if not out else 74):
            out.append(cur)
            cur, size = "", 0
        cur += ch
        size += n
    out.append(cur)
    return "\r\n ".join(out)


def utc(moment):
    """Return an aware datetime as a UTC DATE-TIME value."""
    return moment.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def event_lines(ev, stamp):
    """Return the content lines of one VEVENT with a display alarm at the start."""
    start = ev["start"]
    end = start + dt.timedelta(minutes=int(ev.get("minutes", 1)))
    lines = ["BEGIN:VEVENT", f"UID:{ev['uid']}", f"DTSTAMP:{stamp}", f"DTSTART:{utc(start)}",
             f"DTEND:{utc(end)}", f"SUMMARY:{text(ev['summary'])}"]
    if ev.get("description"):
        lines.append(f"DESCRIPTION:{text(ev['description'])}")
    if ev.get("url"):
        lines.append(f"URL:{ev['url']}")
    lines += ["TRANSP:TRANSPARENT", "BEGIN:VALARM", "ACTION:DISPLAY",
              f"DESCRIPTION:{text(ev['summary'])}", "TRIGGER:PT0M", "END:VALARM", "END:VEVENT"]
    return lines


def calendar(name, events, now):
    """Return the whole VCALENDAR text with CRLF line ends."""
    stamp = utc(now)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN",
             "METHOD:PUBLISH", f"X-WR-CALNAME:{text(name)}", f"REFRESH-INTERVAL;VALUE=DURATION:{REFRESH}",
             f"X-PUBLISHED-TTL:{REFRESH}"]
    for ev in sorted(events, key=lambda e: (e["start"], e["uid"])):
        lines += event_lines(ev, stamp)
    lines.append("END:VCALENDAR")
    return "".join(fold(line) + "\r\n" for line in lines)
