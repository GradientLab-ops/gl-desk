"""Sessions, meetings, tasks and leave."""
from datetime import datetime, time, timedelta

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from .. import ics, services
from ..forms import ActionItemForm, EventForm, MinutesForm, ResponseForm, SessionResultForm
from ..models import Event, Invite, Lead
from .common import read_date, safe_next


def _listing(request, kinds, template):
    show, now = request.GET.get("show", "upcoming"), timezone.now()
    found = Event.objects.visible_to(request.user).filter(kind__in=kinds).select_related("organiser", "trainer", "lead__organisation")
    found = found.prefetch_related("invites__user")
    live = ["tentative", "confirmed"]
    if show == "waiting":
        found = found.filter(status="tentative", end__gte=now)
    elif show == "unclosed":
        found = found.filter(status__in=live, end__lt=now)
    elif show == "past":
        found = found.filter(end__lt=now).order_by("-start")
    else:
        show = "upcoming"
        found = found.filter(end__gte=now).exclude(status="cancelled")
    if request.GET.get("person", "").isdecimal():
        found = found.filter(invites__user=request.GET["person"])
    return render(request, template, {
        "page": Paginator(found, 50).get_page(request.GET.get("page")), "show": show, "people": request.user.people,
        "shows": [("upcoming", "Coming up"), ("waiting", "Not confirmed"), ("unclosed", "Results missing"), ("past", "Past")],
    })


def sessions(request):
    return _listing(request, [Event.Kind.SESSION], "desk/sessions.html")


def meetings(request):
    return _listing(request, [Event.Kind.DIRECTOR, Event.Kind.CLIENT, Event.Kind.INTERNAL], "desk/meetings.html")


def new_event(request, kind):
    if kind not in Event.Kind.values:
        raise Http404
    if not request.user.can_create and kind not in (Event.Kind.TASK, Event.Kind.LEAVE):  # trainers can block their own time
        raise PermissionDenied
    event = Event(kind=kind, organiser=request.user)
    start = (timezone.localtime() + timedelta(days=1)).replace(hour=10, minute=0, second=0)
    if request.GET.get("date"):
        start = timezone.make_aware(datetime.combine(read_date(request.GET["date"]), time(10)))
    initial = {"start": start, "end": start + timedelta(hours=1), "lead": request.GET.get("lead")}
    if kind == Event.Kind.LEAVE:
        initial |= {"title": "Leave", "start": start.replace(hour=0), "end": start.replace(hour=23, minute=59)}
    back = "/calendar/"
    if request.GET.get("lead", "").isdecimal():
        back = f"/leads/{request.GET['lead']}/"
    elif request.GET.get("date"):
        back = f"/?date={read_date(request.GET['date'])}"
    return _event_form(request, event, f"New {event.get_kind_display().lower()}", back, initial)


def edit_event(request, pk):
    event = get_object_or_404(Event.objects.visible_to(request.user), pk=pk)
    if not event.editable_by(request.user):
        raise PermissionDenied
    return _event_form(request, event, f"Edit {event}", event.get_absolute_url(), None)


def _event_form(request, event, title, back, initial):
    form = EventForm(request.POST or None, instance=event, user=request.user, initial=initial)
    if request.method == "POST" and form.is_valid():
        weeks = form.cleaned_data.get("repeat") or 1
        try:
            booked = form.save(commit=False)
            if weeks > 1:
                services.save_series(booked, form.attendees(), request.user, weeks)
            else:
                services.save_event(booked, form.attendees(), request.user)
        except ValidationError as error:
            form.add_error(None, error)
        else:
            extra = f" and the {weeks - 1} weeks after" if weeks > 1 else ""
            messages.success(request, f"{event} is saved for {services.when(event.start)}{extra}.")
            return redirect(event)
    return render(request, "desk/form.html", {"form": form, "title": title, "back": back})


def _answer(request, event, invite):
    form = ResponseForm(request.POST if "response" in request.POST else None, instance=invite)
    if not event.series:
        del form.fields["whole_series"]
    if not form.is_bound or not form.is_valid():
        return form
    d = form.cleaned_data
    events = services.series_from(event) if d.get("whole_series") else [event]
    try:
        with transaction.atomic():
            for n, one in enumerate(events):
                found = Invite.objects.select_related("event__organiser", "user").filter(event=one, user=request.user).first()
                if found:
                    # A better time is for this date only, and the organiser gets one message for the series.
                    services.respond(found, d["response"], d["reason"], d["proposed_start"] if n == 0 else None, tell=n == 0)
    except ValidationError as error:
        form.add_error(None, error)
        return form
    messages.success(request, "Your answer is saved" + (f" for {len(events)} dates." if len(events) > 1 else "."))
    return None


def event_detail(request, pk):
    event = get_object_or_404(
        Event.objects.visible_to(request.user).select_related("lead__contact", "lead__organisation", "lead__stage", "organiser", "parent"), pk=pk
    )
    invite = event.invites.filter(user=request.user).first()
    form = None
    if invite and event.kind in Event.NEEDS_ANSWER and event.is_open and event.end > timezone.now():
        form = _answer(request, event, invite)
        if form is None:
            return redirect(event)
    lead = event.lead if event.lead_id and Lead.objects.visible_to(request.user).filter(pk=event.lead_id).exists() else None
    can_close = event.closable_by(request.user)
    meeting = event.kind in (Event.Kind.DIRECTOR, Event.Kind.CLIENT, Event.Kind.INTERNAL)
    tomorrow = (timezone.localtime() + timedelta(days=1)).replace(hour=17, minute=0)
    return render(request, "desk/event.html", {
        "event": event, "form": form, "lead": lead, "can_edit": event.editable_by(request.user), "can_close": can_close,
        "invites": event.invites.select_related("user"), "invite": invite, "meeting": meeting,
        "started": event.start <= timezone.now(), "client_zone": lead.contact.timezone if lead and lead.contact else None,
        "brief": lead and event.kind == Event.Kind.DIRECTOR, "recent": lead.activities.select_related("user")[:3] if lead else [],
        "see_value": lead and request.user.can_see_value(lead),
        "result_form": SessionResultForm(), "minutes_form": MinutesForm(initial={"minutes": event.minutes}),
        "action_form": ActionItemForm(initial={"due": tomorrow, "owner": request.user}),
        "actions": event.actions.select_related("organiser"), "can_note": _can_note(event, request.user),
        "series_count": len(services.series_from(event)) if event.series else 0,
    })


def _can_note(event, user):
    return event.status != Event.Status.CANCELLED and (
        user.sees_all or event.organiser_id == user.pk or event.invites.filter(user=user).exists()
    )


def _event_for(request, pk):
    return get_object_or_404(Event.objects.visible_to(request.user), pk=pk)


@require_POST
def close_event(request, pk):
    """Mark done. Sessions also need their results."""
    event = _event_for(request, pk)
    if not event.closable_by(request.user):
        raise PermissionDenied
    results = {}
    if event.kind == Event.Kind.SESSION:
        form = SessionResultForm(request.POST)
        if event.start > timezone.now():
            messages.error(request, "This session has not started yet.")
            return redirect(event)
        if not form.is_valid():
            messages.error(request, "Please give the number of students who attended and how it went.")
            return redirect(event)
        results = form.cleaned_data
    services.complete_event(event, request.user, **results)
    messages.success(request, f"{event} is done.")
    return redirect(safe_next(request, event.get_absolute_url()))


@require_POST
def save_minutes(request, pk):
    event = _event_for(request, pk)
    if not _can_note(event, request.user):
        raise PermissionDenied
    form = MinutesForm(request.POST)
    if form.is_valid():
        event.minutes = form.cleaned_data["minutes"]
        event.save(update_fields=["minutes"])
        messages.success(request, "Notes saved.")
    else:
        messages.error(request, "Write the notes first.")
    return redirect(event)


@require_POST
def add_action(request, pk):
    event = _event_for(request, pk)
    if not _can_note(event, request.user):
        raise PermissionDenied
    form = ActionItemForm(request.POST)
    if form.is_valid():
        d = form.cleaned_data
        services.add_task(d["title"], d["owner"], request.user, d["due"], lead=event.lead, parent=event)
        messages.success(request, f"Action item given to {d['owner']}.")
    else:
        messages.error(request, "An action item needs a description, an owner and a due date.")
    return redirect(event)


@require_POST
def cancel_event(request, pk):
    event = _event_for(request, pk)
    if not event.editable_by(request.user):
        raise PermissionDenied
    events = services.series_from(event) if "series" in request.POST else [event]
    note = f" and the {len(events) - 1} later dates" if len(events) > 1 else ""
    with transaction.atomic():
        for n, one in enumerate(events):
            services.cancel_event(one, request.user, tell=n == 0, note=note)
    messages.success(request, f"{event}{note} cancelled. Everyone involved has been told.")
    return redirect(event)


def download_ics(request, pk):
    event = _event_for(request, pk)
    response = HttpResponse(ics.calendar(ics.entries([event], [], settings.BASE_URL)), content_type="text/calendar; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="event-{event.pk}.ics"'
    return response
