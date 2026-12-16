from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .models import Ingredient, IngredientAlias, PantryItem, Recipe, normalise, resolve_ingredient
from .services import makeable_recipes


def page_context(user, request=None):
    # SR-2.5: built fresh on every request, so suggestions always match the
    # pantry as it is right now. Nothing here is cached.
    session = getattr(request, "session", None)
    undo_cooked_banner = (
        session.pop("undo_cooked_banner")
        if session is not None and "undo_cooked_banner" in session
        else None
    )
    return {
        "pantry": PantryItem.objects.filter(user=user).select_related("ingredient").order_by("ingredient__name"),
        "recipes": makeable_recipes(user=user),
        "undo_cooked_banner": undo_cooked_banner,
    }


def after_change(request):
    """SR-2.5: what add/remove return once the pantry has changed.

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

    for name in names:
        ingredient = resolve_ingredient(name)  # SCRUM-61: e.g. zucchini -> courgette
        try:
            with transaction.atomic():
                PantryItem.objects.create(user=request.user, ingredient=ingredient)
        except IntegrityError:  # SCRUM-50: unique_user_ingredient
            messages.info(request, f"{ingredient.name.capitalize()} is already in your list")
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
@require_GET
def confirm_cooked(request, pk):
    """Show the non-staple ingredients in the user's pantry to remove after cooking."""
    recipe = get_object_or_404(Recipe, pk=pk)
    if request.GET.get("cancel") and request.headers.get("HX-Request"):
        return render(request, "pantry/_cooked_trigger.html", {"recipe": recipe})

    pantry_ingredient_ids = PantryItem.objects.filter(user=request.user).values("ingredient_id")
    removable_ingredients = recipe.ingredients.filter(
        is_staple=False,
        pk__in=pantry_ingredient_ids,
    ).order_by("name")
    context = {
        "recipe": recipe,
        "removable_ingredients": removable_ingredients,
    }
    if request.headers.get("HX-Request"):
        return render(request, "pantry/_cooked_confirm.html", context)
    return render(request, "pantry/cooked_confirm.html", context)


@login_required
@require_POST
def cooked_recipe(request, pk):
    """KUR-01 / KUR-03: batch-remove ticked non-staple ingredients after cooking."""
    recipe = get_object_or_404(Recipe, pk=pk)
    ingredient_ids = []
    for raw in request.POST.getlist("ingredients"):
        try:
            ingredient_ids.append(int(raw))
        except (TypeError, ValueError):
            continue

    if ingredient_ids:
        with transaction.atomic():
            removed = list(
                PantryItem.objects.filter(
                    user=request.user,
                    ingredient__is_staple=False,
                    ingredient__recipes=recipe,
                    ingredient_id__in=ingredient_ids,
                )
                .order_by("ingredient__name")
                .values_list("pk", "ingredient_id", "ingredient__name")
            )
            if removed:
                PantryItem.objects.filter(
                    user=request.user,
                    pk__in=[item_pk for item_pk, _, _ in removed],
                ).delete()
                snapshot = {
                    "recipe_name": recipe.name,
                    "ingredient_ids": [ing_id for _, ing_id, _ in removed],
                    "names": [name for _, _, name in removed],
                }
                request.session["undo_cooked"] = snapshot
                request.session["undo_cooked_banner"] = snapshot
    return after_change(request)


@login_required
@require_POST
def undo_cooked(request):
    """Restore ingredients removed by the user's most recent 'I cooked this' action."""
    snapshot = request.session.pop("undo_cooked", None)
    request.session.pop("undo_cooked_banner", None)
    if snapshot:
        ingredient_ids = snapshot.get("ingredient_ids", [])
        valid_ids = set(Ingredient.objects.filter(pk__in=ingredient_ids).values_list("pk", flat=True))
        if valid_ids:
            with transaction.atomic():
                existing_ids = set(
                    PantryItem.objects.filter(user=request.user, ingredient_id__in=valid_ids).values_list(
                        "ingredient_id", flat=True
                    )
                )
                to_create = [
                    PantryItem(user=request.user, ingredient_id=ing_id)
                    for ing_id in valid_ids
                    if ing_id not in existing_ids
                ]
                PantryItem.objects.bulk_create(to_create, ignore_conflicts=True)
            names = ", ".join(snapshot.get("names", []))
            if names:
                messages.success(request, f"Restored {names}.")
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
