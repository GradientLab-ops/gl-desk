from datetime import date, datetime, time, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from openpyxl import Workbook
from openpyxl.styles import Font

from ..models import Lead


def read_date(text, default=None):
    try:
        found = date.fromisoformat(text or "")
        if 2000 <= found.year <= 2100:  # the weeks around a date at the very edge of the calendar cannot be computed
            return found
    except ValueError:
        pass
    return default or timezone.localdate()


def date_nav(unit, first, last=None):
    """The arrows at the top right: what they show and where they lead."""
    last, today = last or first, timezone.localdate()
    if unit == "day":
        label = f"{first:%a} {first.day} {first:%b %Y}"
    elif unit == "week":
        label = f"{first.day}{'' if first.month == last.month else f' {first:%b}'} to {last.day} {last:%b %Y}"
    else:
        label = f"{first:%B %Y}"
    return {
        "unit": unit, "label": label, "first": first, "previous": first - timedelta(days=1), "next": last + timedelta(days=1),
        "current": first <= today <= last, "home": "Today" if unit == "day" else f"This {unit}",
    }


def person_for(request):
    """The person whose page is shown: yourself, or someone you are allowed to see."""
    asked = request.GET.get("user", "")
    if asked.isdecimal() and int(asked) != request.user.pk:
        return get_object_or_404(request.user.people, pk=asked)
    return request.user


def bounds(person, first, last=None):
    """Start of `first` to the end of `last`, in that person's time zone."""
    tz = ZoneInfo(person.timezone)
    return datetime.combine(first, time(), tz), datetime.combine((last or first) + timedelta(days=1), time(), tz)


def leads_of(person):
    return Lead.objects.open().filter(owner=person).select_related("organisation", "stage", "owner").order_by("next_due")


def safe_next(request, default):
    """Return to a page of this app only, never to another site."""

    target = request.POST.get("next", "")
    return target if url_has_allowed_host_and_scheme(target, {request.get_host()}) else default


def only(test):
    """Decorator: 403 unless `test(user)` is true."""
    def wrap(view):
        @wraps(view)
        def inner(request, *args, **kwargs):
            if not test(request.user):
                raise PermissionDenied
            return view(request, *args, **kwargs)
        return inner
    return wrap


def simple_form(request, form, title, back, message="Saved.", after=None, **extra):
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, message)
        return redirect(after or back)
    return render(request, "desk/form.html", {"form": form, "title": title, "back": back, **extra})


def excel(filename, sheets):
    """sheets: [(title, header, rows)]. Text is always written as text, so a cell can never run as a formula."""
    book = Workbook()
    book.remove(book.active)
    for title, header, rows in sheets:
        sheet = book.create_sheet(title[:31])
        for row in [header, *rows]:
            sheet.append([
                timezone.localtime(v).replace(tzinfo=None) if isinstance(v, datetime) else v if v is None or isinstance(v, (int, float, date)) else str(v)
                for v in row
            ])
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for column in sheet.columns:
            sheet.column_dimensions[column[0].column_letter].width = min(50, max(len(str(c.value or "")) for c in column) + 2)
        sheet.freeze_panes = "A2"
    response = HttpResponse(content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="{filename}-{timezone.localdate()}.xlsx"'
    book.save(response)
    return response
