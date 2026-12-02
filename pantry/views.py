from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .models import Ingredient, PantryItem, normalise
from .services import makeable_recipes


def page_context(user):
    # SR-2.5: built fresh on every request, so suggestions always match the
    # pantry as it is right now. Nothing here is cached.
    if not user.is_authenticated:
        return {
            "pantry": PantryItem.objects.none(),
            "recipes": [],
            "known_ingredients": Ingredient.objects.order_by("name"),
        }
    return {
        "pantry": PantryItem.objects.filter(user=user).select_related("ingredient").order_by("ingredient__name"),
        "recipes": makeable_recipes(user=user),
        "known_ingredients": Ingredient.objects.order_by("name"),
    }


def after_change(request):
    """SR-2.5: what add/remove return once the pantry has changed.

    HTMX requests get just the fridge list and suggestions, which HTMX swaps
    into the page. Normal form posts are redirected back to the home page
    (Post/Redirect/Get), which recalculates everything.
    """
    if request.headers.get("HX-Request"):
        return render(request, "pantry/_fridge_and_suggestions.html", page_context(request.user))
    return redirect("home")


@never_cache  # SR-2.5: the back button must not show out-of-date suggestions
def home(request):
    return render(request, "pantry/home.html", page_context(request.user))


@require_POST
def add_ingredient(request):
    if not request.user.is_authenticated:
        return after_change(request)

    # KUR-04: one text box; comma-separated lets you add several at once.
    raw = request.POST.get("names", "")
    names = [name for name in (normalise(part) for part in raw.split(",")) if name]
    if not names:
        # Shown by _fridge_and_suggestions.html, so it appears for both
        # HTMX swaps and normal form posts.
        messages.error(request, "Please enter at least one ingredient.")
        return after_change(request)

    for name in names:
        ingredient, _ = Ingredient.objects.get_or_create(name=name)
        PantryItem.objects.get_or_create(user=request.user, ingredient=ingredient)
    return after_change(request)


@require_POST
def remove_ingredient(request, pk):
    if not request.user.is_authenticated:
        return after_change(request)

    get_object_or_404(PantryItem, pk=pk, user=request.user).delete()
    return after_change(request)
