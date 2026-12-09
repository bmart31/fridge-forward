from django.db import migrations

ALIASES = {
    "zucchini": "courgette",
    "eggplant": "aubergine",
    "cilantro": "coriander",
    "scallion": "spring onion",
    "bell pepper": "pepper",
    "arugula": "rocket",
    "garbanzo bean": "chickpea",
    "cornstarch": "cornflour",
    "heavy cream": "double cream",
    "yogurt": "yoghurt",
}


def seed_aliases(apps, schema_editor):
    Ingredient = apps.get_model("pantry", "Ingredient")
    IngredientAlias = apps.get_model("pantry", "IngredientAlias")
    for alias, canonical in ALIASES.items():
        alias = alias.strip().lower()
        canonical = canonical.strip().lower()
        ingredient, _ = Ingredient.objects.get_or_create(name=canonical)
        IngredientAlias.objects.get_or_create(alias=alias, defaults={"ingredient": ingredient})


def unseed_aliases(apps, schema_editor):
    IngredientAlias = apps.get_model("pantry", "IngredientAlias")
    IngredientAlias.objects.filter(alias__in=[a.strip().lower() for a in ALIASES]).delete()


class Migration(migrations.Migration):
    dependencies = [("pantry", "0005_ingredientalias")]
    operations = [migrations.RunPython(seed_aliases, unseed_aliases)]
