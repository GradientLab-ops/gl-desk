from zoneinfo import available_timezones

from django import forms
from django.conf import settings
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from .models import Activity, College, Config, Contact, Event, Freelancer, Invite, Lead, Organisation, Scrum, ScrumTask, Stage, TargetList, User, WeekPlan
from .services import DuplicateIndex, phone_key

ZONES = [(z, z) for z in sorted(available_timezones())]


def when_field(**kwargs):
    widget = forms.DateTimeInput({"type": "datetime-local"}, format="%Y-%m-%dT%H:%M")
    return forms.DateTimeField(widget=widget, **kwargs)


def date_widget():
    return forms.DateInput({"type": "date"}, format="%Y-%m-%d")


class Laid:
    """Groups fields under headings. `layout` is [(heading, "field names", starts folded)]."""

    layout = []

    def sections(self):
        fields = {f.name: f for f in self.visible_fields()}
        for heading, names, folded in self.layout:
            group = [fields.pop(n) for n in names.split() if n in fields]
            if group:
                yield {"heading": heading, "fields": group, "open": not folded or any(f.errors for f in group), "folds": folded}
        if fields:
            yield {"heading": "", "fields": list(fields.values()), "open": True, "folds": False}


TRIES, LOCK_SECONDS = 8, 15 * 60


def throttled(key):
    return cache.get(f"tries:{key}", 0) >= TRIES


def count_failure(key):
    # shortcut: counted in this process's memory, use a shared cache when the app runs in several processes.
    cache.add(f"tries:{key}", 0, LOCK_SECONDS)
    cache.incr(f"tries:{key}")


class LoginForm(AuthenticationForm):
    def clean_username(self):
        return self.cleaned_data["username"].lower()

    def clean(self):
        key = f"{self.request.META.get('REMOTE_ADDR')}:{self.cleaned_data.get('username')}"
        if throttled(key):
            raise ValidationError("Too many wrong passwords. Please wait 15 minutes, or reset your password.")
        try:
            data = super().clean()
        except ValidationError:
            count_failure(key)
            raise
        cache.delete(f"tries:{key}")
        return data


class CodeForm(forms.Form):
    code = forms.CharField(
        label="6-digit code", max_length=7,
        widget=forms.TextInput({"inputmode": "numeric", "autocomplete": "one-time-code", "autofocus": True}),
    )


class ProfileForm(Laid, forms.ModelForm):
    timezone = forms.ChoiceField(choices=ZONES, label="Time zone")
    layout = [
        ("You", "first_name last_name designation timezone", False),
        ("Quiet hours", "quiet_start quiet_end", False),
    ]

    class Meta:
        model = User
        fields = ["first_name", "last_name", "designation", "timezone", "quiet_start", "quiet_end"]
        widgets = {f: forms.TimeInput({"type": "time"}, format="%H:%M") for f in ("quiet_start", "quiet_end")}


class OrganisationForm(Laid, forms.ModelForm):
    website = forms.URLField(required=False, assume_scheme="https")
    college = forms.ModelChoiceField(
        College.objects.none(), required=False, label="Record in the college directory", empty_label="Not linked",
        help_text="Links the two, so colleagues see that this college is already a lead.",
    )
    layout = [
        ("Organisation", "name type industry website city country", False),
        ("For colleges", "college departments student_strength years_targeted placement_officer", True),
    ]

    class Meta:
        model = Organisation
        fields = "__all__"


    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.linked = self.instance.colleges.first()
        self.fields["college"].queryset = College.objects.filter(Q(organisation=None) | Q(organisation=self.instance))
        self.initial["college"] = self.linked

    def save(self, *args, **kwargs):
        org, chosen = super().save(*args, **kwargs), self.cleaned_data["college"]
        if chosen != self.linked:
            College.objects.filter(pk=self.linked and self.linked.pk).update(organisation=None)
            College.objects.filter(pk=chosen and chosen.pk).update(organisation=org)
        return org


class FreelancerForm(Laid, forms.ModelForm):
    profile = forms.URLField(required=False, assume_scheme="https", label="LinkedIn or website")
    layout = [
        ("Trainer", "name skills status backup", False), ("Contact", "phone email city mode profile", False), ("Good to know", "rate notes", False),
    ]

    class Meta:
        model = Freelancer
        fields = "__all__"
        widgets = {"notes": forms.Textarea({"rows": 3})}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        if not user.sees_team:
            del self.fields["rate"]

    def clean(self):
        data = super().clean()
        if not data.get("phone") and not data.get("email"):
            self.add_error("phone", "Add a phone number or an email, so people can reach them.")
        key = phone_key(data.get("phone", ""))
        twin = next((t for t in Freelancer.objects.exclude(pk=self.instance.pk) if key and phone_key(t.phone) == key), None)
        if twin:
            self.add_error("phone", f"{twin} is already in the directory with this number.")
        return data


class ContactForm(Laid, forms.ModelForm):
    layout = [("Contact", "name designation phone email preferred_channel timezone", False)]
    timezone = forms.ChoiceField(choices=ZONES, initial="Asia/Kolkata", label="Time zone")

    class Meta:
        model = Contact
        exclude = ["organisation"]


class LeadForm(Laid, forms.ModelForm):
    """Shared by 'new' and 'edit'. Fields the person may not change are removed, so the server ignores them."""

    next_due = when_field(label="Next action due", required=False)

    class Meta:
        model = Lead
        fields = [
            "line", "service", "source", "next_action", "next_due", "stage", "lost_reason", "owner", "value", "currency",
            "expected_close", "high_priority", "tags", "shared_with",
        ]
        widgets = {"expected_close": date_widget(), "shared_with": forms.CheckboxSelectMultiple}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        lead = self.instance
        if not lead.pk:
            lead.owner = user
        if not user.can_see_value(lead):
            del self.fields["value"], self.fields["currency"]
        if (user.sees_all or user.is_lead_manager) and (not lead.pk or user.people.filter(pk=lead.owner_id).exists()):
            self.fields["owner"].queryset = user.people
            self.initial["owner"] = lead.owner_id
        else:
            del self.fields["owner"]
        if user.sees_all or user.roles & {"Manager", "Employee"}:
            self.fields["shared_with"].queryset = User.objects.filter(is_active=True).order_by("first_name")
        else:
            del self.fields["shared_with"]


def stages_of(form, line):
    """Offer the line's stages, and tell the page which of them mean lost, whatever they are called."""
    field, form.stages = form.fields["stage"], list(Stage.objects.filter(line=line))
    field.queryset = Stage.objects.filter(line=line)
    field.choices = [(s.pk, str(s)) for s in form.stages]  # already read, so the page does not ask again
    field.widget.attrs["data-lost"] = ",".join(str(s.pk) for s in form.stages if s.kind == Stage.Kind.LOST)


class LeadEditForm(LeadForm):
    layout = [
        ("Opportunity", "service contact source value currency expected_close high_priority tags", False),
        ("Stage and next step", "stage lost_reason next_action next_due", False),
        ("People", "owner shared_with", False),
    ]
    contact = forms.ModelChoiceField(Contact.objects.none(), required=False, label="Main contact")

    class Meta(LeadForm.Meta):
        fields = ["contact", *[f for f in LeadForm.Meta.fields if f != "line"]]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["contact"].queryset = self.instance.organisation.contacts.all()
        stages_of(self, self.instance.line)


class NewLeadForm(LeadForm):
    org_name = forms.CharField(max_length=200, label="Organisation")
    contact_name = forms.CharField(max_length=100)
    contact_phone = forms.CharField(max_length=30, required=False)
    contact_email = forms.EmailField(required=False)
    city = forms.CharField(max_length=60, required=False)
    country = forms.CharField(max_length=60, initial="India")
    website = forms.URLField(required=False, assume_scheme="https")
    save_anyway = forms.BooleanField(required=False, widget=forms.HiddenInput, label="This is not a duplicate, save it anyway")

    layout = [
        ("Who", "save_anyway org_name contact_name contact_phone contact_email", False),
        ("What", "line service source value currency", False),
        ("Next step", "next_action next_due", False),
        ("More details", "city country website expected_close tags high_priority owner shared_with", True),
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["stage"], self.fields["lost_reason"]

    def clean(self):
        data = super().clean()
        if data.get("line"):
            self.instance.stage = Stage.objects.filter(line=data["line"]).first()
        if data.get("org_name") and not data.get("save_anyway"):
            found = DuplicateIndex().find(
                data["org_name"], data.get("contact_phone", ""), data.get("contact_email", ""), data.get("website", ""), fuzzy=True
            )
            if found:
                self.fields["save_anyway"].widget = forms.CheckboxInput()
                raise ValidationError(f"Possible duplicate: {'; '.join(found)}. Tick the box to save it anyway.")
        return data

    def make_contact(self):
        """Reuse an organisation with the same name, otherwise create it."""
        d = self.cleaned_data
        org = Organisation.objects.filter(name__iexact=d["org_name"]).first() or Organisation.objects.create(
            name=d["org_name"], city=d["city"], country=d["country"], website=d["website"]
        )
        self.instance.organisation = org
        self.instance.contact, _ = Contact.objects.get_or_create(
            organisation=org, name=d["contact_name"], phone=d["contact_phone"], email=d["contact_email"]
        )


class ActivityForm(Laid, forms.ModelForm):
    """Outcome and next step in one form, so a follow-up cannot be closed without the next one."""

    stage = forms.ModelChoiceField(Stage.objects.none(), empty_label=None)
    lost_reason = forms.ChoiceField(
        choices=[("", "---------"), *Lead.LostReason.choices], required=False, label="If lost, why?"
    )
    next_action = forms.CharField(max_length=200, required=False)
    next_due = when_field(label="Next action due", required=False)

    class Meta:
        model = Activity
        fields = ["kind", "outcome", "positive", "notes", "attachment"]
        widgets = {"notes": forms.Textarea({"rows": 2})}

    layout = [
        ("", "kind outcome positive", False), ("Next step", "next_action next_due stage lost_reason", False),
        ("Notes and file", "notes attachment", True),
    ]

    def __init__(self, *args, lead, stage=None, **kwargs):
        self.lead = lead
        initial = {"stage": stage or lead.stage}
        if not lead.is_overdue:
            initial |= {"next_action": lead.next_action, "next_due": lead.next_due}
        super().__init__(*args, initial=initial, **kwargs)
        stages_of(self, lead.line)

    def clean_attachment(self):
        file = self.cleaned_data["attachment"]
        if file and settings.ON_VERCEL:
            raise ValidationError("Files cannot be attached on the online version yet. Add the notes and keep the file in Drive.")
        if file and file.size > 10 * 1024 * 1024:
            raise ValidationError("Attachments can be up to 10 MB.")
        return file

    def clean(self):
        data = super().clean()
        if data.get("stage"):
            for field in ("stage", "lost_reason", "next_action", "next_due"):
                setattr(self.lead, field, data.get(field) or (None if field == "next_due" else ""))
            try:
                self.lead.clean()
            except ValidationError as error:
                self.add_error(None, error)
        return data


class EventForm(Laid, forms.ModelForm):
    layout = [
        ("What and when", "title start end repeat", False),
        ("People", "trainer backup_trainer people", False),
        ("Details", "lead mode place expected_students materials notes questions", False),
    ]
    repeat = forms.IntegerField(
        label="Repeat weekly, number of dates", min_value=1, max_value=52, initial=1, help_text="1 means it happens once."
    )
    start = when_field()
    end = when_field()
    people = forms.ModelMultipleChoiceField(
        User.objects.none(), widget=forms.CheckboxSelectMultiple, required=False, label="Who else is coming"
    )

    class Meta:
        model = Event
        fields = [
            "title", "start", "end", "trainer", "backup_trainer", "people", "lead", "mode", "place", "expected_students",
            "materials", "notes", "questions",
        ]
        widgets = {"notes": forms.Textarea({"rows": 3}), "questions": forms.Textarea({"rows": 3})}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        event, Kind = self.instance, Event.Kind
        active = User.objects.filter(is_active=True).order_by("first_name")
        drop = set()
        if event.kind == Kind.SESSION:
            drop = {"people"}
            self.fields["trainer"].required = True
            for name in ("trainer", "backup_trainer"):
                self.fields[name].queryset = active.filter(groups__name="Trainer")
        else:
            drop = {"trainer", "backup_trainer", "expected_students", "materials"}
        if event.kind != Kind.SESSION or event.pk:
            drop |= {"repeat"}
        if event.kind != Kind.DIRECTOR:
            drop |= {"questions"}
        if event.kind in (Kind.TASK, Kind.DEADLINE, Kind.LEAVE):
            drop |= {"people", "mode", "place"}
        if event.kind == Kind.LEAVE:
            drop |= {"lead"}
        for name in drop:
            del self.fields[name]
        if "people" in self.fields:
            self.fields["people"].queryset = active.exclude(pk=event.organiser_id)
            if event.kind == Kind.DIRECTOR:
                self.fields["people"].queryset = active.filter(groups__name="Director")
                self.fields["people"].required = True
                self.fields["people"].label = "Directors needed"
            if event.pk:
                self.initial["people"] = [i.user_id for i in event.invites.all()]
        if "lead" in self.fields:
            allowed = Lead.objects.visible_to(user) | Lead.objects.filter(pk=event.lead_id)
            self.fields["lead"].queryset = allowed.select_related("organisation")

    def clean(self):
        data = super().clean()
        if data.get("trainer") and data.get("trainer") == data.get("backup_trainer"):
            self.add_error("backup_trainer", "Pick someone other than the lead trainer.")
        return data

    def attendees(self):
        d = self.cleaned_data
        if self.instance.kind == Event.Kind.SESSION:
            return {u for u in (d["trainer"], d["backup_trainer"]) if u}
        return set(d.get("people", ()))


class ResponseForm(Laid, forms.ModelForm):
    response = forms.ChoiceField(choices=[("accepted", "Accept"), ("declined", "Decline")], widget=forms.RadioSelect)
    proposed_start = when_field(label="If declining, a better time (optional)", required=False)
    whole_series = forms.BooleanField(required=False, initial=True, label="Use this answer for all later dates in the series")

    class Meta:
        model = Invite
        fields = ["response", "reason", "proposed_start"]

    def clean(self):
        data = super().clean()
        if data.get("response") == "declined" and not data.get("reason"):
            self.add_error("reason", "Please say why, so the organiser can plan around it.")
        if data.get("response") == "accepted":
            data["reason"], data["proposed_start"] = "", None
        return data


class SessionResultForm(forms.Form):
    attendance = forms.IntegerField(min_value=0, label="Students who attended")
    feedback = forms.CharField(widget=forms.Textarea({"rows": 3}), label="How it went")
    issues = forms.CharField(widget=forms.Textarea({"rows": 2}), required=False, label="Issues to fix next time")


class MinutesForm(forms.Form):
    minutes = forms.CharField(widget=forms.Textarea({"rows": 5}), label="Meeting notes")


class ActionItemForm(forms.Form):
    title = forms.CharField(max_length=200, label="Action item")
    owner = forms.ModelChoiceField(User.objects.none())
    due = when_field(label="Due")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner"].queryset = User.objects.filter(is_active=True).order_by("first_name")


class ScrumNotesForm(forms.Form):
    date = forms.DateField(widget=date_widget(), label="Date of the call", initial=timezone.localdate)
    notes = forms.CharField(widget=forms.Textarea({"rows": 14}), help_text="Any text works: a summary, rough notes or the whole transcript.")
    same_day = forms.BooleanField(required=False, widget=forms.HiddenInput, label="Add these notes to the call already saved for that day")

    def clean(self):
        data = super().clean()
        there = Scrum.objects.filter(date=data.get("date")).exclude(original="").first()
        if there and not data.get("same_day"):
            self.fields["same_day"].widget = forms.CheckboxInput()  # only asked when it matters
            self.add_error("date", f"There is already a call for {there.label}. Choose another date, or tick the box to add to it.")
        return data


class ScrumForm(forms.ModelForm):
    class Meta:
        model = Scrum
        fields = ["summary", "key_points", "decisions", "actions"]
        widgets = {"summary": forms.Textarea({"rows": 5}), "key_points": forms.Textarea({"rows": 7}), "decisions": forms.Textarea({"rows": 4}), "actions": forms.Textarea({"rows": 8})}


class ScrumTaskForm(forms.ModelForm):
    class Meta:
        model = ScrumTask
        fields = ["text", "owner"]

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["owner"].queryset = User.objects.filter(is_active=True).order_by("first_name", "username")
        self.people = list(self.fields["owner"].queryset)
        self.fields["owner"].choices = [(user.pk, "Me"), *((p.pk, str(p)) for p in self.people if p != user)]


class WeekPlanForm(Laid, forms.ModelForm):
    layout = [
        ("Targets", "calls meetings proposals", False), ("Focus", "leads", False), ("Review", "review", False),
    ]

    class Meta:
        model = WeekPlan
        fields = ["calls", "meetings", "proposals", "leads", "review"]
        widgets = {"leads": forms.CheckboxSelectMultiple, "review": forms.Textarea({"rows": 3})}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        mine = Lead.objects.open().filter(owner=user)
        if self.instance.pk:
            mine = mine | Lead.objects.filter(pk__in=self.instance.leads.values("pk"))
        self.fields["leads"].queryset = mine.select_related("organisation").order_by("organisation__name")


class TargetListForm(Laid, forms.ModelForm):
    layout = [("Target list", "name assignee due", False)]

    class Meta:
        model = TargetList
        fields = ["name", "assignee", "due"]
        widgets = {"due": date_widget()}

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["assignee"].queryset = user.people


class UserForm(Laid, forms.ModelForm):
    timezone = forms.ChoiceField(choices=ZONES, label="Time zone", initial="Asia/Kolkata")
    groups = forms.ModelMultipleChoiceField(
        Group.objects.order_by("name"), widget=forms.CheckboxSelectMultiple, required=False, label="Roles",
        help_text="Pick one or more.",
    )
    layout = [
        ("Person", "first_name last_name username designation timezone", False),
        ("Access", "groups is_superuser manager", False),
    ]

    class Meta:
        model = User
        fields = ["first_name", "last_name", "username", "designation", "timezone", "groups", "is_superuser", "manager"]
        labels = {"is_superuser": "Super Admin: full control, including users and settings"}
        help_texts = {"is_superuser": "", "username": "", "manager": "Managers see the plans and leads of people who report to them."}

    def __init__(self, *args, actor, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor = actor
        self.fields["first_name"].required = True
        self.fields["manager"].queryset = User.objects.filter(is_active=True).exclude(pk=self.instance.pk).order_by("first_name")

    def clean_username(self):
        email = self.cleaned_data["username"].lower()
        if User.objects.filter(username=email).exclude(pk=self.instance.pk).exists():
            raise ValidationError("Someone already uses this email.")
        return email

    def clean(self):
        data = super().clean()
        if self.instance.pk == self.actor.pk and not data.get("is_superuser"):
            self.add_error("is_superuser", "You cannot remove your own Super Admin access. Ask another Super Admin.")
        if not data.get("groups") and not data.get("is_superuser"):
            self.add_error("groups", "Pick at least one role.")
        return data


class StageForm(Laid, forms.ModelForm):
    layout = [("Stage", "line name order kind", False)]

    class Meta:
        model = Stage
        fields = ["line", "name", "order", "kind"]
        help_texts = {"order": "Lower numbers come first."}

    def clean(self):
        data = super().clean()
        old = Stage.objects.filter(pk=self.instance.pk).first()
        if old and Lead.with_deleted.filter(stage=old).exists():
            if data.get("line") != old.line or data.get("kind") != old.kind:
                raise ValidationError("Leads are in this stage, so only its name and order can change.")
        others = Stage.objects.filter(line=old.line, kind=old.kind).exclude(pk=old.pk) if old else None
        if old and (data.get("kind"), data.get("line")) != (old.kind, old.line) and not others.exists():
            raise ValidationError(f"Each business line needs at least one {old.get_kind_display().lower()} stage.")
        return data


class ConfigForm(Laid, forms.ModelForm):
    layout = [
        ("What to target next: points", "due_points stage_points value_points positive_points close_points priority_points", False),
        ("Exchange rates, used for totals in rupees", "aed_rate sar_rate usd_rate", False),
    ]

    class Meta:
        model = Config
        fields = "__all__"
