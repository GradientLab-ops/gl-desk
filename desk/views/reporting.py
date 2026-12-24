from datetime import timedelta

from django.shortcuts import render
from django.utils import timezone

from .. import reports
from ..models import Event, Line, User
from .common import excel

PERIODS = [(30, "Last 30 days"), (90, "Last 90 days"), (180, "Last 6 months"), (365, "Last 12 months")]


def _data(request):
    user, get = request.user, request.GET.get
    days = int(get("days")) if get("days") in {str(d) for d, _ in PERIODS} else 90
    since = timezone.now() - timedelta(days=days)
    line = get("line") if get("line") in Line.values else ""
    people = user.people
    if get("owner", "").isdecimal():
        people = people.filter(pk=get("owner"))
    tabs = []
    if user.can_create:
        tabs.append(("sales", "Sales"))
    if user.sees_team:
        tabs.append(("team", "Team"))
    tabs.append(("training", "Training"))
    tab = get("tab") if get("tab") in dict(tabs) else tabs[0][0]
    context = {
        "tabs": tabs, "tab": tab, "periods": PERIODS, "days": days, "lines": Line.choices, "line": line, "people": user.people,
        "owner": get("owner", ""), "period": dict(PERIODS)[days],
    }
    if tab == "sales":
        context |= reports.sales(user, list(people), line, since)
        if not user.sees_team:
            context["tiles"].append(("Day streak", reports.day_streak(user), "working days planned and closed in a row"))
    elif tab == "team":
        context["rows"] = reports.team_rows(list(people), since)
    else:
        events = Event.objects.visible_to(user)
        if get("owner", "").isdecimal():
            events = events.filter(trainer__in=User.objects.filter(pk=get("owner")))
        if line:
            events = events.filter(lead__line=line)
        context |= reports.training(events, since)
    return context


def dashboard(request):
    data = _data(request)
    if request.GET.get("export") == "excel" and request.user.sees_all:
        sheets = []
        if data["tab"] == "team":
            keys = ["open", "overdue", "stale", "won", "activities", "plans", "completion"]
            header = ["Person", "Open leads", "Overdue", "Quiet", "Won", "Activities", "Days planned", "Plan items done %"]
            sheets.append(("Team", header, [[str(r["person"]), *(r[k] for k in keys)] for r in data["rows"]]))
        else:
            sheets.append(("Summary", ["Measure", "Value", "Note"], data["tiles"]))
            for chart in data["charts"]:
                title = "".join(c for c in chart["title"] if c not in "[]:*?/\\")
                sheets.append((title, ["Group", "Value"], [[r["label"], r["value"]] for r in chart["rows"]]))
            if data["tab"] == "sales":
                sheets.append(("Won and lost", ["Month", "Won", "Lost"], [[m["label"], m["won"], m["lost"]] for m in data["months"]]))
        return excel(f"gl-desk-{data['tab']}", sheets)
    return render(request, "desk/dashboard.html", data)
