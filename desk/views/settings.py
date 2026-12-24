"""The Super Admin's area."""
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.tokens import default_token_generator
from django.core.paginator import Paginator
from django.db.models import Count, ProtectedError, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.contrib.auth.decorators import login_not_required
from django.http import HttpResponse
from django.views.decorators.http import require_POST
from hmac import compare_digest

from .. import backup, services
from ..forms import ConfigForm, StageForm, UserForm
from ..models import AuditLog, Config, Lead, Line, Notification, Stage, User
from .common import only

admin_only = only(lambda user: user.is_superuser)


def _snapshot(user):
    return {
        "email": user.username, "name": str(user), "roles": ", ".join(sorted(user.groups.values_list("name", flat=True))),
        "super admin": user.is_superuser, "manager": str(user.manager or ""), "active": user.is_active,
    }


def _password_link(user):
    return reverse("password_reset_confirm", args=[urlsafe_base64_encode(force_bytes(user.pk)), default_token_generator.make_token(user)])


@admin_only
def users(request):
    found = User.objects.select_related("manager").prefetch_related("groups").annotate(open_leads=Count(
        "leads", filter=Q(leads__deleted=False, leads__stage__kind__in=["open", "hold"])))
    return render(request, "desk/settings/users.html", {"found": found.order_by("-is_active", "first_name", "username")})


@admin_only
def edit_user(request, pk=None):
    person = get_object_or_404(User, pk=pk) if pk else User()
    before = _snapshot(person) if pk else {}
    title = f"Edit {person}" if pk else "Add a person"
    form = UserForm(request.POST or None, instance=person, actor=request.user)
    if request.method == "POST" and form.is_valid():
        if not pk:
            person.set_unusable_password()
        person = form.save()
        after = _snapshot(User.objects.get(pk=person.pk))
        if not pk:
            after = {k: v for k, v in after.items() if v and k != "active"}
        services.record(request.user, f"User {person.username}", before, after)
        if not pk:
            services.notify(person, f"Welcome to GL Desk. {request.user} invited you. Open the link to choose your password.",
                            _password_link(person), urgent=True)
        messages.success(request, f"{person} is saved." if pk else f"{person} is added. Send them the link below so they can choose a password.")
        return redirect("user", person.pk)
    return render(request, "desk/form.html", {"form": form, "title": title, "back": reverse("users")})


@admin_only
def user(request, pk):
    person = get_object_or_404(User, pk=pk)
    return render(request, "desk/settings/user.html", {
        "person": person, "open_leads": Lead.objects.open().filter(owner=person).count(),
        "waiting": not person.has_usable_password(), "link": settings.BASE_URL + _password_link(person) if person.is_active else "",
        "others": User.objects.filter(is_active=True).exclude(pk=pk).order_by("first_name"),
        "audit": AuditLog.objects.filter(subject=f"User {person.username}").select_related("actor")[:20],
    })


@require_POST
@admin_only
def remove_user(request, pk):
    person = get_object_or_404(User, pk=pk, is_active=True)
    chosen = request.POST.get("new_owner", "")
    new_owner = User.objects.filter(pk=chosen, is_active=True).exclude(pk=pk).first() if chosen.isdecimal() else None
    if person == request.user:
        messages.error(request, "You cannot remove yourself. Ask another Super Admin.")
    elif Lead.objects.open().filter(owner=person).exists() and not new_owner:
        messages.error(request, "Choose who takes over the open leads.")
    else:
        services.remove_user(person, request.user, new_owner)
        services.record(request.user, f"User {person.username}", {"active": True}, {"active": False})
        messages.success(request, f"{person} can no longer sign in.")
    return redirect("user", pk)


@require_POST
@admin_only
def restore_user(request, pk):
    person = get_object_or_404(User, pk=pk, is_active=False)
    person.is_active = True
    person.save()
    services.record(request.user, f"User {person.username}", {"active": False}, {"active": True})
    messages.success(request, f"{person} can sign in again.")
    return redirect("user", pk)


@require_POST
@admin_only
def reset_code(request, pk):
    """For someone who lost their phone."""
    person = get_object_or_404(User, pk=pk)
    User.objects.filter(pk=pk).update(totp_on=False, totp_secret="", totp_last_step=0)
    services.record(request.user, f"User {person.username}", {"two-step sign-in": True}, {"two-step sign-in": False})
    messages.success(request, f"Two-step sign-in is off for {person}.")
    return redirect("user", pk)


@admin_only
def stages(request):
    found = Stage.objects.annotate(used=Count("lead"))
    return render(request, "desk/settings/stages.html", {"lines": [(label, [s for s in found if s.line == v]) for v, label in Line.choices]})


@admin_only
def edit_stage(request, pk=None):
    stage = get_object_or_404(Stage, pk=pk) if pk else Stage()
    title = f"Edit {stage}" if pk else "New stage"
    before = {"name": stage.name, "order": stage.order, "type": stage.kind} if pk else {}
    form = StageForm(request.POST or None, instance=stage)
    if request.method == "POST" and form.is_valid():
        saved = form.save()
        services.record(request.user, f"Stage {saved} ({saved.get_line_display()})", before, {"name": saved.name, "order": saved.order, "type": saved.kind})
        messages.success(request, "Stage saved.")
        return redirect("stages")
    return render(request, "desk/form.html", {"form": form, "title": title, "back": reverse("stages")})


@require_POST
@admin_only
def delete_stage(request, pk):
    stage = get_object_or_404(Stage, pk=pk)
    if not Stage.objects.filter(line=stage.line, kind=stage.kind).exclude(pk=pk).exists():
        messages.error(request, f"{stage} is the only {stage.get_kind_display().lower()} stage of this business line, so it has to stay.")
        return redirect("stages")
    try:
        stage.delete()
    except ProtectedError:
        messages.error(request, f"Leads are still in {stage}. Move them first.")
    else:
        services.record(request.user, f"Stage {stage} ({stage.get_line_display()})", {}, {"deleted": "yes"})
        messages.success(request, f"{stage} is deleted.")
    return redirect("stages")


@admin_only
def general(request):
    config = Config.load()
    before = {f: getattr(config, f) for f in ConfigForm(instance=config).fields}
    form = ConfigForm(request.POST or None, instance=config)
    if request.method == "POST" and form.is_valid():
        # Only these fields, so a reminder round that runs meanwhile keeps its own time stamp.
        config.save(update_fields=list(before))
        services.record(request.user, "Settings", before, {f: getattr(config, f) for f in before})
        messages.success(request, "Settings saved.")
        return redirect("general")
    return render(request, "desk/settings/general.html", {"form": form})


@admin_only
def audit(request):
    found = AuditLog.objects.select_related("actor", "lead__organisation")
    if request.GET.get("person", "").isdecimal():
        found = found.filter(actor=request.GET["person"])
    if q := request.GET.get("q", "").strip():
        found = found.filter(Q(subject__icontains=q) | Q(lead__organisation__name__icontains=q) | Q(field__icontains=q))
    return render(request, "desk/settings/audit.html", {
        "page": Paginator(found, 50).get_page(request.GET.get("page")), "people": User.objects.order_by("first_name"),
    })


@admin_only
def emails(request):
    found = Notification.objects.select_related("user")
    if request.GET.get("show") in Notification.Email.values:
        found = found.filter(email_status=request.GET["show"])
    return render(request, "desk/settings/emails.html", {
        "page": Paginator(found, 50).get_page(request.GET.get("page")), "statuses": Notification.Email.choices, "real": settings.EMAIL_HOST_SET,
    })


@require_POST
@admin_only
def resend(request, pk):
    note = get_object_or_404(Notification, pk=pk, email_status=Notification.Email.FAILED)
    now = timezone.now()
    Notification.objects.filter(pk=note.pk).update(email_status="queued", email_attempts=0, send_after=now, created=now)
    messages.success(request, "The email is back in the queue.")
    return redirect("emails")


@admin_only
def deleted(request):
    found = Lead.with_deleted.filter(deleted=True).select_related("organisation", "owner", "stage")
    return render(request, "desk/settings/deleted.html", {"found": found})


@require_POST
@admin_only
def restore_lead(request, pk):
    lead = get_object_or_404(Lead.with_deleted.filter(deleted=True), pk=pk)
    Lead.with_deleted.filter(pk=pk).update(deleted=False)
    services.record(request.user, f"Lead {lead}", {}, {"restored": "yes"})
    messages.success(request, f"{lead} is back.")
    return redirect(lead)


@admin_only
def system(request):
    if request.method == "POST":
        made = backup.make_backup()
        messages.success(request, f"Backup saved: {made.name}")
        return redirect("system")
    return render(request, "desk/settings/system.html", {
        "config": Config.load(), "backups": [{"name": b.name, "size": b.stat().st_size} for b in backup.backups()], "folder": backup.FOLDER,
        "model": settings.OPENROUTER_MODEL, "real": settings.EMAIL_HOST_SET, "sender": settings.DEFAULT_FROM_EMAIL,
        "queued": Notification.objects.filter(email_status="queued").count(), "failed": Notification.objects.filter(email_status="failed").count(),
        "without_code": User.objects.filter(is_active=True, totp_on=False).filter(Q(is_superuser=True) | Q(groups__name="Director")).distinct(),
    })


@login_not_required
def cron_reminders(request):
    """On Vercel nothing runs between visits, so a timer calls this every minute with the CRON_SECRET."""
    sent = request.headers.get("Authorization", "")
    if not settings.CRON_SECRET or not compare_digest(sent, f"Bearer {settings.CRON_SECRET}"):
        return HttpResponse(status=404)
    from ..reminders import run_once
    run_once()
    return HttpResponse("done")
