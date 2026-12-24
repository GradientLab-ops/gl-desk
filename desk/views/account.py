"""Signing in, the person's own settings and their alerts."""
import time
from uuid import uuid4

import segno
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.views import LoginView
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST

from .. import totp
from ..forms import CodeForm, LoginForm, ProfileForm, count_failure, throttled
from ..models import User
from .common import simple_form


@method_decorator([sensitive_post_parameters(), csrf_protect, never_cache], name="dispatch")
class SignIn(LoginView):
    authentication_form = LoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        user = form.get_user()
        if not user.totp_on:
            return super().form_valid(form)
        # The password was right, but nobody is signed in until the code is right too.
        self.request.session.cycle_key()
        self.request.session["half_signed_in"] = {"user": user.pk, "at": time.time(), "next": self.get_success_url()}
        return redirect("code")


@login_not_required
@never_cache
@sensitive_post_parameters()
def code(request):
    waiting = request.session.get("half_signed_in")
    user = User.objects.filter(pk=waiting["user"], is_active=True, totp_on=True).first() if waiting else None
    if not user or time.time() - waiting["at"] > 600:
        request.session.pop("half_signed_in", None)
        return redirect("login")
    form = CodeForm(request.POST or None)
    key = f"code:{user.pk}"
    if request.method == "POST" and form.is_valid():
        if throttled(key):
            form.add_error("code", "Too many wrong codes. Please wait 15 minutes.")
        elif totp.check(user, form.cleaned_data["code"]):
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")
            request.session.pop("half_signed_in", None)
            return redirect(waiting["next"])
        else:
            count_failure(key)
            form.add_error("code", "That code is not right. Check the newest one in your app.")
    return render(request, "registration/code.html", {"form": form})


def profile(request):
    return simple_form(request, ProfileForm(request.POST or None, instance=request.user), "My settings", "/", after="/profile/")


def security(request):
    user = request.user
    if user.totp_on:
        return render(request, "desk/security.html", {"feed": f"{settings.BASE_URL}/calendar/{user.calendar_token}.ics"})
    if not user.totp_secret:
        user.totp_secret = totp.new_secret()
        user.save(update_fields=["totp_secret"])
    form = CodeForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if totp.check(user, form.cleaned_data["code"]):
            User.objects.filter(pk=user.pk).update(totp_on=True)
            messages.success(request, "Two-step sign-in is on. You will need your phone the next time you sign in.")
            return redirect("security")
        form.add_error("code", "That code is not right. Check the newest one in your app.")
    return render(request, "desk/security.html", {
        "form": form, "secret": user.totp_secret, "feed": f"{settings.BASE_URL}/calendar/{user.calendar_token}.ics",
        "qr": segno.make(totp.uri(user)).svg_inline(scale=5, dark="#000", light="#fff"),
    })


@require_POST
@sensitive_post_parameters()
def turn_off_code(request):
    if request.user.check_password(request.POST.get("password", "")):
        User.objects.filter(pk=request.user.pk).update(totp_on=False, totp_secret="", totp_last_step=0)
        messages.success(request, "Two-step sign-in is off.")
    else:
        messages.error(request, "That password is not right, so nothing changed.")
    return redirect("security")


@require_POST
def new_calendar_link(request):
    User.objects.filter(pk=request.user.pk).update(calendar_token=uuid4())
    messages.success(request, "You have a new calendar link. The old one no longer works.")
    return redirect("security")


def notifications(request):
    found = request.user.notifications.all()
    if request.GET.get("show") == "unread":
        found = found.filter(read=False)
    return render(request, "desk/notifications.html", {"page": Paginator(found, 30).get_page(request.GET.get("page"))})


@require_POST
def open_notification(request, pk):
    """Mark one alert read and go to what it is about."""
    found = get_object_or_404(request.user.notifications, pk=pk)
    found.read = True
    found.save(update_fields=["read"])
    if "/reset/" in found.url:  # the invitation link: whoever reads this in the app has a password already, and the link works only once
        return redirect("day")
    return redirect(found.url or "notifications")


@require_POST
def read_all(request):
    request.user.notifications.filter(read=False).update(read=True)
    return redirect("notifications")
