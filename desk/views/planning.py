"""My Day, calendar, weekly plan and team."""
import calendar as months
from datetime import date, datetime, timedelta
from math import ceil, pi, sin
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_not_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .. import ics, reports, services
from ..forms import WeekPlanForm
from ..models import Event, Invite, Lead, Line, Plan, PlanItem, User, WeekPlan
from .common import bounds, date_nav, leads_of, only, person_for, read_date


MEETINGS = [Event.Kind.CLIENT, Event.Kind.DIRECTOR, Event.Kind.INTERNAL, Event.Kind.SESSION]


def on_day(person, shown):
    """What My Day is made of: that day's events, and for today the unfinished ones from before. One query for events, one for leads."""
    start, end = bounds(person, shown)
    wanted, today = Q(start__lt=end, end__gt=start), shown == timezone.localdate()
    if today:
        wanted |= Q(end__lt=start, kind__in=Event.NON_BLOCKING, status=Event.Status.CONFIRMED, organiser=person)
        wanted |= Q(end__lte=start, kind__in=MEETINGS, status__in=["tentative", "confirmed"]) & (Q(organiser=person) | Q(trainer=person))
    found = list(Event.objects.calendar_of(person).filter(wanted).select_related("lead"))
    before = [e for e in found if e.end <= start]
    return {
        "events": [e for e in found if e.end > start], "late": [e for e in before if e.is_todo], "unclosed": [e for e in before if not e.is_todo],
        "leads": list(leads_of(person)), "start": start, "end": end, "today": today,
    }


def day_items(data):
    """Everything due that day, as [(key, text, lead, event)]. Today also carries what is overdue."""
    events = [*data["late"], *(e for e in data["events"] if e.status != "completed")]
    leads = [x for x in data["leads"] if x.next_due and x.next_due < data["end"] and (data["today"] or x.next_due >= data["start"])]
    return [(f"event:{e.pk}", f"{timezone.localtime(e.start):%H:%M} {e}", None, e) for e in events] + [
        (f"lead:{x.pk}", f"{x.next_action} ({x.organisation})", x, None) for x in leads
    ]


ICONS = {"session": "session", "deadline": "flag", "task": "task", "leave": "leave"}


def agenda(events, leads, start, end, now):
    """One list in time order. `now_line` marks where the present falls between what is over and what is ahead."""
    rows = [
        {"event": e, "at": e.start, "all_day": e.start <= start and e.end >= end, "past": e.end <= now and not (e.is_todo and e.is_open), "icon": ICONS.get(e.kind, "people")} for e in events
    ] + [{"lead": x, "at": x.next_due, "past": False} for x in leads]
    rows.sort(key=lambda r: (not r.get("all_day"), r["at"]))
    ahead = next((n for n, r in enumerate(rows) if r["at"] > now), 0)
    if ahead and start <= now:
        rows[ahead]["now_line"] = True
    return rows


def day_ruler(rows, shown, now):
    """Where everything sits on the header's 8:00 to 20:00 scale, in percent. Grows when something is earlier or later."""
    def hour(moment):
        local = timezone.localtime(moment)
        return min(24, max(0, (local.date() - shown).days * 24 + local.hour + local.minute / 60))

    spans = [(hour(r["at"]), hour(r["event"].end) if r.get("event") else hour(r["at"]), r) for r in rows if not r.get("all_day")]
    first = int(min([8, *(s[0] for s in spans)]))
    last = ceil(max([20, *(s[1] for s in spans)]))

    def place(h):
        return round((h - first) / (last - first) * 100, 2)

    blocks, dots, lanes = [], [], []
    for begins, ends, row in spans:
        if not row.get("event") or row["event"].is_todo:
            dots.append(row | {"left": place(begins)})
            continue
        lane = next((n for n, free in enumerate(lanes) if free <= begins), len(lanes))
        lanes[lane:lane + 1] = [ends]
        blocks.append(row | {"left": place(begins), "width": place(ends) - place(begins), "lane": lane})
    at = hour(now)
    return {
        "blocks": blocks, "dots": dots, "lanes": len(lanes), "now": place(at) if first <= at <= last and timezone.localdate(now) == shown else None,
        "hours": [{"left": place(h), "text": f"{h % 24:02}:00", "minor": bool((h - first) % 4)} for h in range(first, last + 1, 2)],
    }


def sky(now):
    """The header's colours and where the sun stands in it, for this moment."""
    local = timezone.localtime(now)
    h = local.hour + local.minute / 60
    if not 6 <= h < 19:
        return {"name": "night", "left": 78, "top": 40}
    along = (h - 6) / 13
    return {"name": "dawn" if h < 9 else "noon" if h < 16 else "dusk", "left": round(50 + along * 42), "top": round(68 - sin(along * pi) * 26)}


def day(request):
    person, now = person_for(request), timezone.now()
    shown = read_date(request.GET.get("date"))
    data = on_day(person, shown)
    today, start, end, events, leads = (data[k] for k in ("today", "start", "end", "events", "leads"))
    items = PlanItem.objects.select_related("lead", "event")
    plan = Plan.objects.filter(user=person, date=shown).prefetch_related(Prefetch("items", items)).first()
    mine = person == request.user
    due = [x for x in leads if x.next_due and (now if today else start) <= x.next_due < end]
    overdue = [x for x in leads if today and x.next_due and x.next_due < now]
    rows = agenda(events, due, start, end, now)
    context = {
        "person": person, "mine": mine, "shown": shown, "today": today, "gone": shown < timezone.localdate(), "plan": plan, "events": events,
        "due": due, "nav": date_nav("day", shown),
        "statuses": PlanItem.Status.choices,
        "rows": rows, "ruler": day_ruler(rows, shown, now), "sky": sky(now) if today else {"name": "noon", "left": 71, "top": 42},
        "hour": timezone.localtime(now).hour,
        "overdue": sorted(
            [{"event": e, "at": e.end, "icon": ICONS.get(e.kind, "people")} for e in data["late"]] + [{"lead": x, "at": x.next_due} for x in overdue], key=lambda r: r["at"]
        ),
        "up_next": next((r for r in rows if today and r["at"] > now), None),
    }
    if plan:
        items = list(plan.items.all())
        context["plan_done"], context["plan_total"] = sum(i.status != "planned" for i in items), len(items)
    elif mine and shown >= timezone.localdate():
        context["proposed"] = day_items(data)
    if today:
        context["targets"] = services.rank_leads(person, now, leads=leads)
        context["revive"] = [x for x in leads if x.is_stale][:5]
        context["unclosed"] = data["unclosed"]
        context["lists"] = person.target_lists.filter(due__gte=shown).annotate(total=Count("leads"))
    if today and mine:
        context["to_answer"] = Invite.objects.filter(
            user=person, response=Invite.Response.PENDING, event__start__gt=now, event__status=Event.Status.TENTATIVE
        ).select_related("event__organiser").order_by("event__start")
        context["scrum_asks"] = person.scrum_tasks.filter(response=Invite.Response.PENDING).select_related("asked_by")
        if person.sees_all:
            context["lined_up"] = Event.objects.filter(
                kind=Event.Kind.DIRECTOR, status=Event.Status.CONFIRMED, end__gte=now, start__lt=end + timedelta(days=7)
            ).prefetch_related("invites__user")
    return render(request, "desk/day.html", context)


@require_POST
@transaction.atomic
def save_plan(request):
    shown = read_date(request.POST.get("date"))
    plan, created = Plan.objects.get_or_create(user=request.user, date=shown)
    missing = False
    if created:
        picked = set(request.POST.getlist("pick"))
        for key, text, lead, event in day_items(on_day(request.user, shown)):
            if key in picked:
                PlanItem.objects.create(plan=plan, text=text[:300], lead=lead, event=event)
    else:
        for item in plan.items.all():
            status = request.POST.get(f"status-{item.pk}", item.status)
            reason = request.POST.get(f"reason-{item.pk}", item.reason).strip()[:200]
            if status not in PlanItem.Status.values:
                return HttpResponseBadRequest("Unknown status")
            if status in (PlanItem.Status.MOVED, PlanItem.Status.DROPPED) and not reason:
                missing = True
                continue
            item.status, item.reason = status, reason
            item.save()
        plan.evening_update = request.POST.get("evening_update", plan.evening_update).strip()
        plan.save()
    for text in request.POST.getlist("extra"):
        if text.strip():
            PlanItem.objects.create(plan=plan, text=text.strip()[:300])
    if missing:
        messages.error(request, "Items marked moved or dropped need a reason. Those were not changed.")
    else:
        messages.success(request, "Your plan is saved.")
    return redirect(f"/?date={shown}")


# --- calendar --------------------------------------------------------------


def _cards(request, people, first, last):
    """{person's id: {date: [card]}} with the kind and business-line filters applied. Any number of people costs the same few queries."""
    # a day wider on both sides, because people in other time zones start and end the week at other moments
    start, end = bounds(request.user, first - timedelta(days=1), last + timedelta(days=1))
    kind, line = request.GET.get("kind", ""), request.GET.get("line", "")
    going = Invite.objects.filter(user__in=people).exclude(response=Invite.Response.DECLINED)
    events = Event.objects.filter(Q(organiser__in=people) | Q(pk__in=going.values("event")), start__lt=end, end__gt=start)
    events = events.exclude(status=Event.Status.CANCELLED).select_related("organiser").prefetch_related(Prefetch("invites", going, "going"))
    leads = Lead.objects.open().filter(owner__in=people, next_due__gte=start, next_due__lt=end).select_related("organisation").order_by("next_due")
    if line in Line.values:
        events, leads = events.filter(lead__line=line), leads.filter(line=line)
    if kind in Event.Kind.values:
        events, leads = events.filter(kind=kind), leads.none()
    elif kind == "followup":
        events = events.none()
    events, leads = list(events), list(leads)
    return {p.pk: _cards_of(
        p, [e for e in events if e.organiser_id == p.pk or any(i.user_id == p.pk for i in e.going)], [x for x in leads if x.owner_id == p.pk],
        [first + timedelta(days=n) for n in range((last - first).days + 1)], request.user) for p in people}


def _cards_of(person, events, leads, days, viewer):
    tz, cards = ZoneInfo(person.timezone), {d: [] for d in days}
    for event in events:
        begins = timezone.localdate(event.start, tz)
        ends = timezone.localdate(event.end - timedelta(seconds=1), tz)
        for d in cards:
            if begins <= d <= ends:
                cards[d].append({
                    "key": f"event:{event.pk}", "at": event.start, "title": str(event), "kind": event.kind, "label": event.get_kind_display(),
                    "url": event.get_absolute_url(), "drag": begins == ends and event.editable_by(viewer), "status": event.status,
                    "hours": 0 if event.is_todo else (min(event.end, bounds(person, d)[1]) - max(event.start, bounds(person, d)[0])).total_seconds() / 3600,
                })
    for lead in leads:  # whoever may look at someone's calendar may also move their follow-ups
        on = timezone.localdate(lead.next_due, tz)
        if on not in cards:
            continue
        cards[on].append({
            "key": f"lead:{lead.pk}", "at": lead.next_due, "title": f"{lead.next_action} ({lead.organisation})", "kind": "followup",
            "label": "Follow-up", "url": lead.get_absolute_url(), "drag": True, "status": "", "hours": 0,
        })
    for items in cards.values():
        items.sort(key=lambda i: i["at"])
    return cards


def calendar(request):
    view = request.GET.get("view", "week")
    shown = read_date(request.GET.get("date"))
    person = person_for(request)
    context = {
        "view": view, "person": person, "people": request.user.people, "kinds": [("followup", "Follow-up"), *Event.Kind.choices],
        "lines": Line.choices, "kind": request.GET.get("kind", ""), "line": request.GET.get("line", ""), "now_date": timezone.localdate(),
    }
    if view == "month":
        first = shown.replace(day=1)
        weeks = months.Calendar().monthdatescalendar(shown.year, shown.month)
        cards = _cards(request, [person], weeks[0][0], weeks[-1][-1])[person.pk]
        context |= {
            "weeks": [[{"date": d, "items": cards[d], "outside": d.month != shown.month} for d in week] for week in weeks],
            "title": f"{shown:%B %Y}", "nav": date_nav("month", first, first.replace(day=months.monthrange(first.year, first.month)[1])),
        }
        return render(request, "desk/month.html", context)
    monday = shown - timedelta(days=shown.weekday())
    days = [monday + timedelta(days=n) for n in range(7)]
    context |= {"title": f"Week of {monday.day} {monday:%B %Y}", "nav": date_nav("week", monday, days[-1]), "days": days}
    if view == "team" and request.user.sees_team:
        rows = []
        people = list(request.user.people)
        found = _cards(request, people, days[0], days[-1])
        for p in people:
            cards = found[p.pk]
            rows.append({
                "person": p, "days": [{"date": d, "items": items, "hours": sum(i["hours"] for i in items if i["kind"] != "leave"),
                                       "leave": any(i["kind"] == "leave" for i in items)} for d, items in cards.items()],
            })
        return render(request, "desk/team_calendar.html", context | {"rows": rows})
    context["view"] = "week"
    cards = _cards(request, [person], days[0], days[-1])[person.pk]
    return render(request, "desk/week.html", context | {"columns": [{"date": d, "items": i} for d, i in cards.items()]})


@require_POST
def move(request):
    """Drag and drop on the calendar: same time, another day."""
    kind, _, pk = request.POST.get("key", "").partition(":")
    try:
        target = date.fromisoformat(request.POST.get("date", ""))
        pk = int(pk)
    except ValueError:
        return HttpResponseBadRequest("Unknown item or date.")

    def shift(moment):
        return timezone.make_aware(datetime.combine(target, timezone.localtime(moment).time()))

    if kind == "lead":
        lead = get_object_or_404(Lead.objects.open().editable_by(request.user), pk=pk)
        lead.next_due = shift(lead.next_due)
        services.save_lead(lead, request.user)
    elif kind == "event":
        event = get_object_or_404(Event, pk=pk)
        if not event.editable_by(request.user):
            raise PermissionDenied
        length = event.end - event.start
        event.start = shift(event.start)
        event.end = event.start + length
        try:
            services.save_event(event, {i.user for i in event.invites.select_related("user")}, request.user)
        except ValidationError as error:
            return HttpResponseBadRequest(" ".join(error.messages))
    else:
        return HttpResponseBadRequest("Unknown item.")
    messages.success(request, f"Moved to {target.day} {target:%B}.")
    return HttpResponse("ok")


@login_not_required
def feed(request, token):
    """A private calendar address; calendar apps cannot sign in, so the token is the key."""
    user = get_object_or_404(User, calendar_token=token, is_active=True)
    since = timezone.now() - timedelta(days=60)
    events = Event.objects.calendar_of(user).filter(end__gte=since)
    text = ics.calendar(ics.entries(events, leads_of(user).filter(next_due__gte=since), settings.BASE_URL))
    return HttpResponse(text, content_type="text/calendar; charset=utf-8")


# --- weekly plan and team --------------------------------------------------


def week_plan(request):
    person = person_for(request)
    shown = read_date(request.GET.get("date"))
    monday = shown - timedelta(days=shown.weekday())
    plan = WeekPlan.objects.filter(user=person, monday=monday).first() or WeekPlan(user=person, monday=monday)
    mine = person == request.user and person.can_create
    form = None
    if mine:
        form = WeekPlanForm(request.POST or None, instance=plan, user=person)
        if request.method == "POST" and form.is_valid():
            form.save()
            messages.success(request, "Your week is saved.")
            return redirect(f"/week-plan/?date={monday}")
    elif request.method == "POST":
        raise PermissionDenied
    return render(request, "desk/week_plan.html", {
        "person": person, "mine": mine, "form": form, "plan": plan if plan.pk else None, "monday": monday,
        "sunday": monday + timedelta(days=6), "results": reports.week_results(person, monday, plan), "people": request.user.people,
        "nav": date_nav("week", monday, monday + timedelta(days=6)),
    })


@only(lambda user: user.sees_team)
def team(request):
    """Everyone's plan for one date, and their week so far."""
    shown = read_date(request.GET.get("date"))
    monday = shown - timedelta(days=shown.weekday())
    plans = {p.user_id: p for p in Plan.objects.filter(date=shown).annotate(
        total=Count("items"), done=Count("items", filter=Q(items__status=PlanItem.Status.DONE)))}
    weeks = {w.user_id: w for w in WeekPlan.objects.filter(monday=monday)}
    overdue = dict(Lead.objects.open().filter(next_due__lt=timezone.now()).values_list("owner").annotate(Count("pk")))
    stale = dict(Lead.objects.stale(timezone.now()).values_list("owner").annotate(Count("pk")))
    people = list(request.user.people)
    done = reports.week_kinds(people, monday)
    rows = [
        {"person": p, "plan": plans.get(p.pk), "overdue": overdue.get(p.pk, 0), "stale": stale.get(p.pk, 0),
         "results": reports.week_results(p, monday, weeks.get(p.pk), done[p.pk])}
        for p in people
    ]
    return render(request, "desk/team.html", {
        "rows": rows, "shown": shown, "monday": monday, "nav": date_nav("day", shown),
    })
