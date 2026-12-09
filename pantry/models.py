import re

from django.conf import settings
from django.db import models


def normalise(name):
    return name.strip().lower()


class IngredientManager(models.Manager):
    def get_by_natural_key(self, name):
        return self.get(name=normalise(name))


class Ingredient(models.Model):
    """An ingredient name. Shared by the pantry and recipes."""
    name = models.CharField(max_length=100, unique=True)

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
    """Return the canonical Ingredient for `name`, resolving any alias first."""
    cleaned = normalise(name)
    alias = IngredientAlias.objects.select_related("ingredient").filter(alias=cleaned).first()
    if alias is not None:
        return alias.ingredient
    ingredient, _ = Ingredient.objects.get_or_create(name=cleaned)
    return ingredient


class PantryItem(models.Model):
    """KUR-01: an ingredient the user currently has."""
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="pantry_items",
    )
    ingredient = models.ForeignKey(Ingredient, on_delete=models.CASCADE)
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "ingredient"], name="unique_user_ingredient"),
        ]

    def __str__(self):
        return self.ingredient.name


class Recipe(models.Model):
    name = models.CharField(max_length=200)
    ingredients = models.ManyToManyField(Ingredient, related_name="recipes")
    instructions = models.TextField(blank=True)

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
