from django.db import migrations

ROLES = ["Director", "Manager", "Employee", "Consultant", "Trainer"]
STAGES = {
    "services": ["New", "Contacted", "Discovery meeting", "Requirement and scoping", "Proposal sent", "Negotiation", "Won"],
    "training": ["New", "Contacted", "College visit or demo", "Proposal", "Approval and MoU", "Scheduled", "Delivered", "Renewal"],
    "radar": ["New", "Contacted", "Demo", "Pilot batch", "Quotation", "Subscribed", "Renewal"],
}


def seed(apps, schema_editor):
    Group, Stage = apps.get_model("auth", "Group"), apps.get_model("desk", "Stage")
    for role in ROLES:
        Group.objects.get_or_create(name=role)
    for line, names in STAGES.items():
        for order, name in enumerate(names, start=1):
            Stage.objects.create(line=line, name=name, order=order, kind="won" if name == "Won" else "open")
        Stage.objects.create(line=line, name="On hold", order=90, kind="hold")
        Stage.objects.create(line=line, name="Lost", order=91, kind="lost")


class Migration(migrations.Migration):
    dependencies = [("desk", "0001_initial"), ("auth", "0012_alter_user_first_name_max_length")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
