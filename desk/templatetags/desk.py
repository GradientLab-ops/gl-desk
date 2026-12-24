from django import template
from django.utils.html import format_html

from desk.services import money as short_money

register = template.Library()


@register.simple_tag
def icon(name):
    return format_html('<svg class="icon" aria-hidden="true"><use href="#i-{}"/></svg>', name)


@register.filter
def money(lead):
    # no-break spaces, so "USD 42K" or "₹24 L" never splits over two lines in a narrow column
    return short_money(lead.value, lead.currency).replace(" ", "\u00a0") if lead.value is not None else ""


@register.simple_tag(takes_context=True)
def link_with(context, **changes):
    """The current page's query string with some values changed; an empty value removes the key."""
    query = context["request"].GET.copy()
    for key, value in changes.items():
        if value in ("", None):
            query.pop(key, None)
        else:
            query[key] = str(value)
    return "?" + query.urlencode()


@register.simple_tag(takes_context=True)
def query_value(context, name):
    return context["request"].GET.get(name, "")


@register.simple_tag
def mark(org, size=""):
    """A small coloured tile with the organisation's initials, the same everywhere."""
    letters = "".join(word[0] for word in org.name.split()[:2]).upper()
    return format_html('<span class="mark t{} {}" aria-hidden="true">{}</span>', org.pk % 6, size, letters)


@register.inclusion_tag("desk/_avatar.html")
def avatar(person):
    return {"person": person}


@register.inclusion_tag("desk/_bars.html")
def bars(chart, hue=""):
    top = max((r["value"] for r in chart["rows"]), default=0) or 1
    return {"chart": chart, "hue": hue, "rows": [{**r, "width": round(float(r["value"]) / float(top) * 100, 1)} for r in chart["rows"]]}
