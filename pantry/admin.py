from django.contrib import admin

from .models import Ingredient, IngredientAlias, PantryItem, Recipe

admin.site.register(Ingredient)
admin.site.register(PantryItem)


@admin.register(IngredientAlias)
class IngredientAliasAdmin(admin.ModelAdmin):
    list_display = ("alias", "ingredient")
    search_fields = ("alias", "ingredient__name")


@admin.register(Recipe)
class RecipeAdmin(admin.ModelAdmin):
    filter_horizontal = ("ingredients",)
