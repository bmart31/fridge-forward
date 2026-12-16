from django.db import migrations

# SR-6.1: the 14 UK major allergens (FSA list). A snapshot of
# models.UK_ALLERGENS, as migrations must not import app code.
ALLERGENS = [
    ("celery", "Celery"),
    ("gluten", "Gluten"),
    ("crustaceans", "Crustaceans"),
    ("eggs", "Eggs"),
    ("fish", "Fish"),
    ("lupin", "Lupin"),
    ("milk", "Milk"),
    ("molluscs", "Molluscs"),
    ("mustard", "Mustard"),
    ("nuts", "Tree nuts"),
    ("peanuts", "Peanuts"),
    ("sesame", "Sesame"),
    ("soya", "Soya"),
    ("sulphites", "Sulphites"),
]

# SR-6.1: tags for ingredients that may already exist (from earlier seed
# migrations, the staples, or a previous `loaddata recipes`), so existing
# databases are tagged without reloading the fixture. Keep in step with
# pantry/fixtures/recipes.json.
TAGS = {
    "apple": ("plant", []),
    "avocado": ("plant", []),
    "baked beans": ("plant", []),
    "banana": ("plant", []),
    "bell pepper": ("plant", []),
    "bread": ("plant", ["gluten"]),
    "butter": ("animal", ["milk"]),
    "carrot": ("plant", []),
    "cheese": ("animal", ["milk"]),
    "chicken": ("meat", []),
    "chickpea": ("plant", []),
    "cocoa powder": ("plant", []),
    "cucumber": ("plant", []),
    "egg": ("animal", ["eggs"]),
    "feta": ("animal", ["milk"]),
    "flour": ("plant", ["gluten"]),
    "garlic": ("plant", []),
    "honey": ("animal", []),
    "lemon": ("plant", []),
    "lime": ("plant", []),
    "mayonnaise": ("animal", ["eggs", "mustard"]),
    "milk": ("animal", ["milk"]),
    "oats": ("plant", ["gluten"]),
    "oil": ("plant", []),
    "olive oil": ("plant", []),
    "onion": ("plant", []),
    "orange": ("plant", []),
    "pasta": ("plant", ["gluten"]),
    "peanut butter": ("plant", ["peanuts"]),
    "pepper": ("plant", []),
    "pesto": ("animal", ["milk", "nuts"]),
    "potato": ("plant", []),
    "red lentil": ("plant", []),
    "rice": ("plant", []),
    "salt": ("plant", []),
    "soy sauce": ("plant", ["soya", "gluten"]),
    "sugar": ("plant", []),
    "sweetcorn": ("plant", []),
    "tahini": ("plant", ["sesame"]),
    "tomato": ("plant", []),
    "tortilla": ("plant", ["gluten"]),
    "tuna": ("fish", ["fish"]),
    "vegetable stock": ("plant", ["celery"]),
    "water": ("plant", []),
    "yoghurt": ("animal", ["milk"]),
    # Targets of the aliases seeded in 0007, not used by any recipe yet.
    "aubergine": ("plant", []),
    "coriander": ("plant", []),
    "cornflour": ("plant", []),
    "courgette": ("plant", []),
    "double cream": ("animal", ["milk"]),
    "rocket": ("plant", []),
    "spring onion": ("plant", []),
}


def seed(apps, schema_editor):
    Allergen = apps.get_model("pantry", "Allergen")
    Ingredient = apps.get_model("pantry", "Ingredient")
    allergens = {}
    for code, name in ALLERGENS:
        allergens[code], _ = Allergen.objects.update_or_create(code=code, defaults={"name": name})
    for ingredient in Ingredient.objects.filter(name__in=TAGS):
        source, codes = TAGS[ingredient.name]
        ingredient.source = source
        ingredient.save(update_fields=["source"])
        ingredient.allergens.set([allergens[c] for c in codes])


def unseed(apps, schema_editor):
    apps.get_model("pantry", "Allergen").objects.all().delete()
    apps.get_model("pantry", "Ingredient").objects.update(source="")


class Migration(migrations.Migration):
    dependencies = [("pantry", "0013_allergens_and_preferences")]
    operations = [migrations.RunPython(seed, unseed)]
