import re

from django.conf import settings
from django.db import models
from django.utils import timezone


def normalise(name):
    return name.strip().lower()


def singular_candidates(cleaned):
    """SCRUM-62: `cleaned` plus its simple -es/-s singulars, most literal first.

    "tomatoes" -> ["tomatoes", "tomato", "tomatoe"]. Only a candidate that
    already exists is ever used, so words like "hummus" are left alone.
    """
    candidates = [cleaned]
    for suffix in ("es", "s"):
        if cleaned.endswith(suffix) and len(cleaned) > len(suffix):
            candidates.append(cleaned[: -len(suffix)])
    return candidates


class IngredientManager(models.Manager):
    def get_by_natural_key(self, name):
        return self.get(name=normalise(name))


class Ingredient(models.Model):
    """An ingredient name. Shared by the pantry and recipes."""
    name = models.CharField(max_length=100, unique=True)
    # SR-3.3: staples (salt, pepper, oil, water...) are assumed to be in every
    # kitchen, so recipe matching treats them as always available (SR-3.1).
    # Editable in the Django admin.
    is_staple = models.BooleanField(default=False)

    objects = IngredientManager()

    def natural_key(self):
        # Lets fixtures refer to ingredients by name, e.g. ["egg"], not by id.
        return (self.name,)

    def save(self, *args, **kwargs):
        self.name = normalise(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class IngredientAlias(models.Model):
    """Alternative name that maps to a canonical Ingredient."""
    alias = models.CharField(max_length=100, unique=True)
    ingredient = models.ForeignKey(Ingredient, on_delete=models.CASCADE, related_name="aliases")

    class Meta:
        verbose_name_plural = "ingredient aliases"

    def save(self, *args, **kwargs):
        self.alias = normalise(self.alias)
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.alias} -> {self.ingredient.name}"


def resolve_ingredient(name):
    """Return the canonical Ingredient for `name`.

    Tries the name as typed, then its simple singulars (SCRUM-62), each as an
    alias (SCRUM-61) and as an ingredient, so "zucchinis" -> courgette and
    "eggs" -> egg. Creates a new ingredient only if nothing matches.
    """
    cleaned = normalise(name)
    candidates = singular_candidates(cleaned)
    aliases = {
        a.alias: a.ingredient
        for a in IngredientAlias.objects.select_related("ingredient").filter(alias__in=candidates)
    }
    ingredients = {i.name: i for i in Ingredient.objects.filter(name__in=candidates)}
    for candidate in candidates:
        if candidate in aliases:
            return aliases[candidate]
        if candidate in ingredients:
            return ingredients[candidate]
    ingredient, _ = Ingredient.objects.get_or_create(name=cleaned)
    return ingredient


def describe_use_by(use_by, today=None):
    """SCRUM-86: return (label, level, icon) for a use-by date, or None."""
    if use_by is None:
        return None
    if today is None:
        today = timezone.localdate()
    delta = (use_by - today).days
    if delta < 0:
        return ("Out of date", "expired", "\u26a0")
    if delta == 0:
        return ("Expires today", "today", "\u26a0")
    if delta == 1:
        return ("Expires tomorrow", "soon", "\u23f3")
    level = "soon" if delta <= 2 else "later"
    return (f"Expires in {delta} days", level, "\u23f3")


class PantryItem(models.Model):
    """KUR-01: an ingredient the user currently has."""
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="pantry_items",
    )
    ingredient = models.ForeignKey(Ingredient, on_delete=models.CASCADE)
    added_at = models.DateTimeField(auto_now_add=True)
    # SR-7.1: optional use-by date recorded after quick-adding an item.
    use_by = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "ingredient"], name="unique_user_ingredient"),
        ]

    def expiry_info(self, today=None):
        """Return dict with text label, severity level, and icon, or None."""
        info = describe_use_by(self.use_by, today=today)
        if info is None:
            return None
        label, level, icon = info
        return {"label": label, "level": level, "icon": icon}

    def __str__(self):
        return self.ingredient.name


class Recipe(models.Model):
    name = models.CharField(max_length=200)
    ingredients = models.ManyToManyField(Ingredient, related_name="recipes")
    instructions = models.TextField(blank=True)

    def expiry_callout(self, today=None):
        """SCRUM-86: card note for the earliest-expiring pantry ingredient."""
        use_by = getattr(self, "earliest_use_by", None)
        name = getattr(self, "earliest_ingredient_name", None)
        if not use_by or not name:
            return None
        label, level, icon = describe_use_by(use_by, today=today)
        return {"text": f"Uses your {name} ({label.lower()})", "level": level, "icon": icon}

    def steps(self):
        """SR-2.4: the method split into steps, one per line or sentence."""
        return [
            s.strip()
            for line in self.instructions.splitlines()
            for s in re.split(r"(?<=[.!?])\s+", line)
            if s.strip()
        ]

    def __str__(self):
        return self.name
