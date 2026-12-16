from django.db import migrations, models


def mark_existing_curated(apps, schema_editor):
    Ingredient = apps.get_model("pantry", "Ingredient")
    Ingredient.objects.all().update(is_curated=True)


class Migration(migrations.Migration):

    dependencies = [
        ("pantry", "0010_missingstaple"),
    ]

    operations = [
        migrations.AddField(
            model_name="ingredient",
            name="is_curated",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(mark_existing_curated, migrations.RunPython.noop),
    ]
