"""Excel and CSV import: read the file, map columns, preview, then save."""
import csv
import io
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .models import Contact, Lead, Organisation, Stage
from .services import DuplicateIndex, save_lead

MAX_ROWS = 2000
FIELDS = {  # field: (label, words that suggest the column)
    "name": ("Organisation *", ("organisation", "organization", "company", "college", "client", "institute")),
    "contact": ("Contact name", ("contact", "person", "name")),
    "phone": ("Phone", ("phone", "mobile", "whatsapp")),
    "email": ("Email", ("email", "e-mail", "mail")),
    "website": ("Website", ("website", "url")),
    "city": ("City", ("city", "location")),
    "country": ("Country", ("country",)),
    "service": ("Service or programme", ("service", "programme", "program", "course", "product")),
    "value": ("Estimated value", ("value", "amount", "budget")),
    "currency": ("Currency", ("currency",)),
    "source": ("Source", ("source",)),
    "stage": ("Stage", ("stage", "status")),
    "next_action": ("Next action", ("next action", "next step", "follow-up", "follow up")),
    "next_due": ("Next action date", ("due", "next date", "follow-up date", "follow up date")),
}


def read_rows(file):
    """Return a list of rows of text, header first."""
    try:
        if file.name.lower().endswith(".xlsx"):
            sheet = load_workbook(file, read_only=True, data_only=True).active
            raw = sheet.iter_rows(values_only=True)
        elif file.name.lower().endswith(".csv"):
            data = file.read()
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = data.decode("cp1252", errors="replace")
            raw = csv.reader(io.StringIO(text))
        else:
            raise ValidationError("Upload an .xlsx or .csv file.")
        rows = []
        for row in raw:
            cells = [_text(c) for c in row]
            if any(cells):
                rows.append(cells)
            if len(rows) > MAX_ROWS + 1:
                raise ValidationError(f"Import up to {MAX_ROWS} leads at a time.")
    except (InvalidFileException, zipfile.BadZipFile, KeyError, csv.Error):
        raise ValidationError("That file could not be read. Save it again as .xlsx or .csv.")
    if len(rows) < 2:
        raise ValidationError("The file needs a heading row and at least one lead.")
    return rows


def _text(cell):
    if cell is None:
        return ""
    if isinstance(cell, datetime):
        return cell.isoformat(timespec="minutes")
    if isinstance(cell, float) and cell.is_integer():
        return str(int(cell))  # Excel stores phone numbers as floats
    return str(cell).strip()


def guess_mapping(header):
    mapping, used = {}, set()
    # Longest hints first, so "Follow-up date" is not taken by "Follow-up".
    hints = sorted(((h, f) for f, (_, hs) in FIELDS.items() for h in hs), key=lambda x: -len(x[0]))
    for hint, field in hints:
        for i, title in enumerate(header):
            if field not in mapping and i not in used and hint in title.lower():
                mapping[field] = i
                used.add(i)
    return mapping


def _date(text):
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        if not parsed.hour and not parsed.minute:
            parsed = parsed.replace(hour=10)
        return timezone.make_aware(parsed)
    raise ValidationError(f"'{text}' is not a date. Use DD/MM/YYYY.")


def build(rows, mapping, line, owner, default_due, with_value):
    """Turn rows into unsaved leads: [{row, org, contact, lead, error, duplicate}]."""
    index = DuplicateIndex()
    stages = {s.name.lower(): s for s in Stage.objects.filter(line=line)}
    first = Stage.objects.filter(line=line).first()
    result = []
    for number, row in enumerate(rows[1:], start=2):
        def get(field):
            i = mapping.get(field)
            return row[i] if i is not None and i < len(row) else ""

        item = {"number": number, "name": get("name"), "error": "", "duplicate": ""}
        try:
            website = get("website")
            if website and "://" not in website:
                website = f"https://{website}"
            org = Organisation(name=get("name"), city=get("city"), country=get("country") or "India", website=website)
            contact = Contact(name=get("contact") or "Main contact", phone=get("phone"), email=get("email"))
            lead = Lead(
                line=line, owner=owner, service=get("service"), source=get("source") or "Import", stage=first,
                next_action=get("next_action") or "First contact",
                next_due=_date(get("next_due")) if get("next_due") else default_due,
                currency=(get("currency") or "INR").upper(),
            )
            if get("stage"):
                if get("stage").lower() not in stages:
                    raise ValidationError(f"Unknown stage '{get('stage')}'.")
                lead.stage = stages[get("stage").lower()]
            if with_value and get("value"):
                try:
                    lead.value = Decimal(get("value").replace(",", "").lstrip("₹$ "))
                except InvalidOperation:
                    raise ValidationError(f"'{get('value')}' is not an amount.")
            if lead.stage.kind == Stage.Kind.LOST:
                lead.lost_reason = Lead.LostReason.OTHER
            org.full_clean()
            contact.full_clean(exclude=["organisation"])
            lead.full_clean(exclude=["organisation", "contact"])
            item |= {"org": org, "contact": contact, "lead": lead}
            item["duplicate"] = "; ".join(index.find(org.name, contact.phone, contact.email, org.website))
            index.add(org.name, contact.phone, contact.email, org.website)
        except ValidationError as error:
            item["error"] = " ".join(error.messages)
        result.append(item)
    return result


@transaction.atomic
def save(items, actor, include_duplicates):
    count = 0
    for item in items:
        if item["error"] or (item["duplicate"] and not include_duplicates):
            continue
        org = Organisation.objects.filter(name__iexact=item["org"].name).first() or item["org"]
        if not org.pk:
            org.save()
        contact, lead = item["contact"], item["lead"]
        contact.organisation = org
        contact.save()
        lead.organisation, lead.contact = org, contact
        # One assignment message per imported row would flood the owner, so import as the owner.
        save_lead(lead, lead.owner)
        count += 1
    return count
