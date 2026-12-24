"""Rules that more than one screen or job relies on."""
import re
from datetime import datetime, timedelta
from difflib import get_close_matches
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import STALE_DAYS, AuditLog, Config, Contact, Event, Invite, Lead, Notification, Organisation, PlanItem, Stage, User


def when(moment, user=None):
    local = timezone.localtime(moment, ZoneInfo(user.timezone)) if user else timezone.localtime(moment)
    return local.strftime("%a %d %b, %H:%M")


# --- notifications ---------------------------------------------------------


def after_quiet_hours(user, now):
    start, end = user.quiet_start, user.quiet_end
    if not start or not end or start == end:
        return now
    local = timezone.localtime(now, ZoneInfo(user.timezone))
    t = local.time()
    quiet = start <= t < end if start < end else t >= start or t < end
    if not quiet:
        return now
    day = local.date() + timedelta(days=1 if t >= end else 0)
    return datetime.combine(day, end, ZoneInfo(user.timezone))


def notify(user, text, url="", key=None, urgent=False, now=None):
    """Queue a message; the `remind` command sends the email. Urgent ones ignore quiet hours."""
    now = now or timezone.now()
    if user.is_active:
        Notification.objects.get_or_create(
            key=key or uuid4().hex,
            defaults={
                "user": user, "text": text, "url": url, "created": now,
                "send_after": now if urgent else after_quiet_hours(user, now),
            },
        )


# --- leads -----------------------------------------------------------------

AUDITED = ("owner", "stage", "value", "currency", "expected_close", "next_due")


def _show(value):
    if value is None:
        return ""
    return value.strftime("%d %b %Y %H:%M UTC") if isinstance(value, datetime) else str(value)


def record(actor, subject, old, new):
    """Audit a change that is not about a lead. `old` and `new` are dicts of the same fields."""
    AuditLog.objects.bulk_create(
        AuditLog(actor=actor, subject=subject[:200], field=k[:30], before=_show(old.get(k))[:250], after=_show(v)[:250])
        for k, v in new.items() if old.get(k) != v
    )


@transaction.atomic
def save_lead(lead, actor, tell=True):
    old = Lead.objects.select_related("owner", "stage").filter(pk=lead.pk).first()
    if not lead.stage.closed:
        lead.closed_at = None
    elif not lead.closed_at or (old and old.stage_id != lead.stage_id):
        lead.closed_at = timezone.now()
    lead.save()
    if old:
        AuditLog.objects.bulk_create(
            AuditLog(actor=actor, lead=lead, field=f, before=_show(getattr(old, f)), after=_show(getattr(lead, f)))
            for f in AUDITED
            if getattr(old, f) != getattr(lead, f)
        )
    if tell and lead.owner_id != actor.pk and (not old or old.owner_id != lead.owner_id):
        notify(lead.owner, f"{actor} assigned you the lead {lead}. Next: {lead.next_action or 'none'}.", lead.get_absolute_url())


@transaction.atomic
def log_activity(activity, lead, actor):
    """Save the activity together with the lead's new stage and next step."""
    activity.lead, activity.user = lead, actor
    activity.save()
    lead.last_activity = activity.at
    save_lead(lead, actor)
    PlanItem.objects.filter(
        plan__user=actor, plan__date=timezone.localdate(), lead=lead, status=PlanItem.Status.PLANNED
    ).update(status=PlanItem.Status.DONE)


def _name_key(name):
    words = re.sub(r"[^\w\s]", " ", name.lower()).split()
    return " ".join(w for w in words if w not in {"the", "pvt", "private", "ltd", "limited", "llc", "inc"})


def phone_key(phone):
    digits = re.sub(r"\D", "", phone)
    return digits[-10:] if len(digits) >= 7 else ""


def _site_key(url):
    return re.sub(r"^(https?://)?(www\.)?", "", url.lower().strip()).split("/")[0]


class DuplicateIndex:
    # shortcut: loads every organisation and contact, move to indexed columns past ~20,000 contacts.
    def __init__(self):
        self.names, self.sites, self.phones, self.emails = {}, {}, {}, {}
        for org in Organisation.objects.all():
            self.add(org.name, website=org.website)
        for c in Contact.objects.select_related("organisation"):
            self.add(c.organisation.name, phone=c.phone, email=c.email)

    def add(self, name, phone="", email="", website=""):
        for table, key in (
            (self.names, _name_key(name)), (self.sites, _site_key(website)),
            (self.phones, phone_key(phone)), (self.emails, email.lower()),
        ):
            if key:
                table.setdefault(key, name)

    def find(self, name, phone="", email="", website="", fuzzy=False):
        """Return 'same phone as X' style reasons, empty when nothing matches."""
        found = []
        for table, key, label in (
            (self.phones, phone_key(phone), "same phone as"), (self.emails, email.lower(), "same email as"),
            (self.sites, _site_key(website), "same website as"),
        ):
            if key in table:
                found.append(f"{label} {table[key]}")
        key = _name_key(name)
        close = [key] if key in self.names else get_close_matches(key, self.names, 3, 0.85) if fuzzy else []
        return found + [f"similar name to {self.names[k]}" for k in close]


def rank_leads(user, now, limit=5, leads=None):
    """'What to target next': a plain score with its reasons. The Super Admin sets the points."""
    if leads is None:
        leads = Lead.objects.filter(owner=user).select_related("organisation", "stage", "owner")
    leads = [x for x in leads if x.stage.kind == Stage.Kind.OPEN]
    if not leads:
        return []
    config = Config.load()
    last_order = {}
    for stage in Stage.objects.filter(kind=Stage.Kind.OPEN):
        last_order[stage.line] = max(stage.order, last_order.get(stage.line, 1))
    # shortcut: value is compared with the person's biggest lead in the same currency, so no exchange rates.
    biggest = {}
    for lead in leads:
        biggest[lead.currency] = max(lead.value or 0, biggest.get(lead.currency, 0))
    recent_yes = set(
        Lead.objects.filter(owner=user, activities__positive=True, activities__at__gte=now - timedelta(days=14)).values_list("pk", flat=True)
    )
    tz = ZoneInfo(user.timezone)
    today = timezone.localdate(now, tz)
    ranked = []
    for lead in leads:
        if lead.last_activity < now - timedelta(days=STALE_DAYS):
            continue  # shown in the Revive list instead
        points, why = round(config.stage_points * lead.stage.order / last_order[lead.line]), [str(lead.stage)]
        due = timezone.localdate(lead.next_due, tz)
        if due <= today:
            points += config.due_points
            why.insert(0, "follow-up due today" if due == today else "follow-up overdue")
        if lead.value and user.can_see_value(lead):
            points += round(config.value_points * lead.value / biggest[lead.currency])
            why.append(f"worth {money(lead.value, lead.currency)}")
        if lead.pk in recent_yes:
            points += config.positive_points
            why.append("recent positive response")
        if lead.expected_close and today <= lead.expected_close <= today + timedelta(days=30):
            points += config.close_points
            why.append("expected to close within 30 days")
        if lead.high_priority:
            points += config.priority_points
            why.append("high priority")
        ranked.append({"lead": lead, "points": points, "why": ", ".join(why)})
    return sorted(ranked, key=lambda r: -r["points"])[:limit]


def money(value, currency="INR"):
    """Short amounts: 12.5 L and 1.2 Cr for rupees, 120K and 1.2M elsewhere."""
    steps = [(10_000_000, " Cr"), (100_000, " L")] if currency == "INR" else [(1_000_000, "M"), (1_000, "K")]
    sign = "₹" if currency == "INR" else f"{currency} "
    for size, unit in steps:
        if value >= size:
            return f"{sign}{float(value) / size:.2f}".rstrip("0").rstrip(".") + unit
    return f"{sign}{value:,.0f}"


# --- events ----------------------------------------------------------------


def check_free(event, people):
    """Raise if anyone is already booked or on leave. Tasks and deadlines do not block time."""
    if event.kind in Event.NON_BLOCKING:
        return
    # Postgres: lock everyone's row first so two people cannot double-book the same trainer at once.
    list(User.objects.select_for_update().filter(pk__in=[u.pk for u in people]).order_by("pk"))
    busy = (
        Invite.objects.filter(user__in=people, event__start__lt=event.end, event__end__gt=event.start)
        .exclude(event_id=event.pk)
        .exclude(response=Invite.Response.DECLINED)
        .exclude(event__status=Event.Status.CANCELLED)
        .exclude(event__kind__in=Event.NON_BLOCKING)
        .select_related("user", "event")
    )
    if busy:
        raise ValidationError([
            f"{i.user} is {'on leave' if i.event.kind == Event.Kind.LEAVE else 'busy'} "
            f"from {when(i.event.start)} to {when(i.event.end)}."
            for i in busy
        ])


def refresh_status(event):
    if event.kind not in Event.NEEDS_ANSWER or event.status in (Event.Status.CANCELLED, Event.Status.COMPLETED):
        return
    needed = event.invites.all()
    if event.kind == Event.Kind.SESSION:
        needed = needed.filter(user=event.trainer)
    ok = not needed.exclude(response=Invite.Response.ACCEPTED).exists()
    event.status = Event.Status.CONFIRMED if ok else Event.Status.TENTATIVE
    event.save(update_fields=["status"])


@transaction.atomic
def save_event(event, people, actor, tell=True):
    """Create or change an event: block clashes, reset confirmations, tell everyone affected."""
    old = Event.objects.filter(pk=event.pk).first()
    asks = event.kind in Event.NEEDS_ANSWER
    people = set(people) if asks else set(people) | {event.organiser}
    check_free(event, people)
    changed = old and any(getattr(old, f) != getattr(event, f) for f in ("start", "end", "mode", "place", "title"))
    if not old or changed:
        event.scheduled_at = timezone.now()
    event.save()

    url = event.get_absolute_url()
    ask = " Please accept or decline." if asks else ""
    invites = {i.user: i for i in event.invites.select_related("user")}
    for user in people:
        answer = Invite.Response.PENDING if asks and user != actor else Invite.Response.ACCEPTED
        if user not in invites:
            Invite.objects.create(event=event, user=user, response=answer)
            verb = "assigned you" if event.is_todo else "invited you to"
        elif changed:
            Invite.objects.filter(pk=invites[user].pk).update(
                response=answer, reason="", proposed_start=None, asked_at=timezone.now()
            )
            verb = "changed"
        else:
            continue
        if tell and user != actor:
            notify(user, f"{actor} {verb} {event} ({event.get_kind_display()}), {when(event.start, user)}.{ask}", url, urgent=True)
    for user, invite in invites.items():
        if user not in people:
            invite.delete()
            if user != actor:
                notify(user, f"You are no longer needed for {event}, {when(event.start, user)}.", urgent=True)
    if changed and event.organiser != actor and event.organiser not in people:
        notify(event.organiser, f"{actor} changed {event}. It is now {when(event.start, event.organiser)}.", url, urgent=True)
    refresh_status(event)


@transaction.atomic
def save_series(event, people, actor, weeks):
    """Book the same slot every week. Nothing is saved when any date clashes, and people get one message."""
    event.series = uuid4()
    first_start, first_end = event.start, event.end
    problems = []
    for week in range(weeks):
        copy = Event(**{f.attname: getattr(event, f.attname) for f in Event._meta.concrete_fields if f.name != "id"})
        # Shift the local clock time, so a daylight-saving change does not move the session by an hour.
        copy.start, copy.end = (
            timezone.make_aware(timezone.localtime(m).replace(tzinfo=None) + timedelta(weeks=week)) for m in (first_start, first_end)
        )
        try:
            save_event(copy, people, actor, tell=False)
        except ValidationError as error:
            problems += error.messages
        if week == 0:
            event.pk = copy.pk
    if problems:
        raise ValidationError(problems)
    for user in people:
        if user != actor:
            notify(user, f"{actor} invited you to {event}, {weeks} weekly dates from {when(first_start, user)}. Please accept or decline.",
                   event.get_absolute_url(), urgent=True)


def series_from(event):
    """This event and the later open ones of its weekly series."""
    if not event.series:
        return [event]
    later = Event.objects.filter(series=event.series, start__gte=event.start, status__in=["tentative", "confirmed"])
    return list(later.order_by("start")) or [event]


def add_task(title, owner, actor, due, lead=None, parent=None):
    """A to-do for someone, shown in their day and calendar."""
    task = Event(kind=Event.Kind.TASK, title=title[:200], organiser=owner, start=due, end=due + timedelta(minutes=30), lead=lead, parent=parent)
    task.full_clean(exclude=["organiser"])
    save_event(task, [], actor)
    return task


@transaction.atomic
def complete_event(event, actor, **results):
    """Close an event. A finished session gives the lead's owner a task to sell the next programme."""
    for field, value in results.items():
        setattr(event, field, value)
    event.status = Event.Status.COMPLETED
    event.save()
    PlanItem.objects.filter(event=event, status=PlanItem.Status.PLANNED).update(status=PlanItem.Status.DONE)
    if event.kind == Event.Kind.SESSION and event.lead and not event.lead.stage.closed:
        later = Event.objects.filter(lead=event.lead, kind=Event.Kind.SESSION, status__in=["tentative", "confirmed"]).exists()
        if not later:
            due = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(days=2)
            add_task(f"Renewal: {event}", event.lead.owner, actor, due, lead=event.lead)


@transaction.atomic
def remove_user(user, actor, new_owner):
    """End someone's access, hand over their open leads and free the events they were booked for."""
    user.is_active = False
    user.save()
    for lead in Lead.objects.open().filter(owner=user):
        lead.owner = new_owner
        save_lead(lead, actor, tell=False)
    if new_owner and new_owner != actor:
        notify(new_owner, f"{actor} moved {user}'s open leads to you.", "/leads/")
    booked = user.invites.filter(event__start__gt=timezone.now(), event__status__in=["tentative", "confirmed"])
    for invite in booked.exclude(event__organiser=user).select_related("event__organiser"):
        Invite.objects.filter(pk=invite.pk).update(response=Invite.Response.DECLINED, reason="No longer with the team")
        refresh_status(invite.event)
        notify(invite.event.organiser, f"{user} has left and cannot attend {invite.event}, {when(invite.event.start, invite.event.organiser)}. Please pick someone else.",
               invite.event.get_absolute_url(), urgent=True)


@transaction.atomic
def cancel_event(event, actor, tell=True, note=""):
    event.status = Event.Status.CANCELLED
    event.save(update_fields=["status"])
    for user in {i.user for i in event.invites.select_related("user")} | {event.organiser}:
        if tell and user != actor:
            notify(user, f"{actor} cancelled {event}, {when(event.start, user)}{note}.", event.get_absolute_url(), urgent=True)


@transaction.atomic
def respond(invite, response, reason="", proposed_start=None, tell=True):
    event = invite.event
    if response == Invite.Response.ACCEPTED:
        check_free(event, [invite.user])
    invite.response, invite.reason, invite.proposed_start = response, reason, proposed_start
    invite.save()
    refresh_status(event)
    if tell and event.organiser != invite.user:
        text = f"{invite.user} {invite.get_response_display().lower()} {event}, {when(event.start, event.organiser)}."
        if reason:
            text += f" Reason: {reason}."
        if proposed_start:
            text += f" Proposed instead: {when(proposed_start, event.organiser)}."
        notify(event.organiser, text, event.get_absolute_url(), urgent=True)
