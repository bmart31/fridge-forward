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

from .models import Ingredient, IngredientAlias, MissingStaple, PantryItem, normalise, resolve_ingredient
from .services import makeable_recipes


def staples_for(user):
    """SR-3.4: every staple, each annotated with whether this user has it."""
    missing = MissingStaple.objects.filter(user=user, ingredient=OuterRef("pk"))
    return list(
        Ingredient.objects.filter(is_staple=True)
        .annotate(has_it=~Exists(missing))
        .order_by("name")
    )


def page_context(user):
    # SR-2.5: built fresh on every request, so suggestions always match the
    # pantry as it is right now. Nothing here is cached.
    staples = staples_for(user)
    return {
        "pantry": PantryItem.objects.filter(user=user).select_related("ingredient").order_by("ingredient__name"),
        "recipes": makeable_recipes(user=user),
        "staples": staples,
        # Recipe cards grey out only the staples this user actually has.
        "available_staple_ids": {s.pk for s in staples if s.has_it},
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
    return render(request, "pantry/home.html", page_context(request.user))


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

    added = []
    for name in names:
        ingredient = resolve_ingredient(name)  # SCRUM-61: e.g. zucchini -> courgette
        try:
            with transaction.atomic():
                PantryItem.objects.create(user=request.user, ingredient=ingredient)
                # Report the stored name, so "zucchini" says "Added courgette".
                added.append(ingredient.name)
        except IntegrityError:  # SCRUM-50: unique_user_ingredient
            messages.info(request, f"{ingredient.name.capitalize()} is already in your list")
    if added:
        # SR-4.2 / SR-4.4: confirm what was added.
        messages.success(request, f"Added {', '.join(added)}")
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
