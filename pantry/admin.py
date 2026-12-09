from django.contrib import admin

from .models import Ingredient, IngredientAlias, MissingStaple, PantryItem, Recipe

admin.site.register(PantryItem)
admin.site.register(MissingStaple)


@admin.register(Ingredient)
class IngredientAdmin(admin.ModelAdmin):
    # SR-3.3: tick or untick "is staple" straight from the list, no code needed.
    list_display = ("name", "is_staple")
    list_editable = ("is_staple",)
    list_filter = ("is_staple",)
    search_fields = ("name",)
    ordering = ("name",)


@admin.register(IngredientAlias)
class IngredientAliasAdmin(admin.ModelAdmin):
    list_display = ("alias", "ingredient")
    search_fields = ("alias", "ingredient__name")


@admin.register(Recipe)
class RecipeAdmin(admin.ModelAdmin):
    filter_horizontal = ("ingredients",)
