"""The college directory, kept up to date from a spreadsheet."""
from functools import reduce
from operator import or_

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Case, Count, F, Q, When
from django.shortcuts import get_object_or_404, redirect, render

from .. import colleges
from ..models import College, Lead
from .common import only

SORTS = {
    "score": [F("points").desc(nulls_last=True)], "name": [], "intake": [F("intake").desc(nulls_last=True)],
    "ai": [F("ai_intake").desc(nulls_last=True)], "distance": [F("distance").asc(nulls_last=True)],
}
sales_only = only(lambda user: user.can_create)


@sales_only
def directory(request):
    get, every = request.GET.get, College.objects.all()
    found = every.with_leads()
    if q := get("q", "").strip():
        found = found.matching(q)
    for field in ("priority", "category", "district", "zone"):
        if get(field):
            found = found.filter(**{field: get(field)})
    if get("ai"):
        found = found.filter(has_ai=True)
    if get("lead") in ("yes", "no"):
        found = found.filter(has_lead=get("lead") == "yes")
    sort = get("sort") if get("sort") in SORTS else "score"
    counts = found.aggregate(all=Count("pk"), p1=Count("pk", filter=Q(priority="P1")), ai=Count("pk", filter=Q(has_ai=True)), leads=Count("pk", filter=Q(has_lead=True)))

    # the drop-downs, the date and whether there is anything at all, from one look at the whole directory
    rows = list(every.values_list("category", "district", "zone", "synced"))
    categories, districts, zones = (sorted({r[n] for r in rows} - {""}) for n in range(3))
    return render(request, "desk/colleges.html", {
        "page": Paginator(found.order_by(*SORTS[sort], "name", "pk"), 50).get_page(get("page")), "sort": sort, "has_any": bool(rows),
        "filters": [("priority", "All priorities", College.Priority.values), ("category", "All types", categories),
                    ("district", "All districts", districts), ("zone", "All zones", zones)],
        "tiles": [("Colleges", counts["all"], "building"), ("Priority P1", counts["p1"], "flag"), ("With AI programmes", counts["ai"], "ask"), ("Already leads", counts["leads"], "leads")],
        "synced": max((r[3] for r in rows), default=None),
    })


@sales_only
def college(request, pk):
    found = get_object_or_404(College.objects.with_leads(), pk=pk)
    sections, unknown = colleges.sections(found)
    facts = {key: colleges.known(text) for key, (_, text) in found.data.items()}
    address, pin = facts.get("16") or found.place, facts.get("17", "")
    nearby = College.objects.none()
    if found.area or found.zone:
        close = [Q(**{field: getattr(found, field)}) for field in ("area", "zone") if getattr(found, field)]
        nearby = College.objects.with_leads().filter(reduce(or_, close), district=found.district).exclude(pk=pk).order_by(
            Case(When(area=found.area, then=0), default=1), F("points").desc(nulls_last=True), "name")[:6]
    return render(request, "desk/college.html", {
        "nearby": nearby,
        "college": found, "sections": sections, "unknown": unknown,
        "leads": Lead.objects.visible_to(request.user).filter(organisation=found.organisation_id).select_related("stage", "owner") if found.organisation_id else [],
        "address": address if pin in address else f"{address}, {pin}", "ai_programmes": facts.get("29"), "ranking": facts.get("38"), "affiliation": facts.get("32"),
        "who": facts.get("80"), "department": facts.get("81"), "remarks": facts.get("83"), "research": facts.get("84"), "placement_email": facts.get("51"),
        "chances": [(label, facts[key]) for key, label in (
            ("70", "AI education"), ("71", "Data science training"), ("72", "Generative AI training"), ("73", "Python and programming"), ("74", "Faculty development"),
            ("75", "Student workshops"), ("76", "Certification"), ("77", "Industry collaboration")) if facts.get(key)],
    })


@only(lambda user: user.sees_all)
def sync(request):
    """Upload, look at what changes, then save. The same steps the first time and every time after."""
    if request.method == "POST" and request.FILES.get("file"):
        try:
            rows = colleges.read_rows(request.FILES["file"])
            request.session["college_rows"] = rows
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
        return redirect("sync_colleges")
    rows = request.session.get("college_rows")
    if not rows or "cancel" in request.POST:
        request.session.pop("college_rows", None)
        return render(request, "desk/sync_colleges.html", {"limit": colleges.MAX_ROWS})
    items = colleges.build(rows)
    if "save" in request.POST:
        new, changed = colleges.save(items, request.user)
        del request.session["college_rows"]
        messages.success(request, f"Colleges are up to date: {new} added, {changed} updated.")
        return redirect("colleges")
    good = [i for i in items if not i["error"]]
    shown = [i for i in items if i["error"] or i["new"] or i["changed"]]
    return render(request, "desk/sync_colleges.html", {
        "items": shown[:300], "more": max(0, len(shown) - 300), "checked": True, "problems": len(items) - len(good), "new": sum(i["new"] for i in good),
        "changed": sum(bool(i["changed"]) and not i["new"] for i in good), "same": sum(not i["changed"] and not i["new"] for i in good),
        "missing": College.objects.exclude(code__in=[i["code"] for i in good]).count(),
    })
