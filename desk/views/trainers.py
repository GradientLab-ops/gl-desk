"""The directory of outside trainers. They cannot sign in; a trainer who can is a user with the Trainer role."""
from collections import Counter

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .. import services
from ..forms import FreelancerForm
from ..models import Freelancer
from .common import only, simple_form

team_only = only(lambda user: user.can_create)


@team_only
def trainers(request):
    everyone, get = list(Freelancer.objects.select_related("added_by")), request.GET.get
    skills, names = Counter(), {}
    for trainer in everyone:
        for skill in trainer.skill_list:
            skills[names.setdefault(skill.lower(), skill)] += 1  # "azure" and "Azure" are one subject
    found, skill = everyone, get("skill", "").strip().lower()
    if q := get("q", "").strip():
        keep = set(Freelancer.objects.matching(q).values_list("pk", flat=True))
        found = [t for t in found if t.pk in keep]
    if skill:
        found = [t for t in found if skill in (s.lower() for s in t.skill_list)]
    if get("status") in Freelancer.Status.values:
        found = [t for t in found if t.status == get("status")]
    return render(request, "desk/trainers.html", {
        "trainers": found, "has_any": bool(everyone), "skill": skill, "statuses": Freelancer.Status.choices,
        "skills": [(name, name.lower(), n) for name, n in sorted(skills.items(), key=lambda s: (-s[1], s[0].lower()))[:24]],
    })


@team_only
def edit_trainer(request, pk=None):
    trainer = get_object_or_404(Freelancer, pk=pk) if pk else Freelancer(added_by=request.user)
    form = FreelancerForm(request.POST or None, instance=trainer, user=request.user)
    remove = reverse("delete_trainer", args=[pk]) if pk and request.user.sees_team else ""
    return simple_form(
        request, form, f"Edit {trainer}" if pk else "New trainer", "/trainers/", f"{request.POST.get('name', '')} is saved.", remove=remove,
        remove_text=f"Remove {trainer} from the directory? This cannot be undone.",
    )


@require_POST
@only(lambda user: user.sees_team)
def delete_trainer(request, pk):
    trainer = get_object_or_404(Freelancer, pk=pk)
    services.record(request.user, f"Trainer {trainer}, {trainer.phone or trainer.email}", {}, {"deleted": "yes"})
    trainer.delete()
    messages.success(request, f"{trainer} is removed.")
    return redirect("trainers")
