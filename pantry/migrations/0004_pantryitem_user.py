# Generated for SCRUM-48: scope PantryItem to a user and remove unowned legacy rows.

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def delete_unowned_pantry_items(apps, schema_editor):
    PantryItem = apps.get_model("pantry", "PantryItem")
    PantryItem.objects.filter(user__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("pantry", "0003_singular_ingredient_names"),
    ]

    operations = [
        migrations.AddField(
            model_name="pantryitem",
            name="user",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="pantry_items",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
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
        migrations.AlterField(
            model_name="pantryitem",
            name="ingredient",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                to="pantry.ingredient",
            ),
        ),
        migrations.AddConstraint(
            model_name="pantryitem",
            constraint=models.UniqueConstraint(
                fields=("user", "ingredient"),
                name="unique_user_ingredient",
            ),
        ),
    ]
