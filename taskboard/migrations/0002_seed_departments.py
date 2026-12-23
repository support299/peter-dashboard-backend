"""Peter's departments (Dec 22 2026)."""

from django.db import migrations

DEPARTMENTS = [
    "Office",
    "Sales",
    "Operations",
    "Admin",
    "Quality Control",
    "Inventory",
    "Marketing",
    "Accounting",
    "Advertising",
    "Automations",
    "Misc Tasks",
]


def seed(apps, schema_editor):
    Department = apps.get_model("taskboard", "Department")
    for order, name in enumerate(DEPARTMENTS, start=1):
        Department.objects.get_or_create(name=name, defaults={"order": order})


class Migration(migrations.Migration):
    dependencies = [("taskboard", "0001_initial")]

    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
