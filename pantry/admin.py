from django.contrib import admin

from .models import DIETS, Allergen, Ingredient, IngredientAlias, MissingStaple, PantryItem, Recipe, UserPreferences

admin.site.register(PantryItem)
admin.site.register(MissingStaple)


@admin.register(Allergen)
class AllergenAdmin(admin.ModelAdmin):
    list_display = ("name", "code")


@admin.register(Ingredient)
class IngredientAdmin(admin.ModelAdmin):
    # SR-3.3: tick or untick "is staple" straight from the list, no code needed.
    # SCRUM-77: ingredients added in admin default to curated.
    # SR-6.1: diet source and allergens are shown and editable here too.
    list_display = ("name", "is_staple", "is_curated", "source", "allergen_list")
    list_editable = ("is_staple", "is_curated", "source")
    list_filter = ("is_staple", "is_curated", "source", "allergens")
    search_fields = ("name",)
    ordering = ("name",)
    filter_horizontal = ("allergens",)

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("allergens")

    @admin.display(description="Allergens")
    def allergen_list(self, obj):
        return ", ".join(sorted(a.name for a in obj.allergens.all())) or "-"

    def get_changeform_initial_data(self, request):
        return {"is_curated": True}


@admin.register(IngredientAlias)
class IngredientAliasAdmin(admin.ModelAdmin):
    list_display = ("alias", "ingredient")
    search_fields = ("alias", "ingredient__name")


@admin.register(Recipe)
class RecipeAdmin(admin.ModelAdmin):
    filter_horizontal = ("ingredients",)
    readonly_fields = ("derived_allergens", "derived_diets")

    @admin.display(description="Allergens (from ingredients)")
    def derived_allergens(self, obj):
        return ", ".join(obj.allergens()) if obj.pk else "-"

    @admin.display(description="Suits (from ingredients)")
    def derived_diets(self, obj):
        return ", ".join(DIETS[d]["label"] for d in obj.suitable_diets()) if obj.pk else "-"


@admin.register(UserPreferences)
class UserPreferencesAdmin(admin.ModelAdmin):
    list_display = ("user", "vegetarian", "vegan", "gluten_free", "dairy_free")
    filter_horizontal = ("allergens",)
