"""Leads, organisations, contacts, target lists, import and search."""
from collections import defaultdict
from datetime import datetime, time, timedelta

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import pluralize
from django.utils import timezone
from django.views.decorators.http import require_POST

from .. import importer, services
from ..forms import ActivityForm, ContactForm, LeadEditForm, NewLeadForm, OrganisationForm, TargetListForm
from ..models import Activity, College, Config, Contact, Event, Freelancer, Lead, Line, Organisation, SavedView, Stage, TargetList
from .common import excel, only, read_date, safe_next, simple_form

SORTS = {"organisation": "organisation__name", "stage": "stage__order", "due": "next_due", "owner": "owner__first_name", "added": "-created"}


def _filtered(request):
    get = request.GET.get
    found = Lead.objects.visible_to(request.user).select_related("organisation", "stage", "owner", "contact")
    if q := get("q", "").strip():
        found = found.matching(q)
    if get("line") in Line.values:
        found = found.filter(line=get("line"))
    for name in ("owner", "stage"):
        if get(name, "").isdecimal():
            if name == "stage" and get("line") in Line.values and not Stage.objects.filter(pk=get(name), line=get("line")).exists():
                continue  # left over from the business line chosen before
            found = found.filter(**{name: get(name)})
    if country := get("country"):
        found = found.filter(organisation__country=country)
    show, now = get("show", "open"), timezone.now()
    if show == "open":
        found = found.open()
    elif show == "overdue":
        found = found.open().filter(next_due__lt=now)
    elif show == "stale":
        found = found.stale(now)
    elif show in ("won", "lost", "hold"):
        found = found.filter(stage__kind=show)
    sort = get("sort", "due")
    if sort == "due":
        return found.order_by(F("next_due").asc(nulls_last=True), "pk")
    return found.order_by(SORTS.get(sort, "next_due"), "pk")


def _with_values(leads, user):
    """Attach `shown_value`, empty where this person may not see the amount."""
    leads = list(leads)
    for lead in leads:
        lead.shown_value = services.money(lead.value, lead.currency) if lead.value is not None and user.can_see_value(lead) else ""
    return leads


VIEW_KEYS = ("view", "q", "line", "show", "stage", "owner", "country", "sort")
DEFAULTS = {"show": "open", "sort": "due"}


def _view_query(data):
    """The filters in a fixed order and without empty or default ones, so equal views compare equal."""
    clean = QueryDict(mutable=True)
    for key in VIEW_KEYS:
        value = data.get(key, "").strip()
        if value and value != DEFAULTS.get(key):
            clean[key] = value
    return clean.urlencode()


@require_POST
def save_view(request):
    name, query = request.POST.get("name", "").strip()[:40], _view_query(QueryDict(request.POST.get("query", "")))
    if not name or not query or len(query) > 500:
        messages.error(request, "Choose some filters and give the view a name.")
        return redirect("leads")
    SavedView.objects.update_or_create(user=request.user, name=name, defaults={"query": query})
    messages.success(request, f"{name} is saved above your leads.")
    return redirect(f"/leads/?{query}")


@require_POST
def delete_view(request, pk):
    get_object_or_404(SavedView, pk=pk, user=request.user).delete()
    return redirect("leads")


def _stage_total(items, rates):
    """Value of a board column in rupees. Currencies without a rate are named, not silently dropped."""
    seen = [x for x in items if x.shown_value]
    missing = sorted({x.currency for x in seen if not rates[x.currency]})
    total = sum(float(x.value) * float(rates[x.currency]) for x in seen if rates[x.currency])
    text = services.money(total) if total else ""
    return f"{text} + {', '.join(missing)}".strip(" +") if missing else text


def leads(request):
    found = _filtered(request)
    visible = Lead.objects.visible_to(request.user)
    line = request.GET.get("line") if request.GET.get("line") in Line.values else ""
    context = {
        "lines": Line.choices, "line": line, "people": request.user.people, "show": request.GET.get("show", "open"),
        "shows": [("open", "Open"), ("overdue", "Overdue"), ("stale", "Quiet for 7 days"), ("hold", "On hold"), ("won", "Won"), ("lost", "Lost"), ("all", "All leads")],
        "countries": Organisation.objects.filter(leads__in=visible).order_by("country").values_list("country", flat=True).distinct(),
        "sort": request.GET.get("sort", "due"),
    }
    context["views"], context["view_query"] = request.user.views.all(), _view_query(request.GET)
    saved = {"view=board", "show=overdue", "show=stale", *(v.query for v in context["views"])}
    context["can_save_view"] = bool(context["view_query"]) and context["view_query"] not in saved
    if request.GET.get("view") == "board":
        line = line or Line.SERVICES
        by_stage = defaultdict(list)
        for lead in _with_values(found.filter(line=line), request.user):
            by_stage[lead.stage_id].append(lead)
        editable, rates = set(Lead.objects.editable_by(request.user).values_list("pk", flat=True)), Config.load().rates
        return render(request, "desk/board.html", context | {
            "has_any": bool(by_stage) or visible.exists(), "board": [(s, by_stage[s.pk], _stage_total(by_stage[s.pk], rates)) for s in Stage.objects.filter(line=line)], "line": line, "editable": editable,
        })
    page = Paginator(found, 50).get_page(request.GET.get("page"))
    page.object_list = _with_values(page.object_list, request.user)
    return render(request, "desk/leads.html", context | {
        "page": page, "has_any": bool(page.object_list) or visible.exists(), "stages": Stage.objects.filter(line=line) if line else [], "can_bulk": request.user.sees_team,
        "lists": TargetList.objects.filter(assignee__in=request.user.people, due__gte=timezone.localdate()),
        "columns": [("organisation", "Organisation"), ("stage", "Stage"), *([("", "Value")] if request.user.sees_own_value else []), ("", "Next step"), ("due", "Due"), ("owner", "Owner")],
    })


@only(lambda user: user.sees_all)
def export_leads(request):
    rows = [
        [x.organisation.name, x.organisation.city, x.organisation.country, x.contact and x.contact.name, x.contact and x.contact.phone,
         x.contact and x.contact.email, x.get_line_display(), x.service, x.stage.name, float(x.value) if x.value is not None else None, x.currency,
         x.expected_close, x.source, str(x.owner), x.next_action, x.next_due, x.get_lost_reason_display(), x.created]
        for x in _filtered(request)
    ]
    header = ["Organisation", "City", "Country", "Contact", "Phone", "Email", "Business line", "Service or programme", "Stage", "Value", "Currency",
              "Expected close", "Source", "Owner", "Next action", "Next action due", "Lost reason", "Created"]
    return excel("gl-desk-leads", [("Leads", header, rows)])


@require_POST
@only(lambda user: user.sees_team)
@transaction.atomic
def bulk(request):
    """Change the owner of the ticked leads, or put them on a target list."""
    user, back = request.user, safe_next(request, "/leads/")
    ids = [int(i) for i in request.POST.getlist("lead") if i.isdecimal()]
    picked = Lead.objects.filter(pk__in=ids, owner__in=user.people).select_related("organisation", "owner", "stage")
    if not picked:
        messages.error(request, "Tick at least one lead of your team first.")
        return redirect(back)
    action, _, pk = request.POST.get("action", "").partition(":")
    if action == "owner" and pk.isdecimal():
        owner, count = get_object_or_404(user.people, pk=pk), 0
        for lead in picked:
            if lead.owner_id != owner.pk:
                lead.owner = owner
                services.save_lead(lead, user, tell=False)
                count += 1
        if count and owner != user:
            services.notify(owner, f"{user} assigned you {count} lead{'' if count == 1 else 's'}.", "/leads/")
        messages.success(request, f"{count} lead{pluralize(count)} moved to {owner}.")
    elif action == "list" and pk.isdecimal():
        target = get_object_or_404(TargetList, pk=pk, assignee__in=user.people)
        target.leads.add(*picked)
        messages.success(request, f"{len(picked)} lead{pluralize(picked)} added to {target}.")
    elif action == "newlist":
        return redirect(f"/targets/new/?leads={','.join(str(x.pk) for x in picked)}")
    else:
        messages.error(request, "Choose what to do with the ticked leads.")
    return redirect(back)


@only(lambda user: user.can_create)
def new_lead(request):
    tomorrow = timezone.localtime().replace(hour=10, minute=0) + timedelta(days=1)
    initial = {"next_due": tomorrow, "next_action": "First call"}
    if request.GET.get("organisation", "").isdecimal():
        org = Organisation.objects.visible_to(request.user).filter(pk=request.GET["organisation"]).first()
        if org:
            initial |= {"org_name": org.name, "city": org.city, "country": org.country, "website": org.website}
    asked = request.GET.get("college", "")
    college = College.objects.filter(pk=asked).select_related("organisation").first() if asked.isdecimal() else None
    if college:
        org = college.organisation
        twin = College.objects.filter(name__iexact=college.name).exclude(pk=college.pk).exists()
        initial |= {
            "org_name": org.name if org else f"{college.name}, {college.area or college.code}" if twin else college.name,
            "city": college.city or college.district, "website": college.website, "contact_name": "College office", "contact_phone": college.phone,
            "contact_email": college.email, "line": Line.TRAINING, "service": college.product, "source": "College directory",
            "tags": ", ".join(filter(None, [college.code, college.priority])), "high_priority": college.priority == "P1",
        }
    form = NewLeadForm(request.POST or None, user=request.user, initial=initial)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            form.make_contact()
            lead = form.save(commit=False)
            services.save_lead(lead, request.user)
            form.save_m2m()
            if college:
                College.objects.filter(pk=college.pk).update(organisation=lead.organisation)
                Organisation.objects.filter(pk=lead.organisation_id, type="").update(type="College")
        messages.success(request, f"Lead saved. Next: {lead.next_action}, {services.when(lead.next_due)}.")
        return redirect(lead)
    return render(request, "desk/form.html", {
        "form": form, "title": "New lead", "back": "/leads/", "button": "Save lead", "import_link": request.user.can_import,
    })


def lead_detail(request, pk):
    lead = get_object_or_404(
        Lead.objects.visible_to(request.user).select_related("organisation", "stage", "owner", "contact"), pk=pk
    )
    can_edit = lead.owner_id == request.user.pk or Lead.objects.editable_by(request.user).filter(pk=pk).exists()
    if request.method == "POST":
        if not can_edit:
            raise PermissionDenied
        form = ActivityForm(request.POST, request.FILES, lead=lead)
        if form.is_valid():
            services.log_activity(form.save(commit=False), lead, request.user)
            messages.success(request, "Logged.")
            return redirect(lead)
        # The form wrote the rejected values on this lead; show the saved ones.
        shown = Lead.objects.select_related("organisation", "stage", "owner", "contact").get(pk=pk)
    else:
        wanted = request.GET.get("stage", "")
        stage = Stage.objects.filter(line=lead.line, pk=wanted).first() if wanted.isdecimal() else None
        form, shown = ActivityForm(lead=lead, stage=stage), lead
    see_value = request.user.can_see_value(shown)
    audit = shown.audit.select_related("actor")
    if not see_value:
        audit = audit.exclude(field__in=["value", "currency"])
    audit, now = list(audit[:50]), timezone.now()
    changed = next((x.at for x in audit if x.field == "stage"), None)
    if not changed and len(audit) == 50:
        changed = shown.audit.filter(field="stage").order_by("-at").values_list("at", flat=True).first()
    events = list(shown.events.visible_to(request.user).exclude(status="cancelled").order_by("start"))
    return render(request, "desk/lead.html", {
        "lead": shown, "form": form, "can_edit": can_edit, "see_value": see_value, "audit": audit, "path": [s for s in form.stages if s.kind in ("open", "won")],
        "activities": shown.activities.select_related("user"), "contacts": shown.organisation.contacts.all(),
        "upcoming": [e for e in events if e.end >= now],
        "past": [e for e in reversed(events) if e.end < now][:10],
        "stage_since": changed or shown.created,
        "can_open_org": can_edit or request.user.sees_all,
    })


@require_POST
def set_stage(request, pk):
    """Drag on the board. Stages that need more details answer 409 and the page opens the lead instead."""
    lead = get_object_or_404(Lead.objects.editable_by(request.user), pk=pk)
    stage_id = request.POST.get("stage", "")
    stage = get_object_or_404(Stage, pk=stage_id if stage_id.isdecimal() else 0, line=lead.line)
    if stage.kind in (Stage.Kind.LOST, Stage.Kind.HOLD, Stage.Kind.WON) or not lead.next_due:
        return HttpResponse(f"{lead.get_absolute_url()}?stage={stage.pk}#log", status=409)
    lead.stage = stage
    services.save_lead(lead, request.user)
    messages.success(request, f"{lead.organisation} moved to {stage}.")
    return HttpResponse("ok")


@require_POST
def postpone(request, pk):
    """Move the next step some days ahead of today, at the same time of day."""
    lead = get_object_or_404(Lead.objects.editable_by(request.user).open(), pk=pk, next_due__isnull=False)
    if request.POST.get("days") not in ("1", "3", "7"):
        return HttpResponseBadRequest("Unknown number of days")
    at = timezone.localtime(lead.next_due)
    day = timezone.localdate() + timedelta(days=int(request.POST["days"]))
    lead.next_due = datetime.combine(day, at.time(), at.tzinfo)
    services.save_lead(lead, request.user)
    messages.success(request, f"{lead.organisation}: {lead.next_action} moved to {services.when(lead.next_due)}.")
    return redirect(safe_next(request, "/"))


def edit_lead(request, pk):
    lead = get_object_or_404(Lead.objects.editable_by(request.user), pk=pk)
    title = f"Edit {lead}"
    form = LeadEditForm(request.POST or None, instance=lead, user=request.user)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            services.save_lead(form.save(commit=False), request.user)
            form.save_m2m()
        messages.success(request, "Lead saved.")
        visible = Lead.objects.visible_to(request.user).filter(pk=pk).exists()
        return redirect(lead if visible else "leads")
    return render(request, "desk/form.html", {"form": form, "title": title, "back": lead.get_absolute_url()})


@require_POST
@only(lambda user: user.is_superuser)
def delete_lead(request, pk):
    lead = get_object_or_404(Lead, pk=pk)
    lead.deleted = True
    lead.save(update_fields=["deleted"])
    services.record(request.user, f"Lead {lead}", {}, {"deleted": "yes"})
    messages.success(request, f"{lead} is deleted. You can restore it under Settings, Deleted leads.")
    return redirect("leads")


def attachment(request, pk):
    activity = get_object_or_404(Activity.objects.exclude(attachment=""), pk=pk)
    if not Lead.objects.visible_to(request.user).filter(pk=activity.lead_id).exists():
        raise Http404
    try:
        return FileResponse(activity.attachment.open(), as_attachment=True)
    except FileNotFoundError:
        raise Http404("This file is no longer on the computer.")


# --- organisations and contacts --------------------------------------------


def organisations(request):
    found = Organisation.objects.visible_to(request.user)
    if q := request.GET.get("q", "").strip():
        found = found.filter(Q(name__icontains=q) | Q(city__icontains=q) | Q(contacts__name__icontains=q) | Q(type__icontains=q)).distinct()
    if country := request.GET.get("country"):
        found = found.filter(country=country)
    page = Paginator(found, 50).get_page(request.GET.get("page"))
    mine = Lead.objects.visible_to(request.user).filter(organisation__in=page.object_list)
    counts = dict(mine.order_by().values_list("organisation").annotate(Count("pk")))
    active = dict(mine.open().order_by().values_list("organisation").annotate(Count("pk")))
    for org in page.object_list:
        org.lead_count, org.open_count = counts.get(org.pk, 0), active.get(org.pk, 0)
    countries = Organisation.objects.visible_to(request.user).order_by("country").values_list("country", flat=True).distinct()
    return render(request, "desk/organisations.html", {"page": page, "countries": countries})


def organisation(request, pk):
    org = get_object_or_404(Organisation.objects.visible_to(request.user), pk=pk)
    found = Lead.objects.visible_to(request.user).filter(organisation=org).select_related("stage", "owner").order_by("-created")
    return render(request, "desk/organisation.html", {
        "org": org, "leads": _with_values(found, request.user), "contacts": org.contacts.all(),
        "can_edit": Organisation.objects.editable_by(request.user).filter(pk=pk).exists(),
        "events": Event.objects.visible_to(request.user).filter(lead__in=found).exclude(status="cancelled").order_by("-start")[:10],
        "activities": Activity.objects.filter(lead__in=found).select_related("user", "lead")[:10],
    })


def _editable_org(request, pk):
    return get_object_or_404(Organisation.objects.editable_by(request.user), pk=pk)


def edit_organisation(request, pk):
    org = _editable_org(request, pk)
    return simple_form(request, OrganisationForm(request.POST or None, instance=org), f"Edit {org}", org.get_absolute_url())


def edit_contact(request, organisation, pk=None):
    org = _editable_org(request, organisation)
    contact = get_object_or_404(org.contacts, pk=pk) if pk else Contact(organisation=org)
    title = f"Edit {contact.name}" if pk else f"New contact at {org}"
    return simple_form(request, ContactForm(request.POST or None, instance=contact), title, org.get_absolute_url())


@require_POST
def delete_contact(request, organisation, pk):
    org = _editable_org(request, organisation)
    contact = get_object_or_404(org.contacts, pk=pk)
    services.record(request.user, f"Contact {contact.name} at {org}", {}, {"deleted": "yes"})
    contact.delete()
    messages.success(request, f"{contact.name} is removed.")
    return redirect(org)


def search(request):
    q = request.GET.get("q", "").strip()
    results, most = {}, 5 if request.GET.get("quick") else 15
    if len(q) >= 2:
        orgs = Organisation.objects.visible_to(request.user)
        results = {
            "leads": Lead.objects.visible_to(request.user).select_related("organisation", "stage", "owner").matching(q),
            "organisations": orgs.filter(Q(name__icontains=q) | Q(city__icontains=q) | Q(website__icontains=q)),
            "colleges": College.objects.visible_to(request.user).matching(q).order_by(F("points").desc(nulls_last=True)),
            "contacts": Contact.objects.filter(organisation__in=orgs).filter(
                Q(name__icontains=q) | Q(email__icontains=q) | Q(phone__icontains=q)).select_related("organisation"),
            "trainers": Freelancer.objects.visible_to(request.user).matching(q),
            "events": Event.objects.visible_to(request.user).filter(title__icontains=q).order_by("-start"),
        }
    results = {k: list(v[:most]) for k, v in results.items()}
    template = "desk/_quick.html" if request.GET.get("quick") else "desk/search.html"
    return render(request, template, {"q": q, "results": results, "found": any(results.values())})


# --- target lists ----------------------------------------------------------


def _visible_lists(user):
    return TargetList.objects.filter(assignee__in=user.people).select_related("assignee", "created_by")


def _progress(target):
    """Leads of the list that had any activity since the list was made."""
    target.total = target.leads.count()
    target.contacted = target.leads.filter(last_activity__gt=target.created).count()
    target.percent = target.contacted * 100 // target.total if target.total else 0
    return target


def targets(request):
    return render(request, "desk/targets.html", {"lists": [_progress(t) for t in _visible_lists(request.user)]})


def target(request, pk):
    found = _progress(get_object_or_404(_visible_lists(request.user), pk=pk))
    visible = Lead.objects.visible_to(request.user)
    return render(request, "desk/target.html", {
        "target": found, "leads": found.leads.filter(pk__in=visible.values("pk")).select_related("organisation", "stage", "owner").order_by("last_activity"),
    })


@only(lambda user: user.sees_team)
def edit_target(request, pk=None):
    target_list = get_object_or_404(_visible_lists(request.user), pk=pk) if pk else TargetList(created_by=request.user)
    ids = [int(i) for i in request.GET.get("leads", "").split(",") if i.isdecimal()]
    picked = Lead.objects.filter(pk__in=ids, owner__in=request.user.people)
    friday = timezone.localdate() + timedelta(days=(4 - timezone.localdate().weekday()) % 7)
    form = TargetListForm(request.POST or None, instance=target_list, user=request.user, initial=None if pk else {"due": friday})
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        saved.leads.add(*picked)
        if not pk and saved.assignee != request.user:
            services.notify(saved.assignee, f"{request.user} gave you the target list {saved}, due {saved.due:%d %b}.", f"/targets/{saved.pk}/")
        messages.success(request, "Target list saved.")
        return redirect("target", saved.pk)
    title = f"Edit {target_list}" if pk else "New target list"
    note = "" if pk else f"{len(picked)} lead{pluralize(picked)} will be added." if picked else "Save the list, then tick leads on the Leads page to add them."
    return render(request, "desk/form.html", {"form": form, "title": title, "note": note, "back": "/targets/"})


@require_POST
@only(lambda user: user.sees_team)
def delete_target(request, pk):
    found = get_object_or_404(_visible_lists(request.user), pk=pk)
    found.delete()
    messages.success(request, f"{found} is deleted. Its leads are untouched.")
    return redirect("targets")


# --- import ----------------------------------------------------------------


@only(lambda user: user.can_import)
def import_leads(request):
    user = request.user
    if request.method == "POST" and request.FILES.get("file"):
        try:
            request.session["import_rows"] = importer.read_rows(request.FILES["file"])
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
        return redirect("import")
    rows = request.session.get("import_rows")
    if not rows or "cancel" in request.POST:
        request.session.pop("import_rows", None)
        return render(request, "desk/import.html", {"limit": importer.MAX_ROWS})

    data = request.POST
    mapping = importer.guess_mapping(rows[0])
    if request.method == "POST":
        mapping = {f: int(data[f"col-{f}"]) for f in importer.FIELDS if data.get(f"col-{f}", "").isdecimal()}
    line = data.get("line") if data.get("line") in Line.values else Line.SERVICES
    owner = user.people.filter(pk=data["owner"]).first() if data.get("owner", "").isdecimal() else None
    owner = owner or user
    due_date = read_date(data.get("due"), timezone.localdate() + timedelta(days=1))
    due = timezone.make_aware(datetime.combine(due_date, time(10)))
    items = importer.build(rows, mapping, line, owner, due, with_value=user.can_see_value(Lead(owner=owner)))
    if "save" in data:
        count = importer.save(items, user, "duplicates" in data)
        if count and owner != user:
            services.notify(owner, f"{user} imported {count} lead{pluralize(count)} for you.", "/leads/")
        del request.session["import_rows"]
        messages.success(request, f"{count} lead{pluralize(count)} imported, {len(items) - count} skipped.")
        return redirect("leads")
    return render(request, "desk/import.html", {
        "items": items, "header": list(enumerate(rows[0])), "lines": Line.choices, "line": line, "owner": owner,
        "people": user.people, "due": due_date, "with_duplicates": "duplicates" in data,
        "fields": [(f, label, mapping.get(f)) for f, (label, _) in importer.FIELDS.items()],
        "good": sum(not i["error"] and not i["duplicate"] for i in items),
        "duplicates": sum(bool(i["duplicate"]) and not i["error"] for i in items),
        "errors": sum(bool(i["error"]) for i in items),
    })


def import_template(request):
    header = [label.replace(" *", "") for label, _ in importer.FIELDS.values()]
    example = ["Example College", "Asha Rao", "+91 98765 43210", "asha@example.com", "example.com", "Pune", "India", "One-day seminar", 150000,
               "INR", "Referral", "New", "First call", timezone.localdate().strftime("%d/%m/%Y")]
    return excel("gl-desk-import-template", [("Leads", header, [example])])
