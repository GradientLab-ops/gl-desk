"""The assistant panel."""
import json
from threading import BoundedSemaphore

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from .. import assistant

# Each question holds a server thread while the AI service thinks; the rest stay free for normal pages.
slots = BoundedSemaphore(4)


def _history(text):
    """The last exchanges, kept by the browser tab, as [(role, text)]."""
    try:
        turns = [(t["role"], str(t["text"])[:4000]) for t in json.loads(text or "[]")][-10:]
    except (ValueError, TypeError, KeyError):
        return []
    return [(role, said) for role, said in turns if role in ("user", "assistant") and said]


@require_POST
def ask(request):
    question = request.POST.get("question", "").strip()[:2000]
    if not question:
        return JsonResponse({"error": "Type a question first."}, status=400)
    if not settings.OPENROUTER_API_KEY:
        return JsonResponse({"error": "The assistant is not set up yet."}, status=503)
    if not slots.acquire(blocking=False):
        return JsonResponse({"error": "Several people are asking at once. Please try again in a moment."}, status=503)
    try:
        text = assistant.ask(request.user, question, _history(request.POST.get("history")), request.POST.get("page", ""))
    except assistant.AssistantError as error:
        return JsonResponse({"error": str(error)}, status=502)
    finally:
        slots.release()
    return JsonResponse({"text": text, "html": assistant.to_html(text)})
