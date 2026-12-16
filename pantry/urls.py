from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("signup/", views.signup, name="signup"),
    path("add/", views.add_ingredient, name="add_ingredient"),
    path("remove/<int:pk>/", views.remove_ingredient, name="remove_ingredient"),
    path("cooked/<int:pk>/", views.confirm_cooked, name="confirm_cooked"),
    path("cooked/<int:pk>/done/", views.cooked_recipe, name="cooked_recipe"),
    path("cooked/undo/", views.undo_cooked, name="undo_cooked"),
    path("ingredients/search", views.search_ingredients, name="search_ingredients"),
]
