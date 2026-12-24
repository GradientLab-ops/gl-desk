"""The college spreadsheet: read it, show what would change, then save by college ID.

Columns are recognised by the number their heading starts with ("13. District", "S1. Scale pts"), so a
heading can be reworded, and new columns are kept without any change here.
"""
import re
import zipfile

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .importer import _text
from .models import College, Organisation
from .services import record

MAX_ROWS = 5000
ID = "unique college id"
FIELDS = {
    "name": "2", "group": "3a", "category": "5", "district": "13", "city": "14", "area": "15", "zone": "19", "distance": "20",
    "programmes": "22", "autonomous": "34", "naac": "36", "intake": "41", "cs_intake": "41d", "ai_intake": "41e", "website": "8",
    "map_url": "18", "phone": "60", "email": "61", "product": "82",
}
POINTS = [f"S{n}" for n in range(1, 9)]
FORMULAS = ("S9", "78", "79")  # worked out here, because a file saved by another program may not hold their results
BLANK = re.compile(
    r"(?i)(not (publicly available|verified|yet researched|found on|separately published|available|checked|reachable|applicable|contacted)"
    r"|unverified|pending batch|see remarks|none( listed)?( \(ug\))?$)"
)
SECTIONS = [  # first column number of each part of the sheet
    (1, "Identity"), (12, "Location"), (21, "Programmes"), (32, "Affiliation and quality"), (41, "Intake and size"), (49, "Placements"),
    (60, "Contacts and pages"), (70, "Opportunity"),
]


def known(text):
    """The text, or nothing when the sheet only says that it is not known."""
    return "" if BLANK.match(text) else text


def _key(heading):
    found = re.match(r"\s*([A-Za-z]*\d+[a-z]?)\.", heading)
    return found[1] if found else heading


def read_rows(file):
    """The sheet with the most columns that has a college ID, heading row first. Other sheets hold parts of it."""
    best = []
    try:
        if not file.name.lower().endswith(".xlsx"):
            raise ValidationError("Upload the college spreadsheet as an .xlsx file.")
        for sheet in load_workbook(file, read_only=True, data_only=True):
            rows = []
            for n, row in enumerate(sheet.iter_rows(values_only=True)):
                cells = [_text(c) for c in row]
                if not rows and n > 10:
                    break
                if rows or any(ID in c.lower() for c in cells):
                    if any(cells):
                        rows.append(cells)
                if len(rows) > MAX_ROWS + 1:
                    raise ValidationError(f"Sync up to {MAX_ROWS} colleges at a time.")
            if rows and (not best or len(list(filter(None, rows[0]))) > len(list(filter(None, best[0])))):
                best = rows
    except (InvalidFileException, zipfile.BadZipFile, KeyError, ValueError, OSError):
        raise ValidationError("That file could not be read. Save it again as .xlsx.")
    if len(best) < 2:
        raise ValidationError("No sheet in this file has a \u201cUnique College ID\u201d column with colleges under it.")
    return best


def _number(text):
    try:
        return max(0.0, float(text.replace(",", "")))
    except ValueError:
        return None


def _first_valid(pattern, text, check):
    for found in re.findall(pattern, text):
        try:
            check(found)
            return found
        except ValidationError:
            continue
    return ""


def _fill(college):
    """Set the columns the app filters and shows from the row. Runs on the merged row, so a partial sheet keeps the rest."""
    def get(key):
        return known(college.data.get(key, ["", ""])[1])

    for field, key in FIELDS.items():
        text = get(key)
        if field in ("intake", "cs_intake", "ai_intake"):
            number = _number(text)
            value = None if number is None else int(number)
        elif field == "distance":
            value = _number(text)
        elif field == "autonomous":
            value = text.lower().startswith("yes")
        elif field in ("website", "map_url"):
            value = _first_valid(r"https?://\S+", text, URLValidator(schemes=["http", "https"]))
        elif field == "email":
            value = _first_valid(r"[^\s,;/()]+@[^\s,;/()]+", text, validate_email)
        else:
            value = text
        limit = College._meta.get_field(field).max_length
        setattr(college, field, value[:limit] if isinstance(value, str) and limit else value)
    college.has_ai = bool(college.ai_intake or (get("29") and "mentioned on" not in get("29")))
    if any(key in college.data for key in POINTS):
        # The sheet's own rule: points out of 95 as a score from 1 to 10, rounded half up as Excel does.
        college.points = int(sum(_number(get(key)) or 0 for key in POINTS))
        college.score = max(1, min(10, int(college.points / 95 * 10 + 0.5)))
        college.priority = "P1" if college.score >= 7 else "P2" if college.score >= 5 else "P3"


def build(rows):
    """Compare the sheet with what is saved: [{number, code, name, error, new, changed, college}]."""
    header = [(_key(h), h) for h in rows[0]]
    at = next(i for i, h in enumerate(rows[0]) if ID in h.lower())
    saved, seen, result = {c.code: c for c in College.objects.all()}, set(), []
    for number, row in enumerate(rows[1:], start=2):
        code = row[at].strip()
        item = {"number": number, "code": code, "error": "", "new": code not in saved, "changed": []}
        college = saved.get(code) or College(code=code)
        fresh = {key: [heading, row[i] if i < len(row) else ""] for i, (key, heading) in enumerate(header) if heading and i != at and key not in FORMULAS}
        item["name"] = known(fresh.get("2", ["", ""])[1]) or college.name
        if not code:
            item["error"] = "The college ID is empty."
        elif len(code) > 40:
            item["error"] = "The college ID is longer than 40 characters."
        elif code in seen:
            item["error"] = "This college ID is in the sheet twice. Only the first row counts."
        elif not item["name"]:
            item["error"] = "The college name is empty."
        else:
            item["changed"] = [heading for key, (heading, text) in fresh.items() if college.data.get(key, ["", ""])[1] != text]
            if item["new"] or item["changed"]:
                college.data = {**college.data, **fresh}
                _fill(college)
            item["college"] = college
        seen.add(code)
        result.append(item)
    return result


@transaction.atomic
def save(items, actor):
    """Add and update. Nothing is ever deleted, and leads are not touched."""
    good, now = [i for i in items if not i["error"]], timezone.now()
    new, changed = [i["college"] for i in good if i["new"]], [i["college"] for i in good if i["changed"] and not i["new"]]
    names = {o.name.lower(): o for o in Organisation.objects.all()}
    for item in good:
        item["college"].synced = now
    for college in new:
        college.organisation = names.get(college.name.lower())
    College.objects.bulk_create(new, batch_size=200)
    College.objects.bulk_update(changed, [*FIELDS, "has_ai", "points", "score", "priority", "data"], batch_size=100)
    College.objects.filter(code__in=[i["code"] for i in good]).update(synced=now)
    record(actor, "Colleges synced from a spreadsheet", {}, {"added": len(new), "updated": len(changed)})
    return len(new), len(changed)


def sections(college):
    """Everything the sheet knows about a college, in its own order: ([(title, [(heading, text)])], number left out)."""
    parts, unknown = {}, 0
    for key, (heading, text) in college.data.items():
        letters, digits = re.match(r"([A-Za-z]*)(\d*)", key).groups()
        if not known(text) or (key == "10" and text == "0"):
            unknown += 1
            continue
        if not letters and digits:
            title = [t for first, t in SECTIONS if first <= int(digits)][-1:] or ["Other"]
            title = title[0]
        else:
            title = {"S": "Score points", "V": "Where it comes from", "CRM": "Follow-up columns of the sheet"}.get(letters if digits else "", "Other")
        parts.setdefault(title, []).append((re.sub(r"^\s*[A-Za-z]*\d+[a-z]?\.\s*", "", heading), text))
    return list(parts.items()), unknown
