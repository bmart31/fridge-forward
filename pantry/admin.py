from django.contrib import admin

from .models import Ingredient, IngredientAlias, MissingStaple, PantryItem, Recipe

admin.site.register(PantryItem)
admin.site.register(MissingStaple)


@admin.register(Ingredient)
class IngredientAdmin(admin.ModelAdmin):
    # SR-3.3: tick or untick "is staple" straight from the list, no code needed.
    # SCRUM-77: ingredients added in admin default to curated.
    list_display = ("name", "is_staple", "is_curated")
    list_editable = ("is_staple", "is_curated")
    list_filter = ("is_staple", "is_curated")
    search_fields = ("name",)
    ordering = ("name",)

    def get_changeform_initial_data(self, request):
        return {"is_curated": True}


@admin.register(IngredientAlias)
class IngredientAliasAdmin(admin.ModelAdmin):
    list_display = ("alias", "ingredient")
    search_fields = ("alias", "ingredient__name")


@admin.register(Recipe)
class RecipeAdmin(admin.ModelAdmin):
    filter_horizontal = ("ingredients",)
