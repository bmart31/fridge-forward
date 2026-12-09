from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .models import Ingredient, PantryItem, normalise
from .services import makeable_recipes


def page_context(user):
    # SR-2.5: built fresh on every request, so suggestions always match the
    # pantry as it is right now. Nothing here is cached.
    return {
        "pantry": PantryItem.objects.filter(user=user).select_related("ingredient").order_by("ingredient__name"),
        "recipes": makeable_recipes(user=user),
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

    for name in names:
        ingredient, _ = Ingredient.objects.get_or_create(name=name)
        PantryItem.objects.get_or_create(user=request.user, ingredient=ingredient)
    return after_change(request)


@login_required
@require_POST
def remove_ingredient(request, pk):
    get_object_or_404(PantryItem, pk=pk, user=request.user).delete()
    return after_change(request)


@require_GET
def search_ingredients(request):
    q = normalise(request.GET.get("q", ""))
    if len(q) < 2:
        return JsonResponse({"results": []})

    limit = 10
    starts = list(
        Ingredient.objects.filter(name__istartswith=q)
        .order_by("name")
        .values_list("name", flat=True)[:limit]
    )
    if len(starts) < limit:
        contains = list(
            Ingredient.objects.filter(name__icontains=q)
            .exclude(name__istartswith=q)
            .order_by("name")
            .values_list("name", flat=True)[: limit - len(starts)]
        )
        results = starts + contains
    else:
        results = starts
    return JsonResponse({"results": results})
