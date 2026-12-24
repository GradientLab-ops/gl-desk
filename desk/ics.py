"""iCalendar text for Google, Outlook and Apple calendars."""
from datetime import timedelta, timezone


def _escape(text):
    for char in "\\;,":
        text = text.replace(char, "\\" + char)
    return text.replace("\r", "").replace("\n", "\\n")


def _fold(line):
    """Lines may be at most 75 bytes; longer ones continue after a space."""
    out, size = [], 0
    for char in line:
        width = len(char.encode())
        if size + width > 73:
            out.append("\r\n ")
            size = 1
        out.append(char)
        size += width
    return "".join(out)


def _stamp(moment):
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def calendar(entries):
    """entries: dicts with uid, start, end, title and optional place, notes, url, tentative."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Gradient Lab//GL Desk//EN", "X-WR-CALNAME:GL Desk"]
    for e in entries:
        lines += [
            "BEGIN:VEVENT", f"UID:{e['uid']}@gl-desk", f"DTSTAMP:{_stamp(e['start'])}", f"DTSTART:{_stamp(e['start'])}",
            f"DTEND:{_stamp(e['end'])}", f"SUMMARY:{_escape(e['title'])}", f"LOCATION:{_escape(e.get('place', ''))}",
            f"DESCRIPTION:{_escape(e.get('notes', ''))}", f"URL:{e['url']}",
            f"STATUS:{'TENTATIVE' if e.get('tentative') else 'CONFIRMED'}", "END:VEVENT",
        ]
    return "\r\n".join(_fold(line) for line in [*lines, "END:VCALENDAR"]) + "\r\n"


def entries(events, leads, base_url):
    found = [
        {"uid": f"event-{e.pk}", "start": e.start, "end": e.end, "title": str(e), "place": e.place, "notes": e.notes,
         "url": base_url + e.get_absolute_url(), "tentative": e.status == "tentative"}
        for e in events
    ]
    return found + [
        {"uid": f"lead-{x.pk}", "start": x.next_due, "end": x.next_due + timedelta(minutes=15),
         "title": f"{x.next_action} ({x.organisation})", "url": base_url + x.get_absolute_url()}
        for x in leads
    ]
