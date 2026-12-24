from datetime import timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, OuterRef, StringAgg, Subquery, Value
from django.templatetags.static import static
from django.utils import timezone
from django.utils.cache import add_never_cache_headers

from .models import Config, Notification, User


class UserTimezoneMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated:
            return self.get_response(request)
        # The database is far away, so what every page needs comes in one trip: roles, unread alerts, the last reminder round.
        user = request.user
        unread = Notification.objects.filter(user=OuterRef("pk"), read=False).order_by().values("user").annotate(n=Count("pk"))
        names, request.unread, request.last_round = User.objects.filter(pk=user.pk).annotate(
            names=StringAgg("groups__name", Value("\n")), unread=Subquery(unread.values("n")), last=Subquery(Config.objects.filter(pk=1).values("last_reminder_run")),
        ).values_list("names", "unread", "last").get()
        user.roles = set(names.split("\n")) if names else set()
        with timezone.override(ZoneInfo(request.user.timezone)):
            response = self.get_response(request)
        # The Back button then shows current data, and nothing at all after signing out.
        add_never_cache_headers(response)
        # Chrome and Edge fetch a page while the pointer rests on its link, so it opens at once. Other browsers ignore this.
        response["Speculation-Rules"] = f'"{static("desk/prefetch.json")}"'
        return response


def shell(request):
    """What the page frame needs on every page."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {}
    context = {"unread": request.unread, "section": request.path.split("/")[1], "ai_on": bool(settings.OPENROUTER_API_KEY)}
    if user.is_superuser:
        last = request.last_round
        context["reminders_stopped"] = not last or last < timezone.now() - timedelta(minutes=5)
    return context
