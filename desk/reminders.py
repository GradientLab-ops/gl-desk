"""Timed reminders. `tick` queues whatever is due, `send_emails` sends the queue. Both are safe to repeat."""
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.mail import send_mail
from django.db.models import Q
from django.utils import timezone

from . import scrum
from .backup import daily_backup
from .models import Activity, Config, Event, Invite, Lead, Notification, Plan, PlanItem, Stage, User, WeekPlan
from .services import notify, when

DIGEST, EVENING = time(9), time(18, 30)
SESSION_REMINDERS = [timedelta(days=7), timedelta(days=1), timedelta(hours=2)]
MEETING_REMINDERS = [timedelta(days=1), timedelta(minutes=30)]
MEETINGS = [Event.Kind.CLIENT, Event.Kind.DIRECTOR, Event.Kind.INTERNAL]


def working_days_between(start, end):
    # shortcut: Monday to Friday everywhere, add per-country weekends and holidays when the Saudi team needs them.
    return sum((start + timedelta(days=n)).weekday() < 5 for n in range(1, (end - start).days + 1))


def capped(lines, limit=20):
    return lines if len(lines) <= limit else [*lines[:limit], f"and {len(lines) - limit} more"]


def tick(now=None):
    now = now or timezone.now()
    open_leads = Lead.objects.open().select_related("organisation", "owner")

    due = defaultdict(list)
    for lead in open_leads.filter(next_due__gt=now - timedelta(hours=1), next_due__lte=now + timedelta(minutes=15)):
        due[lead.owner, lead.next_due].append(lead)
    # One message per person and due time, so an import with one shared date does not send hundreds.
    for (owner, at), leads in due.items():
        lines = [f"{lead.next_action} ({lead})" for lead in leads]
        notify(
            owner, "\n".join([f"Follow-up due {when(at, owner)}:", *capped(lines)]),
            leads[0].get_absolute_url() if len(leads) == 1 else "/", key=f"due:{owner.pk}:{at.isoformat()}", now=now,
        )

    for user in User.objects.filter(is_active=True):
        tz = ZoneInfo(user.timezone)
        local = timezone.localtime(now, tz)
        today = local.date()
        if DIGEST <= local.time() < time(12):
            notify(user, digest(user, now), "/", key=f"digest:{user.pk}:{today}", now=now)
            tell_manager(user, now, today)
            if today.weekday() == 0 and user.sees_team:
                notify(user, weekly_summary(user, today), "/reports/", key=f"weekly:{user.pk}:{today}", now=now)
        if today.weekday() == 0 and time(10) <= local.time() < time(12) and user.can_create:
            if not WeekPlan.objects.filter(user=user, monday=today).exists():
                notify(user, "Please set your targets for this week.", "/week-plan/", key=f"weekplan:{user.pk}:{today}", now=now)
        plan = Plan.objects.filter(user=user, date=today, evening_update="").first()
        if plan and local.time() >= EVENING:
            left = plan.items.filter(status=PlanItem.Status.PLANNED).count()
            notify(user, f"Please close your day: {left} item(s) still open and no evening update yet.", "/",
                   key=f"evening:{user.pk}:{today}", now=now)

    upcoming = Event.objects.filter(
        status__in=[Event.Status.TENTATIVE, Event.Status.CONFIRMED], start__gt=now, start__lte=now + timedelta(days=7)
    ).select_related("organiser", "trainer")
    for event in upcoming.filter(kind__in=[Event.Kind.SESSION, *MEETINGS]):
        session = event.kind == Event.Kind.SESSION
        passed = [o for o in (SESSION_REMINDERS if session else MEETING_REMINDERS) if event.start - o <= now]
        # Only the nearest reminder counts, and not if the booking itself was made after that moment.
        if not passed or event.start - min(passed) < event.scheduled_at:
            continue
        people = {i.user for i in event.invites.exclude(response=Invite.Response.DECLINED).select_related("user")}
        if session:
            people.add(event.organiser)
        for user in people:
            notify(
                user, f"Reminder: {event} ({event.get_kind_display()}) starts {when(event.start, user)}. {event.place}".strip(),
                event.get_absolute_url(), key=f"event:{event.pk}:{event.start.isoformat()}:{min(passed)}:{user.pk}", now=now,
            )

    unanswered = Invite.objects.filter(
        response=Invite.Response.PENDING, asked_at__lte=now - timedelta(hours=24), event__start__gt=now,
        event__status=Event.Status.TENTATIVE,
    ).select_related("user", "event__organiser")
    for invite in unanswered:
        notify(invite.event.organiser, f"{invite.user} has not answered for 24 hours about {invite.event}.",
               invite.event.get_absolute_url(), key=f"unanswered:{invite.pk}:{invite.asked_at.isoformat()}", now=now)


def digest(user, now):
    tz = ZoneInfo(user.timezone)
    today = timezone.localdate(now, tz)
    midnight = timezone.localtime(now, tz).replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = midnight + timedelta(days=1)
    leads = Lead.objects.open().filter(owner=user, next_due__lt=tomorrow).select_related("organisation").order_by("next_due")
    overdue = [lead for lead in leads if lead.next_due < midnight]
    due = [lead for lead in leads if lead.next_due >= midnight]
    events = Event.objects.calendar_of(user).filter(start__lt=tomorrow, end__gt=midnight)
    parts = [f"Good morning. Your plan for {today:%A %d %B}:"]
    parts += capped([f"OVERDUE since {when(x.next_due, user)}: {x.next_action} ({x})" for x in overdue])
    parts += [f"{timezone.localtime(e.start, tz):%H:%M} {e} ({e.get_kind_display()})" for e in events]
    parts += capped([f"{timezone.localtime(x.next_due, tz):%H:%M} {x.next_action} ({x})" for x in due])
    return "\n".join(parts if len(parts) > 1 else [*parts, "Nothing is due today."])


def weekly_summary(user, monday):
    tz = ZoneInfo(user.timezone)
    start = timezone.make_aware(datetime.combine(monday - timedelta(days=7), time()), tz)
    end = timezone.make_aware(datetime.combine(monday, time()), tz)
    leads = Lead.objects.filter(owner__in=user.people)
    closed = leads.filter(closed_at__gte=start, closed_at__lt=end)
    done = Activity.objects.filter(user__in=user.people, at__gte=start, at__lt=end).values_list("user__first_name", "user__username")
    per_person = Counter(first or email for first, email in done)
    return "\n".join([
        "Last week in numbers:",
        f"New leads: {leads.filter(created__gte=start, created__lt=end).count()}",
        f"Won: {closed.filter(stage__kind=Stage.Kind.WON).count()}, lost: {closed.filter(stage__kind=Stage.Kind.LOST).count()}",
        f"Follow-ups overdue now: {leads.open().filter(next_due__lt=timezone.now()).count()}",
        "Activities logged: " + (", ".join(f"{name} {n}" for name, n in per_person.most_common()) or "none"),
    ])


def tell_manager(manager, now, today):
    team = Lead.objects.open().filter(owner__manager=manager).select_related("organisation", "owner").order_by("next_due")
    lines = []
    for lead in team.filter(next_due__lt=now):
        due = timezone.localdate(lead.next_due, ZoneInfo(lead.owner.timezone))
        if working_days_between(due, today) >= 2:
            lines.append(f"{lead.owner}: {lead.next_action} ({lead}) overdue since {when(lead.next_due, manager)}")
    lines += [f"{lead.owner}: {lead} has had no activity for 14 days" for lead in team.stale(now, days=14)]
    if lines:
        notify(manager, "\n".join([f"Your team has {len(lines)} lead(s) that need attention:", *capped(lines)]),
               "/team/", key=f"team:{manager.pk}:{today}", now=now)


def send_emails(now=None):
    now = now or timezone.now()
    Status = Notification.Email
    Notification.objects.filter(email_status=Status.QUEUED).filter(
        Q(user__is_active=False) | Q(created__lt=now - timedelta(days=2))
    ).update(email_status=Status.FAILED, email_detail="Not sent: too old, or the user was removed")
    for n in Notification.objects.filter(email_status=Status.QUEUED, send_after__lte=now).select_related("user"):
        # Claim the row first, so two reminder processes never send the same email twice.
        claimed = Notification.objects.filter(pk=n.pk, email_status=Status.QUEUED, send_after=n.send_after)
        if not claimed.update(send_after=now + timedelta(minutes=5)):
            continue
        n.send_after = now + timedelta(minutes=5)
        body = f"{n.text}\n\n{settings.BASE_URL}{n.url}" if n.url else n.text
        if n.user.email.endswith("@example.com") and settings.EMAIL_HOST_SET:
            Notification.objects.filter(pk=n.pk).update(email_status=Status.FAILED, email_detail="Not sent: this is a sample person")
            continue
        try:
            send_mail(f"GL Desk: {n.text.splitlines()[0][:80]}", body, None, [n.user.email])
        except Exception as error:  # any mail failure must be logged and retried, never stop the loop
            n.email_attempts += 1
            n.email_detail = str(error)[:300]
            if n.email_attempts >= 3:
                n.email_status = Status.FAILED
        else:
            n.email_status, n.sent_at = Status.SENT, now
            n.email_detail = "" if settings.EMAIL_HOST_SET else "Printed in the terminal, no mail server set"
        n.save(update_fields=["email_status", "email_attempts", "email_detail", "send_after", "sent_at"])


def run_once():
    tick()
    scrum.check()
    send_emails()
    daily_backup()
    Config.load()
    Config.objects.filter(pk=1).update(last_reminder_run=timezone.now())
