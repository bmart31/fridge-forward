from django.db import migrations

# SR-3.3: the default staples every user is assumed to have.
# More can be added (or these removed) in the Django admin.
STAPLES = ["salt", "pepper", "oil", "water"]


def seed_staples(apps, schema_editor):
    Ingredient = apps.get_model("pantry", "Ingredient")
    for name in STAPLES:
        ingredient, _ = Ingredient.objects.get_or_create(name=name)
        ingredient.is_staple = True
        ingredient.save(update_fields=["is_staple"])


def unseed_staples(apps, schema_editor):
    # Only clears the flag; the ingredients may be used by recipes or pantries.
    Ingredient = apps.get_model("pantry", "Ingredient")
    Ingredient.objects.filter(name__in=STAPLES).update(is_staple=False)


class Migration(migrations.Migration):
    dependencies = [("pantry", "0008_ingredient_is_staple")]
    operations = [migrations.RunPython(seed_staples, unseed_staples)]
