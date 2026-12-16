from functools import reduce
from operator import or_

from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q, Subquery

from .models import (
    DIETS,
    Ingredient,
    PantryItem,
    Recipe,
    UserPreferences,
    available_staples,
    with_allergen_codes,
)


def conflicting_ingredients(user):
    """SR-6.3: ingredients this user must never be offered, as a subquery.

    An ingredient conflicts if it has one of the user's allergens, is ruled
    out by one of their diets (DIETS), or, once they have set any preference,
    has not been tagged yet (blank source), since we can't vouch for it.

    The user's preferences are read inside the SQL (EXISTS subqueries), not
    fetched first, so this adds no queries of its own.
    """
    prefs = UserPreferences.objects.filter(user=user)
    chosen_allergens = UserPreferences.allergens.through.objects.filter(
        userpreferences__user=user
    ).values("allergen_id")

    conflict = Q(allergens__in=chosen_allergens)
    any_preference = Q(allergens__isnull=False)
    for key, diet in DIETS.items():
        any_preference |= Q(**{key: True})
        rules = []
        if diet["sources"]:
            rules.append(Q(source__in=diet["sources"]))
        if diet["allergens"]:
            rules.append(Q(allergens__code__in=diet["allergens"]))
        conflict |= reduce(or_, rules) & Q(Exists(prefs.filter(**{key: True})))
    conflict |= Q(source="") & Q(Exists(prefs.filter(any_preference)))
    return Ingredient.objects.filter(conflict).values("pk")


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

    SCRUM-86: sort by the earliest use-by date among each recipe's pantry
    ingredients (no date last), then by name.

    SR-3.4: a staple the user has unticked in "Kitchen basics" (MissingStaple)
    is no longer assumed, so it must be in the pantry like any other
    ingredient. Both lookups are subqueries, so the query count is unchanged.

    SR-6.3: recipes with any ingredient that conflicts with the user's diets
    or allergies (see conflicting_ingredients) are left out. The prefetched
    ingredients carry their allergen codes for the card badges. Both are
    done in SQL, so this is still 2 queries.

    Returns an empty list if nothing matches.
    """
    items = PantryItem.objects.filter(user=user) if user is not None else PantryItem.objects.all()
    have = items.values("ingredient_id")
    dated_items = items.filter(
        ingredient__recipes=OuterRef("pk"),
        use_by__isnull=False,
    ).order_by("use_by", "ingredient__name")
    staples = available_staples(user).values("pk")
    recipes = Recipe.objects.annotate(
        needed=Count("ingredients", distinct=True),
        matched=Count(
            "ingredients",
            filter=Q(ingredients__in=have) | Q(ingredients__in=staples),
            distinct=True,
        ),
        earliest_use_by=Subquery(dated_items.values("use_by")[:1]),
        earliest_ingredient_name=Subquery(dated_items.values("ingredient__name")[:1]),
    ).filter(needed__gt=0, matched=F("needed"))
    if user is not None:
        recipes = recipes.exclude(ingredients__in=conflicting_ingredients(user))
    return list(
        recipes.order_by(F("earliest_use_by").asc(nulls_last=True), "name", "pk").prefetch_related(
            Prefetch("ingredients", queryset=with_allergen_codes(Ingredient.objects.all()))
        )
    )
