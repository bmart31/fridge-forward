# SCRUM-48: every pantry item must belong to a user. Rows left over from the
# single-user version have no owner and nobody can see them, so remove them
# before making the column NOT NULL.

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def delete_unowned_pantry_items(apps, schema_editor):
    PantryItem = apps.get_model("pantry", "PantryItem")
    PantryItem.objects.filter(user__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("pantry", "0004_pantryitem_user_alter_pantryitem_ingredient_and_more"),
    ]

    operations = [
        migrations.RunPython(delete_unowned_pantry_items, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="pantryitem",
            name="user",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="pantry_items",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
