from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .forms import DeleteAccountForm, PreferencesForm, SignUpForm
from .models import (
    Ingredient,
    IngredientAlias,
    MissingStaple,
    PantryItem,
    Recipe,
    UserPreferences,
    _find_known_ingredient,
    close_ingredient_match,
    normalise,
    preferences_summary,
    resolve_ingredient,
    singular_candidates,
)
from .services import makeable_recipes


def staples_for(user):
    """SR-3.4: every staple, each annotated with whether this user has it."""
    missing = MissingStaple.objects.filter(user=user, ingredient=OuterRef("pk"))
    return list(
        Ingredient.objects.filter(is_staple=True)
        .annotate(has_it=~Exists(missing))
        .order_by("name")
    )


def page_context(user, request=None):
    # SR-2.5: built fresh on every request, so suggestions always match the
    # pantry as it is right now. Nothing here is cached.
    staples = staples_for(user)
    has_recipes = Recipe.ingredients.through.objects.filter(ingredient_id=OuterRef("ingredient_id"))
    # SR-4.7: "Did you mean...?" prompts saved by add_ingredient, shown once.
    session = getattr(request, "session", None)
    suggestions = (
        session.pop("ingredient_suggestions")
        if session is not None and "ingredient_suggestions" in session
        else []
    )
    # SCRUM-93: one-time "Cooked X — removed Y. [Undo]" banner.
    undo_cooked_banner = (
        session.pop("undo_cooked_banner")
        if session is not None and "undo_cooked_banner" in session
        else None
    )
    return {
        "pantry": (
            PantryItem.objects.filter(user=user)
            .select_related("ingredient")
            .annotate(used_in_recipes=Exists(has_recipes))
            .order_by("ingredient__name")
        ),
        "recipes": makeable_recipes(user=user),
        # SR-6.2: "Showing vegetarian, nut-free recipes (change)".
        "preferences_summary": preferences_summary(user),
        "staples": staples,
        # Recipe cards grey out only the staples this user actually has.
        "available_staple_ids": {s.pk for s in staples if s.has_it},
        "ingredient_suggestions": suggestions,
        "undo_cooked_banner": undo_cooked_banner,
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
        form = SignUpForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            return redirect("home")
    else:
        form = SignUpForm()
    return render(request, "registration/signup.html", {"form": form})


@login_required
def account(request):
    """KUR-05 / SCRUM-78: account details, change password and delete account."""
    return render(request, "pantry/account.html")


@login_required
def preferences(request):
    """SR-6.2: set diets and allergies once; saved to the account.

    A plain form post (Post/Redirect/Get), so it works without JavaScript.
    """
    prefs, _ = UserPreferences.objects.get_or_create(user=request.user)
    if request.method == "POST":
        form = PreferencesForm(request.POST, instance=prefs)
        if form.is_valid():
            form.save()
            messages.success(request, "Your preferences have been saved.")
            return redirect("home")
    else:
        form = PreferencesForm(instance=prefs)
    return render(request, "pantry/preferences.html", {"form": form})


@login_required
def delete_account(request):
    """KUR-05 / SCRUM-78: delete the user and all their data (GDPR right to erasure).

    PantryItem and MissingStaple rows go with the user (on_delete=CASCADE).
    Ingredients that only this user ever typed (not curated, not a staple,
    not in a recipe or alias, not in anyone else's pantry) are deleted too.
    """
    if request.method == "POST":
        form = DeleteAccountForm(request.user, request.POST)
        if form.is_valid():
            user = request.user
            typed_ids = list(PantryItem.objects.filter(user=user).values_list("ingredient_id", flat=True))
            with transaction.atomic():
                logout(request)
                user.delete()
                Ingredient.objects.filter(
                    pk__in=typed_ids,
                    is_curated=False,
                    is_staple=False,
                    recipes__isnull=True,
                    aliases__isnull=True,
                    pantryitem__isnull=True,
                    missingstaple__isnull=True,
                ).delete()
            return redirect("account_deleted")
    else:
        form = DeleteAccountForm(request.user)
    return render(request, "pantry/account_delete.html", {"form": form})


def account_deleted(request):
    return render(request, "pantry/account_deleted.html")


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

    # Each added item gets one line of feedback: "Added ..." (SCRUM-63),
    # a "Did you mean ...?" prompt, or a "no recipes use it yet" note (SR-4.7).
    added = []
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
        elif not used_in_recipes and not ingredient.is_staple:
            messages.info(
                request,
                f"Added '{ingredient.name}'. No recipes use it yet, so it won't unlock any recipes for now.",
            )
        else:
            # Report the stored name, so "zucchini" says "Added courgette".
            added.append(ingredient.name)

    if added:
        # SR-4.2 / SR-4.4: confirm what was added.
        messages.success(request, f"Added {', '.join(added)}")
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
def set_use_by(request, pk):
    """SR-7.1: set, change, or clear a pantry item's use-by date."""
    item = PantryItem.objects.select_related("ingredient").filter(pk=pk, user=request.user).first()
    if not item:
        return after_change(request)

    days_raw = request.POST.get("days", "").strip()
    if request.POST.get("clear"):
        item.use_by = None
        item.save(update_fields=["use_by"])
    elif days_raw:
        try:
            offset = int(days_raw)
        except ValueError:
            messages.error(request, "Please choose a valid use-by shortcut.")
        else:
            if 0 <= offset <= 3650:
                item.use_by = timezone.localdate() + timedelta(days=offset)
                item.save(update_fields=["use_by"])
            else:
                messages.error(request, "Please choose a valid use-by shortcut.")
    else:
        raw = request.POST.get("use_by", "").strip()
        if not raw:
            item.use_by = None
            item.save(update_fields=["use_by"])
        else:
            parsed = parse_date(raw)
            if parsed is None:
                messages.error(request, "Please enter a valid use-by date.")
            else:
                item.use_by = parsed
                item.save(update_fields=["use_by"])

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
@require_POST
def update_staples(request):
    """SR-3.4: save which staples ("Kitchen basics") this user has.

    The form sends the ids of the ticked staples; every other staple is
    recorded as missing. Ids that aren't staples are ignored.
    """
    ticked = set()
    for value in request.POST.getlist("staples"):
        try:
            ticked.add(int(value))
        except ValueError:
            continue
    staple_ids = set(Ingredient.objects.filter(is_staple=True).values_list("pk", flat=True))
    missing = staple_ids - ticked
    with transaction.atomic():
        MissingStaple.objects.filter(user=request.user).exclude(ingredient_id__in=missing).delete()
        already = set(
            MissingStaple.objects.filter(user=request.user).values_list("ingredient_id", flat=True)
        )
        MissingStaple.objects.bulk_create(
            MissingStaple(user=request.user, ingredient_id=pk) for pk in missing - already
        )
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
    # SCRUM-77: only curated ingredients (or those used in a recipe / alias) are offered.
    # Names starting with the text come first, then names containing it.
    limit = 10
    names = (
        Ingredient.objects.filter(
            Q(is_curated=True) | Q(recipes__isnull=False) | Q(aliases__isnull=False)
        )
        .distinct()
        .values_list("name", flat=True)
    )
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
