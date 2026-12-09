from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .models import (
    Ingredient,
    IngredientAlias,
    PantryItem,
    Recipe,
    _find_known_ingredient,
    close_ingredient_match,
    normalise,
    resolve_ingredient,
    singular_candidates,
)
from .services import makeable_recipes


def page_context(user, request=None):
    # SR-2.5: built fresh on every request, so suggestions always match the
    # pantry as it is right now. Nothing here is cached.
    has_recipes = Recipe.ingredients.through.objects.filter(ingredient_id=OuterRef("ingredient_id"))
    session = getattr(request, "session", None)
    suggestions = (
        session.pop("ingredient_suggestions")
        if session is not None and "ingredient_suggestions" in session
        else []
    )
    return {
        "pantry": (
            PantryItem.objects.filter(user=user)
            .select_related("ingredient")
            .annotate(used_in_recipes=Exists(has_recipes))
            .order_by("ingredient__name")
        ),
        "recipes": makeable_recipes(user=user),
        "ingredient_suggestions": suggestions,
    }


def after_change(request):
    """SR-2.5: what add/remove/swap return once the pantry has changed.

    HTMX requests get just the fridge list and suggestions, which HTMX swaps
    into the page. Normal form posts are redirected back to the home page
    (Post/Redirect/Get), which recalculates everything.
    """
    if request.headers.get("HX-Request"):
        return render(request, "pantry/_fridge_and_suggestions.html", page_context(request.user, request=request))
    return redirect("home")


def signup(request):
    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            return redirect("home")
    else:
        form = UserCreationForm()
    return render(request, "registration/signup.html", {"form": form})


@login_required
@never_cache  # SR-2.5: the back button must not show out-of-date suggestions
def home(request):
    return render(request, "pantry/home.html", page_context(request.user, request=request))


@login_required
@require_POST
def add_ingredient(request):
    # KUR-04: one text box; comma-separated lets you add several at once.
    raw = request.POST.get("names", "")
    names = [name for name in (normalise(part) for part in raw.split(",")) if name]
    if not names:
        # Shown by _fridge_and_suggestions.html, so it appears for both
        # HTMX swaps and normal form posts.
        messages.error(request, "Please enter at least one ingredient.")
        return after_change(request)

    suggestions = []
    seen_suggestion_ids = set()

    for name in names:
        existing = _find_known_ingredient(singular_candidates(name))
        if existing is None:
            suggestion = close_ingredient_match(name)
            ingredient, _ = Ingredient.objects.get_or_create(name=name)
            used_in_recipes = False
        else:
            ingredient = existing
            used_in_recipes = ingredient.recipes.exists()
            if not used_in_recipes and not ingredient.is_staple and not ingredient.aliases.exists():
                suggestion = close_ingredient_match(name, only_known_in_recipes=True)
            else:
                suggestion = None

        try:
            with transaction.atomic():
                item = PantryItem.objects.create(user=request.user, ingredient=ingredient)
        except IntegrityError:  # SCRUM-50: unique_user_ingredient
            messages.info(request, f"{ingredient.name.capitalize()} is already in your list")
            if suggestion:
                existing_item = PantryItem.objects.filter(user=request.user, ingredient=ingredient).first()
                if existing_item and existing_item.pk not in seen_suggestion_ids:
                    seen_suggestion_ids.add(existing_item.pk)
                    suggestions.append({"item_id": existing_item.pk, "typed": name, "suggestion": suggestion})
            continue

        if suggestion and item.pk not in seen_suggestion_ids:
            seen_suggestion_ids.add(item.pk)
            suggestions.append({"item_id": item.pk, "typed": name, "suggestion": suggestion})
        elif not used_in_recipes:
            messages.info(
                request,
                f"Added '{ingredient.name}'. No recipes use it yet, so it won't unlock any recipes for now.",
            )

    if suggestions:
        request.session["ingredient_suggestions"] = suggestions
    return after_change(request)


@login_required
@require_POST
def remove_ingredient(request, pk):
    # A missing item, or one that belongs to someone else, is ignored rather
    # than raising an error, so a double-click or stale page can't crash.
    item = PantryItem.objects.select_related("ingredient").filter(pk=pk, user=request.user).first()
    if item:
        name = item.ingredient.name
        item.delete()
        messages.success(request, f"Removed {name}")
    return after_change(request)


@login_required
@require_POST
def swap_ingredient(request, pk):
    """SR-4.7: one-click replacement of a typo/unknown pantry item with a suggestion."""
    item = PantryItem.objects.select_related("ingredient").filter(pk=pk, user=request.user).first()
    replacement = normalise(request.POST.get("replacement", ""))
    if item and replacement:
        old_ingredient = item.ingredient
        old_name = old_ingredient.name
        target = resolve_ingredient(replacement)
        with transaction.atomic():
            if PantryItem.objects.filter(user=request.user, ingredient=target).exclude(pk=item.pk).exists():
                item.delete()
                messages.info(request, f"Removed '{old_name}' ({target.name} is already in your list).")
            elif old_ingredient.pk != target.pk:
                item.ingredient = target
                item.save(update_fields=["ingredient"])
                messages.success(request, f"Replaced '{old_name}' with '{target.name}'.")

            if (
                old_ingredient.pk != target.pk
                and not old_ingredient.is_staple
                and not old_ingredient.recipes.exists()
                and not old_ingredient.aliases.exists()
                and not PantryItem.objects.filter(ingredient=old_ingredient).exists()
            ):
                old_ingredient.delete()
    return after_change(request)


@login_required
@require_GET
def search_ingredients(request):
    # SCRUM-60: autocomplete for the add box, once 2+ characters are typed.
    q = normalise(request.GET.get("q", ""))
    if len(q) < 2:
        return JsonResponse({"results": []})

    # SCRUM-61: aliases are suggested too, so "zuc" offers "zucchini".
    # Names starting with the text come first, then names containing it.
    limit = 10
    names = Ingredient.objects.values_list("name", flat=True)
    aliases = IngredientAlias.objects.values_list("alias", flat=True)
    starts = sorted(
        set(names.filter(name__istartswith=q).order_by("name")[:limit])
        | set(aliases.filter(alias__istartswith=q).order_by("alias")[:limit])
    )
    results = starts[:limit]
    if len(results) < limit:
        contains = sorted(
            set(names.filter(name__icontains=q).exclude(name__istartswith=q).order_by("name")[:limit])
            | set(aliases.filter(alias__icontains=q).exclude(alias__istartswith=q).order_by("alias")[:limit])
        )
        results += contains[: limit - len(results)]
    return JsonResponse({"results": results})
