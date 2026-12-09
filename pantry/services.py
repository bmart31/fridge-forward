from django.db.models import Count, F, Q

from .models import PantryItem, Recipe


def makeable_recipes(user=None):
    """KUR-02 / KUR-03: only recipes whose every ingredient is in the pantry.

    SR-2.3: matching runs in the database. Each recipe's ingredients are
    counted, along with how many of those are in the pantry, and a recipe is
    kept only when the two numbers are equal. Only the matching recipes are
    fetched, and their ingredients are prefetched, so this always takes at
    most 2 queries however many recipes exist.

    SR-3.1: staples (Ingredient.is_staple, see SR-3.3) count as available
    whether or not they are in the pantry, so a recipe needing egg + salt
    matches a pantry of just egg. Every other ingredient must be in the
    pantry; there are no partial matches.

    Returns an empty list if nothing matches.
    """
    items = PantryItem.objects.filter(user=user) if user is not None else PantryItem.objects.all()
    have = items.values("ingredient_id")
    return list(
        Recipe.objects.annotate(
            needed=Count("ingredients", distinct=True),
            matched=Count(
                "ingredients",
                filter=Q(ingredients__in=have) | Q(ingredients__is_staple=True),
                distinct=True,
            ),
        )
        .filter(needed__gt=0, matched=F("needed"))
        .order_by("name", "pk")
        .prefetch_related("ingredients")
    )
