"""Numbers for the dashboards. Every chart is {"title", "note", "rows": [{"label", "value", "text"}]}."""
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count, Q, Sum
from django.utils import timezone

from .models import STALE_DAYS, Activity, AuditLog, Config, Event, Lead, Line, Plan, PlanItem, Stage
from .services import money

MEETING_KINDS = (Activity.Kind.MEETING, Activity.Kind.VISIT, Activity.Kind.DEMO)


def week_kinds(people, monday):
    """{person's id: how many activities of each kind they logged that week}, in one query for everyone."""
    weeks = {p.pk: datetime.combine(monday, time(), ZoneInfo(p.timezone)) for p in people}
    counts = {pk: Counter() for pk in weeks}
    if weeks:
        logged = Activity.objects.filter(user__in=weeks, at__gte=min(weeks.values()), at__lt=max(weeks.values()) + timedelta(days=7))
        for user, kind, at in logged.values_list("user", "kind", "at"):
            if weeks[user] <= at < weeks[user] + timedelta(days=7):
                counts[user][kind] += 1
    return counts


def week_results(person, monday, plan, kinds=None):
    """Planned against actual: [(label, done, target)]."""
    kinds = week_kinds([person], monday)[person.pk] if kinds is None else kinds
    return [
        ("Calls", kinds[Activity.Kind.CALL], plan.calls if plan else 0),
        ("Meetings, visits, demos", sum(kinds[k] for k in MEETING_KINDS), plan.meetings if plan else 0),
        ("Proposals", kinds[Activity.Kind.PROPOSAL], plan.proposals if plan else 0),
    ]


def in_rupees(leads, config, by):
    """{group: rupees} and the currencies that have no rate yet."""
    totals, missing = defaultdict(float), set()
    for lead in leads:
        if lead.value:
            rate = config.rates[lead.currency]
            if rate:
                totals[by(lead)] += float(lead.value) * float(rate)
            else:
                missing.add(lead.currency)
    return totals, missing


def chart(title, pairs, as_money=False, note=""):
    rows = [{"label": str(k or "Not set"), "value": v, "text": money(v) if as_money else f"{v:,}"} for k, v in pairs]
    return {"title": title, "rows": rows, "note": note}


def top(counter, limit=8):
    """Largest first; the tail is folded into 'Other' so nothing silently disappears."""
    ordered = sorted(counter.items(), key=lambda kv: -kv[1])
    rest = sum(v for _, v in ordered[limit:])
    return ordered[:limit] + ([("Other", rest)] if rest else [])


def day_streak(person):
    """Working days in a row, up to today, with the plan closed: nothing left open and an evening update."""
    closed = set(
        Plan.objects.filter(user=person).exclude(evening_update="").exclude(items__status=PlanItem.Status.PLANNED).values_list("date", flat=True)
    )
    day, streak = timezone.localdate(), 0
    if day not in closed:
        day -= timedelta(days=1)  # today is still running
    while day in closed or day.weekday() > 4:
        streak += day in closed
        day -= timedelta(days=1)
    return streak


def sales(user, people, line, since):
    """Pipeline, results and effort for the leads owned by `people`."""
    now, config = timezone.now(), Config.load()
    found = Lead.objects.filter(owner__in=people)
    if line:
        found = found.filter(line=line)
    # shortcut: every lead is read once and counted here, which beats twenty trips to the database; count in SQL again past ~20,000 leads.
    leads = list(found.values_list(
        "pk", "line", "stage__name", "stage__kind", "owner", "organisation__country", "value", "currency", "expected_close", "next_due", "last_activity",
        "created", "closed_at", "source", "lost_reason", named=True,
    ))
    open_leads = [x for x in leads if x.stage__kind in ("open", "hold")]
    won = [x for x in leads if x.stage__kind == "won" and x.closed_at and x.closed_at >= since]
    lost = [x for x in leads if x.stage__kind == "lost" and x.closed_at and x.closed_at >= since]
    new = [x for x in leads if x.created >= since]
    quiet = sum(x.stage__kind == "open" and x.last_activity < now - timedelta(days=STALE_DAYS) for x in leads)
    tiles = [
        ("Open leads", f"{len(open_leads):,}", f"{len(new)} new in this period"),
        ("Won", f"{len(won):,}", f"{len(lost)} lost"),
        ("Win rate", f"{len(won) / (len(won) + len(lost)):.0%}" if won or lost else "No data", "of leads closed in this period"),
        ("Overdue follow-ups", f"{sum(bool(x.next_due and x.next_due < now) for x in open_leads):,}", f"{quiet} quiet for 7 days or more"),
    ]
    by_line = Counter(x.line for x in open_leads)
    charts, missing = [], set()
    if user.sees_own_value:
        values, missing = in_rupees(open_leads, config, lambda x: x.line)
        won_value, _ = in_rupees(won, config, lambda x: x.line)
        tiles.insert(0, ("Open pipeline", money(sum(values.values())), f"{money(sum(won_value.values()))} won in this period"))
        charts.append(chart("Pipeline value by business line", [(Line(k).label, v) for k, v in top(values)], True))
        if user.sees_team:
            countries, _ = in_rupees(open_leads, config, lambda x: x.organisation__country)
            charts.append(chart("Pipeline value by country", top(countries), True))
            owners, _ = in_rupees(open_leads, config, lambda x: x.owner)
            names = {p.pk: str(p) for p in people}
            charts.append(chart("Pipeline value by owner", [(names.get(k, k), v) for k, v in top(owners)], True))
        months, _ = in_rupees([x for x in open_leads if x.expected_close], config, lambda x: x.expected_close.replace(day=1))
        undated = sum(x.value is not None and not x.expected_close for x in open_leads)
        charts.append(chart(
            "Forecast by expected close month", [(f"{m:%b %Y}", v) for m, v in sorted(months.items())[:8]], True,
            f"{undated} open leads with a value have no expected close date." if undated else "",
        ))
    charts.append(chart("Open leads by business line", [(Line(k).label, v) for k, v in top(by_line)]))
    funnel_line = line or (max(by_line, key=by_line.get) if by_line else Line.SERVICES)
    charts.append(conversion([x for x in leads if x.line == funnel_line], funnel_line))
    charts.append(chart("Why leads were lost", top(Counter(Lead.LostReason(x.lost_reason).label for x in lost if x.lost_reason))))
    kinds = dict(Activity.objects.filter(user__in=people, at__gte=since, lead__in=found).order_by().values_list("kind").annotate(Count("pk")))
    charts.append(chart("Activities logged", top({Activity.Kind(k).label: v for k, v in kinds.items()})))
    charts.append(chart("Where new leads came from", top(Counter(x.source for x in new))))
    best = []
    if user.sees_own_value:
        ranked = sorted((x for x in open_leads if x.value is not None), key=lambda x: -float(x.value) * float(config.rates[x.currency] or 0))[:10]
        rows = Lead.objects.select_related("organisation", "stage", "owner").in_bulk([x.pk for x in ranked]) if ranked else {}
        best = [rows[x.pk] for x in ranked if x.pk in rows]
    return {"tiles": tiles, "charts": charts, "months": won_lost(leads), "best": best, "missing": sorted(missing)}


SLIP = timedelta(minutes=5)  # a stage left again this soon was a wrong click, not progress


def conversion(leads, line):
    """How many leads of one business line ever reached each stage, from the stage history."""
    stages = list(Stage.objects.filter(line=line).exclude(kind__in=[Stage.Kind.LOST, Stage.Kind.HOLD]))
    order = {s.name: s.order for s in stages}
    reached = {x.pk: order.get(x.stage__name, 1) for x in leads}
    since = {x.pk: x.created for x in leads}
    for pk, before, at in AuditLog.objects.filter(field="stage", lead__in=reached).order_by("at", "pk").values_list("lead", "before", "at"):
        if at - since[pk] >= SLIP:
            reached[pk] = max(reached[pk], order.get(before, 1))
        since[pk] = at
    pairs = [(s.name, sum(r >= s.order for r in reached.values())) for s in stages]
    result = chart(f"Stages reached: {Line(line).label}", pairs, note="All leads of this line, counted at every stage they got to.")
    total = len(reached)
    for row in result["rows"]:
        row["text"] = f"{row['value']} ({row['value'] / total:.0%})" if total else "0"
    return result


def won_lost(leads, count=6):
    """Wins and losses for the last months, oldest first."""
    first = timezone.localdate().replace(day=1)
    months = []
    for _ in range(count):
        months.insert(0, first)
        first = (first - timedelta(days=1)).replace(day=1)
    found = Counter((timezone.localdate(x.closed_at).replace(day=1), x.stage__kind) for x in leads if x.closed_at and x.stage__kind in ("won", "lost"))
    most = max([found[m, k] for m in months for k in ("won", "lost")] + [1])
    return [
        {"label": f"{m:%b}", "won": found[m, "won"], "lost": found[m, "lost"],
         "won_height": found[m, "won"] * 100 // most, "lost_height": found[m, "lost"] * 100 // most}
        for m in months
    ]


def team_rows(people, since):
    """One line of workload and effort per person."""
    now = timezone.now()

    def count(query, field):
        return dict(query.order_by().values_list(field).annotate(Count("pk")))

    is_open = Q(stage__kind__in=["open", "hold"])
    leads = {row.pop("owner"): row for row in Lead.objects.filter(owner__in=people).order_by().values("owner").annotate(
        open=Count("pk", filter=is_open), overdue=Count("pk", filter=is_open & Q(next_due__lt=now)),
        stale=Count("pk", filter=Q(stage__kind="open", last_activity__lt=now - timedelta(days=STALE_DAYS))),
        won=Count("pk", filter=Q(stage__kind="won", closed_at__gte=since)),
    )}
    none = {"open": 0, "overdue": 0, "stale": 0, "won": 0}
    acts = count(Activity.objects.filter(user__in=people, at__gte=since), "user")
    plans = count(Plan.objects.filter(user__in=people, date__gte=timezone.localdate(since)), "user")
    items = PlanItem.objects.filter(plan__user__in=people, plan__date__gte=timezone.localdate(since))
    done = {u: (d, t) for u, d, t in items.order_by().values_list("plan__user").annotate(done=Count("pk", filter=Q(status="done")), all=Count("pk"))}
    return [
        {"person": p, **leads.get(p.pk, none),
         "activities": acts.get(p.pk, 0), "plans": plans.get(p.pk, 0),
         "completion": round(done[p.pk][0] * 100 / done[p.pk][1]) if p.pk in done else None}
        for p in people
    ]


def training(events, since):
    """Sessions in `events`: what is coming, who delivers and how well attended they were."""
    now = timezone.now()
    sessions = events.filter(kind=Event.Kind.SESSION).exclude(status=Event.Status.CANCELLED)
    recent = sessions.filter(start__gte=since)
    done = recent.filter(status=Event.Status.COMPLETED)
    waiting = Q(status__in=["tentative", "confirmed"])
    n = sessions.aggregate(
        coming=Count("pk", filter=Q(start__gte=now)), unsure=Count("pk", filter=Q(start__gte=now, status=Event.Status.TENTATIVE)),
        done=Count("pk", filter=Q(start__gte=since, status=Event.Status.COMPLETED)), open=Count("pk", filter=Q(end__lt=now) & waiting),
    )
    rated = done.filter(expected_students__gt=0, attendance__isnull=False).aggregate(a=Sum("attendance"), e=Sum("expected_students"))
    tiles = [
        ("Coming up", n["coming"], "sessions booked"),
        ("Waiting for a trainer", n["unsure"], "not confirmed yet"),
        ("Delivered", n["done"], "in this period"),
        ("Attendance", f"{rated['a'] / rated['e']:.0%}" if rated["e"] else "No data", "of expected students"),
        ("Results missing", n["open"], "past sessions not closed"),
    ]
    listed = list(recent.select_related("trainer", "lead__organisation"))
    trainers = Counter(str(e.trainer) for e in listed)
    colleges = Counter(e.lead.organisation.name for e in listed if e.lead)
    return {
        "tiles": tiles,
        "charts": [chart("Sessions by trainer", top(trainers)), chart("Sessions by college", top(colleges))],
        "feedback": done.exclude(feedback="").select_related("trainer", "lead__organisation").order_by("-start")[:10],
    }
