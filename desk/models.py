import re
from datetime import timedelta
from functools import cached_property
from uuid import uuid4
from zoneinfo import available_timezones

from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

STALE_DAYS = 7


def validate_timezone(value):
    if value not in available_timezones():
        raise ValidationError("Use a time zone name such as Asia/Kolkata or Asia/Dubai.")


class User(AbstractUser):
    """Roles are Django groups, so one person can hold several. Super Admin is is_superuser."""

    username = models.EmailField("email", unique=True)
    timezone = models.CharField(max_length=50, default="Asia/Kolkata", validators=[validate_timezone])
    quiet_start = models.TimeField("Quiet hours start", null=True, blank=True)
    quiet_end = models.TimeField("Quiet hours end", null=True, blank=True)
    manager = models.ForeignKey("self", models.SET_NULL, null=True, blank=True, related_name="reports")
    designation = models.CharField(max_length=100, blank=True)
    calendar_token = models.UUIDField(default=uuid4, db_index=True, editable=False)
    totp_secret = models.CharField(max_length=40, blank=True, editable=False)
    totp_on = models.BooleanField(default=False, editable=False)
    totp_last_step = models.BigIntegerField(default=0, editable=False)  # a code works once

    REQUIRED_FIELDS = []

    def save(self, *args, **kwargs):
        self.username = self.email = self.username.lower()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.get_full_name() or self.username

    @property
    def initials(self):
        parts = str(self).replace("@", " ").split()
        return "".join(p[0] for p in parts[:2]).upper()

    @property
    def tint(self):
        """Colour of this person's avatar, the same everywhere."""
        return (self.pk or 0) % 6

    @property
    def role_names(self):
        return [*(["Super Admin"] if self.is_superuser else []), *sorted(self.roles)]

    @cached_property
    def roles(self):
        return set(self.groups.values_list("name", flat=True))

    @property
    def sees_all(self):
        return self.is_superuser or "Director" in self.roles

    @property
    def is_lead_manager(self):
        return "Manager" in self.roles

    @property
    def can_create(self):
        return self.sees_all or bool(self.roles & {"Manager", "Employee", "Consultant"})

    @property
    def can_import(self):
        return self.sees_all or bool(self.roles & {"Manager", "Employee"})

    @property
    def sees_team(self):
        return self.sees_all or self.is_lead_manager

    @property
    def sees_own_value(self):
        return self.sees_team or "Employee" in self.roles

    @cached_property
    def people(self):
        """Active users whose plans and calendars this person may see."""
        users = User.objects.filter(is_active=True).order_by("first_name", "username")
        if self.sees_all:
            return users
        # shortcut: a team is direct reports only, walk the tree when managers manage managers.
        return users.filter(Q(pk=self.pk) | Q(manager=self)) if self.is_lead_manager else users.filter(pk=self.pk)

    def can_see_value(self, lead):
        if self.sees_all:
            return True
        if self.is_lead_manager and (lead.owner_id == self.pk or lead.owner.manager_id == self.pk):
            return True
        return "Employee" in self.roles and lead.owner_id == self.pk


class Line(models.TextChoices):
    SERVICES = "services", "Software and AI services"
    TRAINING = "training", "School of Gradient Lab"
    RADAR = "radar", "Job Radar"


class Stage(models.Model):
    class Kind(models.TextChoices):
        OPEN = "open"
        HOLD = "hold", "On hold"
        WON = "won"
        LOST = "lost"

    line = models.CharField("business line", max_length=10, choices=Line)
    name = models.CharField(max_length=60)
    order = models.PositiveSmallIntegerField()
    kind = models.CharField(max_length=5, choices=Kind, default=Kind.OPEN)

    class Meta:
        ordering = ["line", "order"]
        constraints = [models.UniqueConstraint(fields=["line", "name"], name="unique_stage")]

    def __str__(self):
        return self.name

    @property
    def tone(self):
        """Colour of this stage: its place in the pipeline while open, otherwise how it ended."""
        return f"g{min(max(self.order, 1), 8)}" if self.kind == self.Kind.OPEN else self.kind

    @property
    def closed(self):
        return self.kind in (self.Kind.WON, self.Kind.LOST)


class OrganisationQuerySet(models.QuerySet):
    def visible_to(self, user):
        return self if user.sees_all else self.filter(pk__in=Lead.objects.visible_to(user).values("organisation"))

    def editable_by(self, user):
        return self if user.sees_all else self.filter(pk__in=Lead.objects.editable_by(user).values("organisation"))


class Organisation(models.Model):
    name = models.CharField(max_length=200)
    type = models.CharField(max_length=60, blank=True, help_text="College, government, company…")
    industry = models.CharField(max_length=60, blank=True)
    city = models.CharField(max_length=60, blank=True)
    country = models.CharField(max_length=60, default="India")
    website = models.URLField(blank=True)
    departments = models.CharField(max_length=200, blank=True)
    student_strength = models.PositiveIntegerField(null=True, blank=True)
    years_targeted = models.CharField(max_length=60, blank=True)
    placement_officer = models.CharField(max_length=100, blank=True)

    objects = OrganisationQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("organisation", args=[self.pk])


class CollegeQuerySet(models.QuerySet):
    def visible_to(self, user):
        return self if user.can_create else self.none()

    def with_leads(self):
        # Everyone sees that a lead exists, so two people do not call the same college. Whose it is stays private.
        return self.annotate(has_lead=models.Exists(Lead.objects.filter(organisation=models.OuterRef("organisation"))))

    def matching(self, q):
        """Every word has to appear somewhere, so "malla reddy medchal" works."""
        found = self
        for word in re.findall(r"[^\s,–-]+", q):
            found = found.filter(
                Q(name__icontains=word) | Q(code__iexact=word) | Q(group__icontains=word) | Q(area__icontains=word) | Q(city__icontains=word)
                | Q(district__icontains=word) | Q(programmes__icontains=word)
            )
        return found


class College(models.Model):
    """A row of the college spreadsheet. The sheet is the source, so it is only changed by a sync (desk/colleges.py)."""

    class Priority(models.TextChoices):
        P1 = "P1", "P1"
        P2 = "P2", "P2"
        P3 = "P3", "P3"

    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=200)
    category = models.CharField(max_length=80, blank=True)
    group = models.CharField(max_length=80, blank=True)
    district = models.CharField(max_length=60, blank=True)
    city = models.CharField(max_length=60, blank=True)
    area = models.CharField(max_length=60, blank=True)
    zone = models.CharField(max_length=40, blank=True)
    distance = models.FloatField(null=True, blank=True)  # km from the centre of Hyderabad
    autonomous = models.BooleanField(default=False)
    naac = models.CharField(max_length=10, blank=True)
    intake = models.PositiveIntegerField(null=True, blank=True)
    cs_intake = models.PositiveIntegerField(null=True, blank=True)
    ai_intake = models.PositiveIntegerField(null=True, blank=True)
    has_ai = models.BooleanField(default=False)  # offers a programme in AI, ML or data science
    programmes = models.TextField(blank=True)
    website = models.URLField(blank=True)
    map_url = models.URLField(max_length=600, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    product = models.CharField(max_length=200, blank=True)
    points = models.PositiveSmallIntegerField(null=True, blank=True)
    score = models.PositiveSmallIntegerField(null=True, blank=True)
    priority = models.CharField(max_length=2, choices=Priority, blank=True)
    data = models.JSONField(default=dict)  # every column of the row: {"41e": [heading, text]}
    organisation = models.ForeignKey(Organisation, models.SET_NULL, null=True, blank=True, related_name="colleges")
    synced = models.DateTimeField()

    objects = CollegeQuerySet.as_manager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("college", args=[self.pk])

    @property
    def place(self):
        return ", ".join(dict.fromkeys(x for x in (self.area, self.district) if x))


def whatsapp_number(phone, in_india):
    """Number for a wa.me link. It needs a country code; a plain 10-digit number in India gets 91."""
    digits = "".join(c for c in phone if c.isdigit())
    if phone.strip().startswith("+"):
        return digits
    return f"91{digits}" if len(digits) == 10 and in_india else ""


class Contact(models.Model):
    organisation = models.ForeignKey(Organisation, models.CASCADE, related_name="contacts")
    name = models.CharField(max_length=100)
    designation = models.CharField(max_length=100, blank=True)
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    preferred_channel = models.CharField(
        max_length=10, blank=True, choices=[("call", "Call"), ("whatsapp", "WhatsApp"), ("email", "Email")]
    )
    timezone = models.CharField("time zone", max_length=50, default="Asia/Kolkata", validators=[validate_timezone])

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.designation})" if self.designation else self.name

    @property
    def whatsapp(self):
        return whatsapp_number(self.phone, self.organisation.country == "India")


class FreelancerQuerySet(models.QuerySet):
    def visible_to(self, user):
        return self if user.can_create else self.none()

    def matching(self, q):
        found = self
        for word in q.split():
            found = found.filter(Q(name__icontains=word) | Q(skills__icontains=word) | Q(city__icontains=word) | Q(notes__icontains=word) | Q(phone__icontains=word))
        return found


class Freelancer(models.Model):
    """An outside trainer the team can call for a subject. Trainers who work here are users with the Trainer role."""

    class Status(models.TextChoices):
        ASK = "ask", "Not asked yet"
        FREE = "free", "Available"
        BUSY = "busy", "Not available"

    name = models.CharField(max_length=100)
    skills = models.CharField(max_length=300, help_text="Separate them with commas, such as Azure, DevOps, Cyber security.")
    status = models.CharField("availability", max_length=4, choices=Status, default=Status.ASK)
    backup = models.BooleanField("Backup, to call when the first choice cannot come", default=False)
    phone = models.CharField(max_length=30, blank=True)
    email = models.EmailField(blank=True)
    city = models.CharField(max_length=60, blank=True)
    mode = models.CharField("teaches", max_length=9, blank=True, choices=[("both", "Online and in person"), ("online", "Online only"), ("in_person", "In person only")])
    rate = models.CharField(max_length=60, blank=True, help_text="Such as ₹8,000 a day. Only managers, directors and the Super Admin see it.")
    profile = models.URLField("LinkedIn or website", blank=True)
    notes = models.TextField(blank=True, help_text="Who recommended them, what they taught before, how it went.")
    added_by = models.ForeignKey(User, models.SET_NULL, null=True, editable=False, related_name="+")
    updated = models.DateTimeField(auto_now=True)

    objects = FreelancerQuerySet.as_manager()

    class Meta:
        ordering = ["backup", "name"]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return f"{reverse('trainers')}#t{self.pk}"

    @property
    def skill_list(self):
        return list(dict.fromkeys(s.strip() for s in self.skills.split(",") if s.strip()))

    @property
    def whatsapp(self):
        return whatsapp_number(self.phone, True)


class LeadQuerySet(models.QuerySet):
    def matching(self, q):
        return self.filter(
            Q(organisation__name__icontains=q) | Q(organisation__city__icontains=q) | Q(service__icontains=q)
            | Q(tags__icontains=q) | Q(contact__name__icontains=q)
        )

    def open(self):
        return self.filter(stage__kind__in=[Stage.Kind.OPEN, Stage.Kind.HOLD])

    def stale(self, now, days=STALE_DAYS):
        return self.filter(stage__kind=Stage.Kind.OPEN, last_activity__lt=now - timedelta(days=days))

    def editable_by(self, user):
        if user.sees_all:
            return self
        q = Q(owner=user) | Q(shared_with=user)
        if user.is_lead_manager:
            q |= Q(owner__manager=user)
        return self.filter(pk__in=Lead.objects.filter(q).values("pk"))

    def visible_to(self, user):
        if user.sees_all:
            return self
        linked = Event.objects.filter(kind=Event.Kind.SESSION, invites__user=user, lead__isnull=False)
        return self.filter(
            Q(pk__in=Lead.objects.editable_by(user).values("pk")) | Q(pk__in=linked.values("lead"))
        )


class LiveLeads(models.Manager.from_queryset(LeadQuerySet)):
    def get_queryset(self):
        return super().get_queryset().filter(deleted=False)


class Lead(models.Model):
    class Currency(models.TextChoices):
        INR = "INR", "INR"
        AED = "AED", "AED"
        SAR = "SAR", "SAR"
        USD = "USD", "USD"

    class LostReason(models.TextChoices):
        BUDGET = "budget"
        TIMING = "timing"
        COMPETITOR = "competitor"
        NO_RESPONSE = "no_response", "No response"
        NOT_A_FIT = "not_a_fit", "Not a fit"
        OTHER = "other"

    organisation = models.ForeignKey(Organisation, models.PROTECT, related_name="leads")
    contact = models.ForeignKey(Contact, models.SET_NULL, null=True, blank=True)
    line = models.CharField("business line", max_length=10, choices=Line)
    service = models.CharField("service or programme", max_length=200, blank=True)
    value = models.DecimalField(
        "estimated value", max_digits=14, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)]
    )
    currency = models.CharField(max_length=3, choices=Currency, default=Currency.INR)
    expected_close = models.DateField(null=True, blank=True)
    source = models.CharField(max_length=100, help_text="Referral, website, event…")
    owner = models.ForeignKey(User, models.PROTECT, related_name="leads")
    shared_with = models.ManyToManyField(User, blank=True, related_name="shared_leads")
    stage = models.ForeignKey(Stage, models.PROTECT)
    high_priority = models.BooleanField(default=False)
    tags = models.CharField(max_length=200, blank=True)
    next_action = models.CharField(max_length=200, blank=True)
    next_due = models.DateTimeField("next action due", null=True, blank=True)
    lost_reason = models.CharField(max_length=12, choices=LostReason, blank=True)
    last_activity = models.DateTimeField(default=timezone.now, editable=False)
    created = models.DateTimeField(auto_now_add=True)
    closed_at = models.DateTimeField(null=True, blank=True, editable=False)
    deleted = models.BooleanField(default=False, editable=False)

    objects = LiveLeads()
    with_deleted = models.Manager()

    def __str__(self):
        return f"{self.organisation} · {self.service or self.get_line_display()}"

    def get_absolute_url(self):
        return reverse("lead", args=[self.pk])

    @property
    def is_overdue(self):
        return bool(self.next_due and self.next_due < timezone.now())

    @property
    def is_stale(self):
        return self.stage.kind == Stage.Kind.OPEN and self.last_activity < timezone.now() - timedelta(days=STALE_DAYS)

    def clean(self):
        if not self.stage_id:
            return
        if self.stage.line != self.line:
            raise ValidationError({"stage": "That stage belongs to another business line."})
        if self.stage.kind != Stage.Kind.LOST:
            self.lost_reason = ""
        elif not self.lost_reason:
            raise ValidationError({"lost_reason": "Say why this lead was lost."})
        if self.stage.closed:
            self.next_action, self.next_due = "", None
            return
        errors = {}
        if not self.next_action:
            errors["next_action"] = "An open lead needs a next action."
        if not self.next_due:
            hold = self.stage.kind == Stage.Kind.HOLD
            errors["next_due"] = "Set the date to revisit this lead." if hold else "An open lead needs a next date."
        if errors:
            raise ValidationError(errors)


class Activity(models.Model):
    class Kind(models.TextChoices):
        CALL = "call"
        EMAIL = "email"
        WHATSAPP = "whatsapp", "WhatsApp"
        MEETING = "meeting"
        VISIT = "visit"
        DEMO = "demo"
        PROPOSAL = "proposal"
        NOTE = "note"

    lead = models.ForeignKey(Lead, models.CASCADE, related_name="activities")
    user = models.ForeignKey(User, models.PROTECT)
    at = models.DateTimeField(default=timezone.now, editable=False)
    kind = models.CharField("what happened", max_length=10, choices=Kind, default=Kind.CALL)
    outcome = models.CharField(max_length=200)
    positive = models.BooleanField("They responded positively", default=False)
    notes = models.TextField(blank=True)
    attachment = models.FileField(upload_to="activities/%Y/%m/", blank=True)

    class Meta:
        ordering = ["-at"]


class EventQuerySet(models.QuerySet):
    def calendar_of(self, user):
        """What this person has on: everything they organise or have not declined."""
        going = Invite.objects.filter(user=user).exclude(response=Invite.Response.DECLINED)
        return self.filter(Q(organiser=user) | Q(pk__in=going.values("event"))).exclude(status=Event.Status.CANCELLED)

    def visible_to(self, user):
        if user.sees_all:
            return self
        return self.filter(
            Q(organiser__in=user.people) | Q(pk__in=Invite.objects.filter(user__in=user.people).values("event"))
        )


class Event(models.Model):
    class Kind(models.TextChoices):
        CLIENT = "client", "Client meeting"
        DIRECTOR = "director", "Director meeting"
        SESSION = "session", "Training session"
        INTERNAL = "internal", "Internal meeting"
        TASK = "task", "Task"
        DEADLINE = "deadline", "Deadline"
        LEAVE = "leave", "Leave"

    class Status(models.TextChoices):
        TENTATIVE = "tentative"
        CONFIRMED = "confirmed"
        COMPLETED = "completed"
        CANCELLED = "cancelled"

    NEEDS_ANSWER = (Kind.SESSION, Kind.DIRECTOR)
    NON_BLOCKING = (Kind.TASK, Kind.DEADLINE)

    kind = models.CharField(max_length=10, choices=Kind)
    title = models.CharField(max_length=200)
    organiser = models.ForeignKey(User, models.PROTECT, related_name="organised")
    start = models.DateTimeField()
    end = models.DateTimeField()
    scheduled_at = models.DateTimeField(default=timezone.now, editable=False)
    lead = models.ForeignKey(Lead, models.SET_NULL, null=True, blank=True, related_name="events")
    mode = models.CharField(max_length=10, choices=[("online", "Online"), ("in_person", "In person")], default="online")
    place = models.CharField("link or venue", max_length=300, blank=True)
    notes = models.TextField("agenda and notes", blank=True)
    status = models.CharField(max_length=10, choices=Status, default=Status.CONFIRMED, editable=False)
    trainer = models.ForeignKey(User, models.PROTECT, null=True, blank=True, related_name="+", verbose_name="lead trainer")
    backup_trainer = models.ForeignKey(User, models.PROTECT, null=True, blank=True, related_name="+")
    expected_students = models.PositiveIntegerField(null=True, blank=True)
    materials = models.CharField(max_length=300, blank=True)
    questions = models.TextField("open questions for the director", blank=True)
    minutes = models.TextField("meeting notes", blank=True, editable=False)
    attendance = models.PositiveIntegerField("students who attended", null=True, blank=True, editable=False)
    feedback = models.TextField(blank=True, editable=False)
    issues = models.TextField(blank=True, editable=False)
    series = models.UUIDField(null=True, blank=True, editable=False)
    parent = models.ForeignKey("self", models.CASCADE, null=True, blank=True, editable=False, related_name="actions")

    objects = EventQuerySet.as_manager()

    class Meta:
        ordering = ["start"]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("event", args=[self.pk])

    @property
    def is_todo(self):
        return self.kind in self.NON_BLOCKING

    @property
    def is_open(self):
        return self.status in (self.Status.TENTATIVE, self.Status.CONFIRMED)

    def closable_by(self, user):
        """Who may mark it done: the organiser's side, and the people who did the work."""
        if not self.is_open or self.kind == self.Kind.LEAVE:
            return False
        if self.editable_by(user):
            return True
        return user.pk == self.trainer_id if self.kind == self.Kind.SESSION else self.invites.filter(user=user).exists()

    def editable_by(self, user):
        return self.status in (self.Status.TENTATIVE, self.Status.CONFIRMED) and (
            user.sees_all or self.organiser_id == user.pk
            or (user.is_lead_manager and self.organiser.manager_id == user.pk)
        )

    def clean(self):
        if self.start and self.end and self.end <= self.start:
            raise ValidationError({"end": "The end must be after the start."})


class Invite(models.Model):
    class Response(models.TextChoices):
        PENDING = "pending"
        ACCEPTED = "accepted"
        DECLINED = "declined"

    event = models.ForeignKey(Event, models.CASCADE, related_name="invites")
    user = models.ForeignKey(User, models.CASCADE, related_name="invites")
    response = models.CharField(max_length=8, choices=Response, default=Response.PENDING)
    reason = models.CharField(max_length=200, blank=True)
    proposed_start = models.DateTimeField("or propose another time", null=True, blank=True)
    asked_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["event", "user"], name="one_invite_per_person")]


class Plan(models.Model):
    user = models.ForeignKey(User, models.CASCADE, related_name="plans")
    date = models.DateField()
    evening_update = models.TextField(blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "date"], name="one_plan_per_day")]


class PlanItem(models.Model):
    class Status(models.TextChoices):
        PLANNED = "planned"
        DONE = "done"
        MOVED = "moved"
        DROPPED = "dropped"

    plan = models.ForeignKey(Plan, models.CASCADE, related_name="items")
    text = models.CharField(max_length=300)
    lead = models.ForeignKey(Lead, models.SET_NULL, null=True, blank=True)
    event = models.ForeignKey(Event, models.SET_NULL, null=True, blank=True)
    status = models.CharField(max_length=7, choices=Status, default=Status.PLANNED)
    reason = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["pk"]


class WeekPlan(models.Model):
    user = models.ForeignKey(User, models.CASCADE, related_name="week_plans")
    monday = models.DateField()
    calls = models.PositiveSmallIntegerField(default=0)
    meetings = models.PositiveSmallIntegerField("meetings, visits and demos", default=0)
    proposals = models.PositiveSmallIntegerField(default=0)
    leads = models.ManyToManyField(Lead, blank=True, verbose_name="priority leads")
    review = models.TextField("how the week went", blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "monday"], name="one_plan_per_week")]


class TargetList(models.Model):
    name = models.CharField(max_length=120)
    assignee = models.ForeignKey(User, models.PROTECT, related_name="target_lists")
    created_by = models.ForeignKey(User, models.PROTECT, related_name="+")
    created = models.DateTimeField(default=timezone.now)
    due = models.DateField()
    leads = models.ManyToManyField(Lead, related_name="target_lists")

    class Meta:
        ordering = ["-due", "name"]

    def __str__(self):
        return self.name


class SavedView(models.Model):
    """One person's own set of filters on the leads page."""

    user = models.ForeignKey(User, models.CASCADE, related_name="views")
    name = models.CharField(max_length=40)
    query = models.CharField(max_length=500)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Config(models.Model):
    """One row of settings the Super Admin can change."""

    due_points = models.PositiveSmallIntegerField("follow-up due today or overdue", default=30)
    stage_points = models.PositiveSmallIntegerField("stage close to closing, up to", default=20)
    value_points = models.PositiveSmallIntegerField("estimated value, up to", default=20)
    positive_points = models.PositiveSmallIntegerField("recent positive response", default=15)
    close_points = models.PositiveSmallIntegerField("expected close within 30 days", default=10)
    priority_points = models.PositiveSmallIntegerField("marked high priority", default=5)
    aed_rate = models.DecimalField("1 AED in INR", max_digits=9, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(0)])
    sar_rate = models.DecimalField("1 SAR in INR", max_digits=9, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(0)])
    usd_rate = models.DecimalField("1 USD in INR", max_digits=9, decimal_places=4, null=True, blank=True, validators=[MinValueValidator(0)])
    last_reminder_run = models.DateTimeField(null=True, editable=False)
    scrum_checked = models.DateTimeField(null=True, editable=False)
    scrum_error = models.CharField(max_length=200, blank=True, editable=False)
    scrum_skipped = models.JSONField(default=list, editable=False)  # Drive IDs of deleted calls, never read again

    @classmethod
    def load(cls):
        return cls.objects.get_or_create(pk=1)[0]

    @property
    def rates(self):
        return {"INR": 1, "AED": self.aed_rate, "SAR": self.sar_rate, "USD": self.usd_rate}


class ScrumQuerySet(models.QuerySet):
    def visible_to(self, user):
        return self if user.is_superuser else self.filter(status=Scrum.Status.CONFIRMED)


class Scrum(models.Model):
    """One day's scrum call. `original` and `transcript` are what Google Meet wrote, for the Super Admin only."""

    class Status(models.TextChoices):
        DRAFT = "draft", "To check"
        CONFIRMED = "confirmed", "Shared"
        HIDDEN = "hidden", "Hidden"

    date = models.DateField(unique=True)
    status = models.CharField(max_length=9, choices=Status, default=Status.DRAFT, editable=False)
    summary = models.TextField()
    key_points = models.TextField(blank=True, help_text="One on each line.")
    decisions = models.TextField(blank=True, help_text="One on each line.")
    actions = models.TextField("tasks", blank=True, help_text="One on each line. Each gets its own “Add to tomorrow” button.")
    original = models.TextField(blank=True, editable=False)
    transcript = models.TextField(blank=True, editable=False)
    files = models.JSONField(default=list, editable=False)  # Drive IDs already read

    objects = ScrumQuerySet.as_manager()

    class Meta:
        ordering = ["-date"]

    def __str__(self):
        return f"Scrum call, {self.label}"

    def get_absolute_url(self):
        return reverse("scrum", args=[self.pk])

    @property
    def label(self):
        return f"{self.date.day} {self.date:%B}"

    def lines(self, field):
        # cut to what ScrumTask.text holds, so an item and the task made from it always match
        return [line.strip()[:500] for line in getattr(self, field).splitlines() if line.strip()]

    @property
    def key_point_lines(self):
        return self.lines("key_points")

    @property
    def action_lines(self):
        return self.lines("actions")

    @property
    def decision_lines(self):
        return self.lines("decisions")


class ScrumTask(models.Model):
    """An item someone put on a person's list. It becomes an Event, and so shows in calendars, only once accepted."""

    scrum = models.ForeignKey(Scrum, models.CASCADE, related_name="tasks")
    text = models.CharField(max_length=500)
    owner = models.ForeignKey(User, models.CASCADE, related_name="scrum_tasks")
    asked_by = models.ForeignKey(User, models.PROTECT, related_name="+")
    day = models.DateField()
    response = models.CharField(max_length=8, choices=Invite.Response, default=Invite.Response.PENDING)
    event = models.ForeignKey(Event, models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["pk"]


class Notification(models.Model):
    """An in-app message that is also sent by email."""

    class Email(models.TextChoices):
        QUEUED = "queued"
        SENT = "sent"
        FAILED = "failed"

    user = models.ForeignKey(User, models.CASCADE, related_name="notifications")
    text = models.TextField()
    url = models.CharField(max_length=200, blank=True)
    key = models.CharField(max_length=150, unique=True)  # stops the same reminder going out twice
    read = models.BooleanField(default=False)
    created = models.DateTimeField(default=timezone.now)
    email_status = models.CharField(max_length=6, choices=Email, default=Email.QUEUED)
    email_attempts = models.PositiveSmallIntegerField(default=0)
    email_detail = models.CharField(max_length=300, blank=True)
    send_after = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created"]


class AuditLog(models.Model):
    at = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(User, models.PROTECT)
    lead = models.ForeignKey(Lead, models.CASCADE, null=True, blank=True, related_name="audit")
    subject = models.CharField(max_length=200, blank=True)  # what changed, when it is not a lead
    field = models.CharField(max_length=30)
    before = models.CharField(max_length=250, blank=True)
    after = models.CharField(max_length=250, blank=True)

    class Meta:
        ordering = ["-at"]
