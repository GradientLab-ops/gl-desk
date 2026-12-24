"""Scrum Call Updates: each day's notes, seen by the team once the Super Admin confirms them."""
import re

from django.conf import settings
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .. import scrum as calls
from .. import services
from ..assistant import AssistantError
from ..forms import ScrumForm, ScrumNotesForm, ScrumTaskForm
from ..models import Config, Invite, Scrum, ScrumTask
from .common import only, safe_next

admin_only = only(lambda user: user.is_superuser)


def index(request):
    """Every day's call as a card, newest first."""
    user, month = request.user, request.GET.get("month", "")
    calls_seen = Scrum.objects.visible_to(user)
    found = calls_seen.annotate(taken=Count("tasks", filter=Q(tasks__response=Invite.Response.ACCEPTED))).order_by("-date")
    if re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month):
        found = found.filter(date__year=month[:4], date__month=month[5:])
    context = {
        "page": Paginator(found, 24).get_page(request.GET.get("page")), "month": month, "months": calls_seen.dates("date", "month", order="DESC"),
        "asks": user.scrum_tasks.filter(response=Invite.Response.PENDING).select_related("asked_by"),
    }
    if user.is_superuser:
        context |= {"waiting": Scrum.objects.filter(status=Scrum.Status.DRAFT), "config": Config.load(), "connected": calls.connected()}
    return render(request, "desk/scrums.html", context)


def show(request, pk):
    user, seen = request.user, Scrum.objects.visible_to(request.user)
    scrum = get_object_or_404(seen, pk=pk)
    tasks = list(scrum.tasks.select_related("owner", "asked_by", "event"))
    form = ScrumTaskForm(user=user)
    return render(request, "desk/scrum.html", {
        "scrum": scrum, "tasks": tasks, "form": form,
        "actions": [{"text": line, "owner": calls.named_in(line, form.people) or user, "tasks": [t for t in tasks if t.text == line]} for line in scrum.lines("actions")],
        "before": seen.filter(date__lt=scrum.date).first(), "after": seen.filter(date__gt=scrum.date).last(),
    })


@admin_only
def new(request):
    form = ScrumNotesForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        scrum, problem = calls.add_by_hand(form.cleaned_data["date"], form.cleaned_data["notes"])
        if problem:
            messages.error(request, f"The AI could not break the notes down, so they are only split by their headings. {problem}")
        return redirect("edit_scrum", scrum.pk)
    return render(request, "desk/form.html", {
        "form": form, "title": "Add scrum notes", "back": "/scrum/", "button": "Break down the notes" if settings.OPENROUTER_API_KEY else "Continue",
        "note": "Paste the notes from Google Meet. " + ("AI turns them into a summary, key points and tasks, which takes a few seconds. " if settings.OPENROUTER_API_KEY else "")
        + "You check the result before the team sees anything.",
    })


@admin_only
def edit(request, pk):
    scrum = get_object_or_404(Scrum, pk=pk)
    before = scrum.status
    if "ai" in request.POST:
        # Only shown in the boxes; nothing changes for anyone until the Super Admin saves it.
        try:
            parts = calls.break_down(scrum.original or scrum.transcript)
        except AssistantError as error:
            messages.error(request, str(error))
            return redirect("edit_scrum", pk)
        messages.success(request, "Here is the AI's breakdown. Check it, then save.")
        return render(request, "desk/scrum_edit.html", {"scrum": scrum, "form": ScrumForm(instance=scrum, initial=parts)})
    form = ScrumForm(request.POST or None, instance=scrum)
    if request.method == "POST" and form.is_valid():
        if "confirm" in request.POST:
            scrum.status = Scrum.Status.CONFIRMED
        form.save()
        services.record(request.user, f"Scrum call {scrum.label}", {"status": before}, {"status": scrum.status})
        messages.success(request, "Everyone can see this call now." if "confirm" in request.POST else "Saved.")
        return redirect(scrum)
    return render(request, "desk/scrum_edit.html", {"scrum": scrum, "form": form})


@require_POST
@admin_only
def hide(request, pk):
    scrum = get_object_or_404(Scrum, pk=pk)
    services.record(request.user, f"Scrum call {scrum.label}", {"status": scrum.status}, {"status": Scrum.Status.HIDDEN})
    Scrum.objects.filter(pk=pk).update(status=Scrum.Status.HIDDEN)
    messages.success(request, "Only you can see this call now. Confirm it to share it again.")
    return redirect(scrum)


@require_POST
@admin_only
def delete(request, pk):
    scrum = get_object_or_404(Scrum, pk=pk)
    calls.delete(scrum, request.user)
    messages.success(request, f"The scrum call of {scrum.label} is deleted.")
    return redirect("scrums")


@require_POST
@admin_only
def check(request):
    added, problem = calls.check(force=True)
    if problem:
        messages.error(request, problem)
    else:
        messages.success(request, f"{added} new document{'' if added == 1 else 's'} from Google Meet." if added else "Nothing new in the folder yet.")
    return redirect("scrums")


@require_POST
def add_task(request, pk):
    scrum = get_object_or_404(Scrum, pk=pk, status=Scrum.Status.CONFIRMED)
    form = ScrumTaskForm(request.POST, user=request.user)
    if not form.is_valid():
        messages.error(request, "Write the task and choose who it is for.")
        return redirect(scrum)
    owner = form.cleaned_data["owner"]
    try:
        calls.ask(scrum, form.cleaned_data["text"], owner, request.user)
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(request, "Added to your calendar for tomorrow." if owner == request.user else f"{owner} has been asked. It goes into their calendar once they accept.")
    return redirect(scrum)


@require_POST
def answer(request, pk):
    task = get_object_or_404(ScrumTask, pk=pk, owner=request.user)
    if request.POST.get("response") not in (Invite.Response.ACCEPTED, Invite.Response.DECLINED):
        return HttpResponseBadRequest("Unknown answer")
    task = calls.answer(task, request.POST["response"] == Invite.Response.ACCEPTED)
    messages.success(request, "It is in your calendar now." if task.response == Invite.Response.ACCEPTED else f"Declined. {task.asked_by} has been told.")
    return redirect(safe_next(request, "/scrum/"))
