from uuid import uuid4

from django.db import migrations
from django.db.models import F


def fill(apps, schema_editor):
    User, Lead = apps.get_model("desk", "User"), apps.get_model("desk", "Lead")
    for user in User.objects.all():  # adding the column gave every existing person the same token
        user.calendar_token = uuid4()
        user.save(update_fields=["calendar_token"])
    Lead.objects.filter(stage__kind__in=["won", "lost"], closed_at=None).update(closed_at=F("last_activity"))


class Migration(migrations.Migration):
    dependencies = [("desk", "0003_full_application")]
    operations = [migrations.RunPython(fill, migrations.RunPython.noop)]
