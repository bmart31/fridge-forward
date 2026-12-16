from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("signup/", views.signup, name="signup"),
    path("account/", views.account, name="account"),
    path("preferences/", views.preferences, name="preferences"),
    path("account/delete/", views.delete_account, name="delete_account"),
    path("account/deleted/", views.account_deleted, name="account_deleted"),
    path("add/", views.add_ingredient, name="add_ingredient"),
    path("remove/<int:pk>/", views.remove_ingredient, name="remove_ingredient"),
    path("swap/<int:pk>/", views.swap_ingredient, name="swap_ingredient"),
    path("staples/", views.update_staples, name="update_staples"),
    path("cooked/<int:pk>/", views.confirm_cooked, name="confirm_cooked"),
    path("cooked/<int:pk>/done/", views.cooked_recipe, name="cooked_recipe"),
    path("cooked/undo/", views.undo_cooked, name="undo_cooked"),
    path("use-by/<int:pk>/", views.set_use_by, name="set_use_by"),
    path("ingredients/search", views.search_ingredients, name="search_ingredients"),
]
