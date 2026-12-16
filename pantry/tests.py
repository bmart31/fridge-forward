import time
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from .benchmark import create_dummy_recipes
from .models import Ingredient, IngredientAlias, PantryItem, Recipe, resolve_ingredient
from .services import makeable_recipes

User = get_user_model()


def make_recipe(name, *ingredients):
    r = Recipe.objects.create(name=name)
    r.ingredients.set([Ingredient.objects.get_or_create(name=i)[0] for i in ingredients])
    return r


class AuthTests(TestCase):
    """SCRUM-47: user accounts, sign-up, login/logout, and per-user pantries."""

    def test_logged_out_users_redirected_to_login(self):
        resp = self.client.get(reverse("home"))
        self.assertRedirects(resp, f"{reverse('login')}?next={reverse('home')}")

        post_resp = self.client.post(reverse("add_ingredient"), {"names": "egg"})
        self.assertRedirects(post_resp, f"{reverse('login')}?next={reverse('add_ingredient')}")

    def test_header_links_reflect_auth_state(self):
        login_page = self.client.get(reverse("login"))
        self.assertContains(login_page, f'href="{reverse("login")}"')
        self.assertContains(login_page, f'href="{reverse("signup")}"')
        self.assertNotContains(login_page, "Log out")

        user = User.objects.create_user(username="alice", password="strong-password-123")
        self.client.force_login(user)
        home_page = self.client.get(reverse("home"))
        self.assertContains(home_page, f'action="{reverse("logout")}"')
        self.assertContains(home_page, "Log out")

    def test_signup_logout_and_login_keeps_ingredients(self):
        signup_page = self.client.get(reverse("signup"))
        self.assertEqual(signup_page.status_code, 200)

        resp = self.client.post(
            reverse("signup"),
            {
                "username": "alice",
                "password1": "strong-password-123",
                "password2": "strong-password-123",
            },
        )
        self.assertRedirects(resp, reverse("home"))
        self.assertTrue(User.objects.filter(username="alice").exists())

        self.client.post(reverse("add_ingredient"), {"names": "tomato"})

        logout_resp = self.client.post(reverse("logout"))
        self.assertRedirects(logout_resp, reverse("login"))
        self.assertRedirects(
            self.client.get(reverse("home")),
            f"{reverse('login')}?next={reverse('home')}",
        )

        login_resp = self.client.post(
            reverse("login"),
            {"username": "alice", "password": "strong-password-123"},
        )
        self.assertRedirects(login_resp, reverse("home"))
        home_resp = self.client.get(reverse("home"))
        self.assertContains(home_resp, "tomato")

    def test_users_have_separate_pantries(self):
        alice = User.objects.create_user(username="alice", password="strong-password-123")
        bob = User.objects.create_user(username="bob", password="strong-password-123")

        self.client.force_login(alice)
        self.client.post(reverse("add_ingredient"), {"names": "egg"})
        alice_item = PantryItem.objects.get(user=alice)

        self.client.force_login(bob)
        bob_home = self.client.get(reverse("home"))
        self.assertNotContains(bob_home, "<li>\n        egg")
        self.assertEqual(bob_home.context["pantry"].count(), 0)

        delete_resp = self.client.post(reverse("remove_ingredient", args=[alice_item.pk]))
        # SCRUM-49: treated like a missing item - nothing is deleted, no confirmation.
        self.assertRedirects(delete_resp, reverse("home"))
        self.assertTrue(PantryItem.objects.filter(pk=alice_item.pk).exists())
        self.assertNotContains(self.client.get(reverse("home")), "Removed egg")


class UserPantryTests(TestCase):
    """SCRUM-48: PantryItem is scoped per user and persists across sessions."""

    def setUp(self):
        Recipe.objects.all().delete()
        make_recipe("Omelette", "egg", "butter")
        make_recipe("Cheese toast", "bread", "cheese")
        self.alice = User.objects.create_user(username="alice", password="strong-password-123")
        self.bob = User.objects.create_user(username="bob", password="strong-password-123")

    def test_two_users_have_separate_pantries_and_suggestions(self):
        self.client.force_login(self.alice)
        self.client.post(reverse("add_ingredient"), {"names": "egg, butter"})

        self.client.force_login(self.bob)
        self.client.post(reverse("add_ingredient"), {"names": "bread, cheese"})

        bob_home = self.client.get(reverse("home"))
        self.assertEqual(
            sorted(item.ingredient.name for item in bob_home.context["pantry"]),
            ["bread", "cheese"],
        )
        self.assertEqual([r.name for r in bob_home.context["recipes"]], ["Cheese toast"])
        self.assertNotContains(bob_home, "Omelette")

        self.client.force_login(self.alice)
        alice_home = self.client.get(reverse("home"))
        self.assertEqual(
            sorted(item.ingredient.name for item in alice_home.context["pantry"]),
            ["butter", "egg"],
        )
        self.assertEqual([r.name for r in alice_home.context["recipes"]], ["Omelette"])
        self.assertNotContains(alice_home, "Cheese toast")

    def test_same_ingredient_can_be_owned_by_two_users(self):
        self.client.force_login(self.alice)
        self.client.post(reverse("add_ingredient"), {"names": "egg"})
        self.client.force_login(self.bob)
        self.client.post(reverse("add_ingredient"), {"names": "egg"})

        bob_item = PantryItem.objects.get(user=self.bob)
        self.client.post(reverse("remove_ingredient", args=[bob_item.pk]))

        self.assertTrue(PantryItem.objects.filter(user=self.alice, ingredient__name="egg").exists())
        self.assertFalse(PantryItem.objects.filter(user=self.bob).exists())

    def test_items_persist_across_logout_and_login(self):
        self.assertTrue(self.client.login(username="alice", password="strong-password-123"))
        self.client.post(reverse("add_ingredient"), {"names": "bread, cheese"})
        self.client.logout()

        self.assertRedirects(
            self.client.get(reverse("home")),
            f"{reverse('login')}?next={reverse('home')}",
        )

        self.assertTrue(self.client.login(username="alice", password="strong-password-123"))
        alice_home = self.client.get(reverse("home"))
        self.assertEqual(
            sorted(item.ingredient.name for item in alice_home.context["pantry"]),
            ["bread", "cheese"],
        )
        self.assertEqual([r.name for r in alice_home.context["recipes"]], ["Cheese toast"])


class AddIngredientTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tester", password="strong-password-123")
        self.client.force_login(self.user)

    def test_home_has_visible_ingredient_label(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, '<label for="ingredient-input">Add an ingredient</label>', html=True)

    def test_add_one_item(self):  # KUR-01, KUR-04
        self.client.post(reverse("add_ingredient"), {"names": "  Egg  "})
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["egg"],
        )

    def test_add_comma_separated_and_normalised(self):  # KUR-01, KUR-04
        self.client.post(reverse("add_ingredient"), {"names": " Eggs , milk,,eggs"})
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["egg", "milk"],
        )

    def test_empty_input_is_rejected(self):
        for raw in ("", "   ", ", , "):
            with self.subTest(raw=raw):
                resp = self.client.post(reverse("add_ingredient"), {"names": raw}, follow=True)
                self.assertFalse(PantryItem.objects.filter(user=self.user).exists())
                self.assertContains(resp, "Please enter at least one ingredient.")

    def test_duplicate_ingredient_shows_message_and_keeps_one_entry(self):
        self.client.post(reverse("add_ingredient"), {"names": "tomato"})
        resp = self.client.post(reverse("add_ingredient"), {"names": "tomato"}, follow=True)
        self.assertEqual(PantryItem.objects.filter(ingredient__name="tomato").count(), 1)
        self.assertContains(resp, "Tomato is already in your list")

    def test_duplicate_check_ignores_capitalisation_and_whitespace(self):
        self.client.post(reverse("add_ingredient"), {"names": "tomato"})
        for variant in ("Tomato", " tomato ", "TOMATO"):
            with self.subTest(variant=variant):
                resp = self.client.post(reverse("add_ingredient"), {"names": variant}, follow=True)
                self.assertEqual(PantryItem.objects.filter(ingredient__name="tomato").count(), 1)
                self.assertContains(resp, "Tomato is already in your list")

        htmx_resp = self.client.post(
            reverse("add_ingredient"),
            {"names": "  ToMaTo  "},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(htmx_resp.status_code, 200)
        self.assertEqual(PantryItem.objects.filter(ingredient__name="tomato").count(), 1)
        self.assertContains(htmx_resp, "Tomato is already in your list")

    def test_duplicate_check_is_per_user(self):
        self.client.post(reverse("add_ingredient"), {"names": "tomato"})
        other = User.objects.create_user(username="other", password="strong-password-123")
        self.client.force_login(other)
        resp = self.client.post(reverse("add_ingredient"), {"names": "tomato"}, follow=True)
        self.assertNotContains(resp, "already in your list")
        self.assertTrue(PantryItem.objects.filter(user=other, ingredient__name="tomato").exists())

    def test_remove(self):
        self.client.post(reverse("add_ingredient"), {"names": "tomato"})
        item = PantryItem.objects.get(user=self.user)
        resp = self.client.post(reverse("remove_ingredient", args=[item.pk]), follow=True)
        self.assertFalse(PantryItem.objects.filter(user=self.user).exists())
        self.assertContains(resp, "Removed tomato")

    def test_remove_button_is_post_with_csrf_and_accessible_label(self):
        self.client.post(reverse("add_ingredient"), {"names": "tomato"})
        item = PantryItem.objects.get(user=self.user)
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, f'method="post" action="{reverse("remove_ingredient", args=[item.pk])}"')
        self.assertContains(resp, 'name="csrfmiddlewaretoken"')
        self.assertContains(resp, 'aria-label="Remove tomato"')

    def test_remove_requires_post(self):
        self.client.post(reverse("add_ingredient"), {"names": "tomato"})
        item = PantryItem.objects.get(user=self.user)
        resp = self.client.get(reverse("remove_ingredient", args=[item.pk]))
        self.assertEqual(resp.status_code, 405)
        self.assertTrue(PantryItem.objects.filter(pk=item.pk).exists())

    def test_remove_missing_item_does_not_crash(self):
        resp = self.client.post(reverse("remove_ingredient", args=[99999]), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Removed")

        htmx_resp = self.client.post(reverse("remove_ingredient", args=[99999]), HTTP_HX_REQUEST="true")
        self.assertEqual(htmx_resp.status_code, 200)
        self.assertNotContains(htmx_resp, "Removed")


class IngredientListDisplayTests(TestCase):
    """SCRUM-51: full ingredient list, count, alphabetical order, and empty state on home."""

    def setUp(self):
        self.user = User.objects.create_user(username="display", password="strong-password-123")
        self.client.force_login(self.user)

    def test_empty_state_shown_when_no_items(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, "My ingredients (0)")
        self.assertContains(resp, "You haven't added any ingredients yet")
        self.assertContains(resp, 'action="/add/"')
        self.assertContains(resp, "You can make")

    def test_list_count_alphabetical_order_and_suggestions_on_one_page(self):
        make_recipe("Cheese toast", "bread", "cheese")
        self.client.post(reverse("add_ingredient"), {"names": "zucchini, cheese, bread"})

        resp = self.client.get(reverse("home"))
        html = resp.content.decode()
        self.assertContains(resp, "My ingredients (3)")
        self.assertNotContains(resp, "You haven't added any ingredients yet")
        pantry_ul = html.split("<ul>", 1)[1].split("</ul>", 1)[0]
        self.assertLess(pantry_ul.index("bread"), pantry_ul.index("cheese"))
        self.assertLess(pantry_ul.index("cheese"), pantry_ul.index("courgette"))
        self.assertContains(resp, 'action="/add/"')
        self.assertContains(resp, "You can make")
        self.assertContains(resp, "Cheese toast")


class PluralNormalisationTests(TestCase):
    """SCRUM-62: simple plurals resolve to existing singular ingredients without breaking -s words."""

    def setUp(self):
        self.user = User.objects.create_user(username="plurals", password="strong-password-123")
        self.client.force_login(self.user)

    def test_eggs_matches_egg_recipes(self):
        Recipe.objects.all().delete()
        make_recipe("Omelette", "egg", "butter")
        self.client.post(reverse("add_ingredient"), {"names": "Eggs, butter"})
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["butter", "egg"],
        )
        self.assertContains(self.client.get(reverse("home")), "Omelette")

    def test_tomatoes_normalises_to_tomato(self):
        self.assertEqual(resolve_ingredient("  Tomatoes ").name, "tomato")
        self.client.post(reverse("add_ingredient"), {"names": "TOMATOES"})
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["tomato"],
        )

    def test_potatoes_normalises_to_potato_when_singular_exists(self):
        Recipe.objects.all().delete()
        make_recipe("Mash", "potato", "butter")
        self.assertEqual(resolve_ingredient("Potatoes").name, "potato")
        self.client.post(reverse("add_ingredient"), {"names": "potatoes, butter"})
        self.assertContains(self.client.get(reverse("home")), "Mash")

    def test_words_ending_in_s_that_are_not_plurals_stay_intact(self):
        Recipe.objects.all().delete()
        make_recipe("Dip bowl", "hummus", "asparagus")
        self.assertEqual(resolve_ingredient("Hummus").name, "hummus")
        self.assertEqual(resolve_ingredient("Asparagus").name, "asparagus")

        self.client.post(reverse("add_ingredient"), {"names": "Hummus, Asparagus"})
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["asparagus", "hummus"],
        )
        self.assertContains(self.client.get(reverse("home")), "Dip bowl")

    def test_plural_of_an_alias_resolves_to_canonical(self):  # with SCRUM-61
        for raw, expected in [
            ("Zucchinis", "courgette"),
            ("scallions", "spring onion"),
            ("eggplants", "aubergine"),
            ("Garbanzo Beans", "chickpea"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(resolve_ingredient(raw).name, expected)
        self.assertFalse(Ingredient.objects.filter(name__in=["zucchinis", "garbanzo beans"]).exists())

    def test_saving_an_ingredient_keeps_its_name(self):
        # Plural folding happens when resolving user input, not in save(), so
        # creating "eggs" directly doesn't collide with the existing "egg".
        self.assertEqual(Ingredient.objects.create(name=" Eggs ").name, "eggs")


class IngredientAliasTests(TestCase):
    """SCRUM-61: alternative ingredient names map to canonical ingredients."""

    def setUp(self):
        self.user = User.objects.create_user(username="aliases", password="strong-password-123")
        self.client.force_login(self.user)

    def test_seeded_aliases_exist(self):
        self.assertGreaterEqual(IngredientAlias.objects.count(), 9)
        self.assertEqual(IngredientAlias.objects.get(alias="zucchini").ingredient.name, "courgette")
        self.assertEqual(IngredientAlias.objects.get(alias="eggplant").ingredient.name, "aubergine")
        self.assertEqual(IngredientAlias.objects.get(alias="cilantro").ingredient.name, "coriander")
        self.assertEqual(IngredientAlias.objects.get(alias="scallion").ingredient.name, "spring onion")
        self.assertEqual(IngredientAlias.objects.get(alias="garbanzo bean").ingredient.name, "chickpea")

    def test_adding_zucchini_stores_courgette_and_matches_recipe(self):
        make_recipe("Roasted courgette", "courgette", "olive oil")
        self.client.post(reverse("add_ingredient"), {"names": "Zucchini, olive oil"})

        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["courgette", "olive oil"],
        )
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, "Roasted courgette")

    def test_alias_lookup_is_case_and_whitespace_insensitive(self):
        for raw, expected in [
            ("  ZUCCHINI ", "courgette"),
            ("Eggplant", "aubergine"),
            ("  cIlAnTrO  ", "coriander"),
            ("Scallion", "spring onion"),
            ("GARBANZO BEAN", "chickpea"),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(resolve_ingredient(raw).name, expected)

    def test_bell_pepper_is_not_an_alias(self):
        # The recipe data uses "bell pepper"; mapping it to "pepper" would stop
        # those recipes ever matching, and "pepper" is ambiguous with black pepper.
        self.assertFalse(IngredientAlias.objects.filter(alias="bell pepper").exists())
        self.assertEqual(resolve_ingredient("Bell Pepper").name, "bell pepper")

    def test_adding_alias_and_canonical_does_not_duplicate_pantry_item(self):
        self.client.post(reverse("add_ingredient"), {"names": "Zucchini, courgette"})
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["courgette"],
        )

    def test_autocomplete_includes_aliases(self):  # with SCRUM-60's search endpoint
        def search(q):
            return self.client.get(reverse("search_ingredients"), {"q": q}).json()["results"]

        self.assertIn("zucchini", search("zuc"))
        self.assertIn("courgette", search("cour"))
        self.assertIn("cilantro", search("CIL"))
        self.assertEqual(search("ilan"), ["cilantro"])  # contains-match on aliases too


class IngredientSearchTests(TestCase):
    """SCRUM-60: ingredient search endpoint and 2-character autocomplete."""

    def setUp(self):
        self.user = User.objects.create_user(username="searcher", password="strong-password-123")
        self.client.force_login(self.user)
        Ingredient.objects.all().delete()
        for name in ("tomato", "tofu", "potato", "butter", "avocado"):
            Ingredient.objects.create(name=name)

    def test_search_requires_login(self):
        self.client.logout()
        resp = self.client.get(reverse("search_ingredients"), {"q": "to"})
        self.assertRedirects(resp, f"{reverse('login')}?next={reverse('search_ingredients')}%3Fq%3Dto")

    def test_fewer_than_two_characters_returns_nothing(self):
        for q in ("", "t", " t "):
            with self.subTest(q=q):
                resp = self.client.get(reverse("search_ingredients"), {"q": q})
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json(), {"results": []})

    def test_matches_istartswith_then_icontains_case_insensitively(self):
        resp = self.client.get(reverse("search_ingredients"), {"q": "  TO "})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"results": ["tofu", "tomato", "potato"]})

    def test_results_limited_to_ten(self):
        for i in range(15):
            Ingredient.objects.create(name=f"chili {i:02}")
        resp = self.client.get(reverse("search_ingredients"), {"q": "ch"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["results"]), 10)

    def test_home_datalist_starts_empty_and_loads_search_script(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, '<datalist id="known"></datalist>', html=True)
        self.assertNotContains(resp, '<option value="tomato">')
        self.assertContains(resp, reverse("search_ingredients"))


class MatchingTests(TestCase):
    """SCRUM-53: makeable_recipes() compares the pantry against each recipe.

    Test names carry SR-2.2 (recipe matching) / SR-3.1 (only makeable
    recipes shown) so they can be traced back to the requirements.
    """

    def setUp(self):
        # Migration 0002 seeds real recipes; remove them so each test
        # controls exactly which recipes exist.
        self.user = User.objects.create_user(username="matcher", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.omelette = make_recipe("Omelette", "egg", "butter")
        self.toast = make_recipe("Cheese toast", "bread", "cheese")

    def have(self, *names):
        for n in names:
            PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get_or_create(name=n)[0])

    def names(self):
        return sorted(r.name for r in makeable_recipes())

    def test_sr_2_2_sr_3_1_all_ingredients_returns_recipe(self):
        self.have("egg", "butter")
        self.assertEqual(makeable_recipes(), [self.omelette])

    def test_sr_2_2_sr_3_1_missing_one_ingredient_excludes_recipe(self):
        self.have("egg")  # no butter
        self.assertEqual(makeable_recipes(), [])

    def test_sr_2_2_extra_ingredients_still_returns_recipe(self):
        self.have("egg", "butter", "milk", "onion")
        self.assertEqual(makeable_recipes(), [self.omelette])

    def test_sr_2_2_sr_3_1_empty_pantry_returns_nothing(self):
        self.assertEqual(makeable_recipes(), [])

    def test_sr_2_2_sr_3_1_only_makeable_subset_returned(self):
        make_recipe("Pancakes", "egg", "milk", "flour")
        make_recipe("Buttered toast", "bread", "butter")
        self.have("egg", "butter", "bread")
        self.assertEqual(self.names(), ["Buttered toast", "Omelette"])

    def test_sr_3_1_no_match_shows_message_on_home(self):
        self.have("egg")
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, "No recipes found with your current ingredients")


class StapleTests(TestCase):
    """SCRUM-58 / SR-3.3: an editable list of staples everyone is assumed to have."""

    def setUp(self):
        self.admin = User.objects.create_superuser(username="admin", password="strong-password-123")
        self.client.force_login(self.admin)

    def test_sr_3_3_migration_seeds_the_four_default_staples(self):
        self.assertEqual(
            sorted(Ingredient.objects.filter(is_staple=True).values_list("name", flat=True)),
            ["oil", "pepper", "salt", "water"],
        )

    def test_sr_3_3_new_ingredients_are_not_staples(self):
        self.assertFalse(Ingredient.objects.create(name="Mango").is_staple)

    def test_sr_3_3_admin_lists_staple_column_and_filter(self):
        resp = self.client.get(reverse("admin:pantry_ingredient_changelist"), {"is_staple__exact": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "column-is_staple")
        self.assertEqual(
            sorted(i.name for i in resp.context["cl"].result_list),
            ["oil", "pepper", "salt", "water"],
        )

    def test_sr_3_3_admin_can_add_and_remove_staples_without_code(self):
        salt = Ingredient.objects.get(name="salt")
        butter, _ = Ingredient.objects.get_or_create(name="butter")
        url = reverse("admin:pantry_ingredient_changelist")
        page = self.client.get(url, {"q": "salt"})  # only salt in the list
        self.assertEqual(list(page.context["cl"].result_list), [salt])
        # Untick salt via list_editable on the changelist.
        resp = self.client.post(url + "?q=salt", {
            "form-TOTAL_FORMS": "1", "form-INITIAL_FORMS": "1",
            "form-MIN_NUM_FORMS": "0", "form-MAX_NUM_FORMS": "1000",
            "form-0-id": str(salt.pk), "_save": "Save",
        })
        self.assertEqual(resp.status_code, 302)
        salt.refresh_from_db()
        self.assertFalse(salt.is_staple)
        # Tick butter via its change form.
        resp = self.client.post(
            reverse("admin:pantry_ingredient_change", args=[butter.pk]),
            {"name": "butter", "is_staple": "on"},
        )
        self.assertEqual(resp.status_code, 302)
        butter.refresh_from_db()
        self.assertTrue(butter.is_staple)


class StapleMatchingTests(TestCase):
    """SCRUM-59 / SR-3.1: staples count as available in recipe matching."""

    def setUp(self):
        self.user = User.objects.create_user(username="staples", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.fried_egg = make_recipe("Fried egg", "egg", "salt", "oil")
        self.pancakes = make_recipe("Pancakes", "egg", "flour")

    def have(self, *names):
        for n in names:
            PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get_or_create(name=n)[0])

    def test_sr_3_1_recipe_needing_egg_and_salt_matches_pantry_of_just_egg(self):
        egg_salt = make_recipe("Boiled egg", "egg", "salt")
        self.have("egg")
        self.assertEqual(makeable_recipes(self.user), [egg_salt, self.fried_egg])

    def test_sr_3_1_recipe_needing_egg_and_flour_does_not_match_pantry_of_just_egg(self):
        self.have("egg")
        self.assertNotIn(self.pancakes, makeable_recipes(self.user))

    def test_sr_3_1_staples_do_not_make_up_for_missing_non_staples(self):
        self.have("salt", "oil")  # staples alone; still no egg
        self.assertEqual(makeable_recipes(self.user), [])

    def test_sr_3_1_staple_in_pantry_is_not_double_counted(self):
        self.have("egg", "salt")
        self.assertEqual(makeable_recipes(self.user), [self.fried_egg])

    def test_sr_3_1_unticking_a_staple_makes_it_required_again(self):
        self.have("egg")
        Ingredient.objects.filter(name="oil").update(is_staple=False)
        self.assertEqual(makeable_recipes(self.user), [])
        self.have("oil")
        self.assertEqual(makeable_recipes(self.user), [self.fried_egg])

    def test_sr_3_1_newly_ticked_staple_counts_as_available(self):
        Ingredient.objects.filter(name="flour").update(is_staple=True)
        self.have("egg")
        self.assertIn(self.pancakes, makeable_recipes(self.user))

    def test_sr_3_1_staples_shown_greyed_on_recipe_card(self):
        self.have("egg")
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, '<li class="staple">salt (staple)</li>', html=True)
        self.assertContains(resp, '<li class="staple">oil (staple)</li>', html=True)
        self.assertContains(resp, "<li>egg</li>", html=True)

    def test_sr_3_1_query_count_unchanged_by_staples(self):
        self.have("egg")
        with self.assertNumQueries(2):
            makeable_recipes(self.user)


class NoRecipesMessageTests(TestCase):
    """SCRUM-57 / SR-3.2: a clear message, and no recipes, when nothing matches."""

    MESSAGE = "No recipes found with your current ingredients"

    def setUp(self):
        self.user = User.objects.create_user(username="nomatch", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        make_recipe("Omelette", "egg", "butter", "salt")
        make_recipe("Cheese toast", "bread", "cheese")

    def have(self, *names):
        for n in names:
            PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get_or_create(name=n)[0])

    def test_sr_3_2_pantry_matching_nothing_shows_message_and_no_cards(self):
        self.have("egg", "bread")  # partial matches for both recipes
        resp = self.client.get(reverse("home"))
        self.assertEqual(resp.context["recipes"], [])
        self.assertContains(resp, self.MESSAGE)
        self.assertContains(resp, "Try adding more ingredients")
        self.assertNotContains(resp, 'class="recipe-card"')
        self.assertNotContains(resp, "Omelette")
        self.assertNotContains(resp, "Cheese toast")

    def test_sr_3_2_message_is_announced_to_screen_readers(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(
            resp,
            '<div class="no-recipes" role="status"><p>No recipes found with your current ingredients.</p>'
            "<p>Try adding more ingredients.</p></div>",
            html=True,
        )

    def test_sr_3_2_empty_pantry_shows_message(self):
        self.assertContains(self.client.get(reverse("home")), self.MESSAGE)

    def test_sr_3_2_message_hidden_when_a_recipe_matches(self):
        self.have("egg", "butter")
        resp = self.client.get(reverse("home"))
        self.assertNotContains(resp, self.MESSAGE)
        self.assertContains(resp, "<h3>Omelette</h3>", html=True)

    def test_sr_3_2_htmx_response_shows_message(self):
        resp = self.client.post(reverse("add_ingredient"), {"names": "egg"}, HTTP_HX_REQUEST="true")
        self.assertContains(resp, self.MESSAGE)
        self.assertNotContains(resp, 'class="recipe-card"')


class SuggestionsUpdateTests(TestCase):
    """SCRUM-56 / SR-2.5: suggestions update straight after add/remove."""

    CARD = "<h3>Cheese toast</h3>"

    def setUp(self):
        self.user = User.objects.create_user(username="suggestions", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        make_recipe("Cheese toast", "bread", "cheese")
        PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get(name="bread"))

    def add(self, names, **headers):
        return self.client.post(reverse("add_ingredient"), {"names": names}, **headers)

    def remove(self, name, **headers):
        item = PantryItem.objects.get(ingredient__name=name)
        return self.client.post(reverse("remove_ingredient", args=[item.pk]), **headers)

    def test_sr_2_5_add_last_missing_ingredient_recipe_appears(self):
        self.assertNotContains(self.client.get(reverse("home")), self.CARD, html=True)
        resp = self.add("cheese")
        self.assertRedirects(resp, reverse("home"))
        self.assertContains(self.client.get(resp.url), self.CARD, html=True)

    def test_sr_2_5_remove_ingredient_recipe_disappears(self):
        self.add("cheese")
        self.assertContains(self.client.get(reverse("home")), self.CARD, html=True)
        resp = self.remove("cheese")
        self.assertRedirects(resp, reverse("home"))
        page = self.client.get(resp.url)
        self.assertNotContains(page, self.CARD, html=True)
        self.assertContains(page, "No recipes found with your current ingredients")

    def test_sr_2_5_htmx_add_returns_updated_suggestions_without_full_page(self):
        resp = self.add("cheese", HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "pantry/_fridge_and_suggestions.html")
        self.assertTemplateNotUsed(resp, "pantry/home.html")
        self.assertContains(resp, self.CARD, html=True)
        self.assertContains(resp, 'aria-label="Remove cheese"')

    def test_sr_2_5_htmx_remove_returns_updated_suggestions(self):
        self.add("cheese")
        resp = self.remove("cheese", HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, self.CARD, html=True)
        self.assertContains(resp, "No recipes found with your current ingredients")

    def test_sr_2_5_home_page_is_never_cached(self):
        cache_control = self.client.get(reverse("home"))["Cache-Control"]
        for directive in ("no-cache", "no-store", "max-age=0"):
            self.assertIn(directive, cache_control)

    def test_sr_2_5_forms_work_without_javascript(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, f'action="{reverse("add_ingredient")}"')
        item = PantryItem.objects.get()
        self.assertContains(resp, f'action="{reverse("remove_ingredient", args=[item.pk])}"')


class PerformanceTests(TestCase):
    """SCRUM-54 / SR-2.3: suggestions stay fast with a large recipe database."""

    # session + user + pantry list + matching recipes + their ingredients
    HOME_QUERIES = 5

    def setUp(self):
        self.user = User.objects.create_user(username="perf", password="strong-password-123")
        self.client.force_login(self.user)

    def test_sr_2_3_query_count_does_not_grow_with_recipes(self):
        PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get(name="bread"))
        PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get(name="cheese"))
        make_recipe("Cheese toast", "bread", "cheese")
        with self.assertNumQueries(2):
            makeable_recipes(user=self.user)
        with self.assertNumQueries(self.HOME_QUERIES):
            self.client.get(reverse("home"))

        create_dummy_recipes(1000, user=self.user)
        with self.assertNumQueries(2):
            makeable_recipes(user=self.user)
        with self.assertNumQueries(self.HOME_QUERIES):
            self.client.get(reverse("home"))

    def test_sr_2_3_home_page_with_1000_recipes_under_2_seconds(self):
        expected = create_dummy_recipes(1000, user=self.user)
        start = time.perf_counter()
        resp = self.client.get(reverse("home"))
        elapsed = time.perf_counter() - start
        self.assertEqual(resp.status_code, 200)
        self.assertLess(elapsed, 2.0)
        dummy = [r for r in resp.context["recipes"] if r.name.startswith("Dummy recipe")]
        self.assertGreater(expected, 0)
        self.assertEqual(len(dummy), expected)

    def test_sr_2_3_benchmark_command_runs_and_rolls_back(self):
        before = Recipe.objects.count()
        out = StringIO()
        call_command("benchmark_suggestions", recipes=200, runs=1, stdout=out)
        self.assertIn("PASS", out.getvalue())
        self.assertEqual(Recipe.objects.count(), before)


class RecipeCardTests(TestCase):
    """SCRUM-55 / SR-2.4: each suggestion shows its name, ingredients and method."""

    def setUp(self):
        self.user = User.objects.create_user(username="cards", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.toast = make_recipe("Cheese toast", "bread", "cheese")
        self.toast.instructions = "Toast the bread. Add the cheese! Grill until bubbling."
        self.toast.save()
        make_recipe("Jam toast", "bread", "jam")  # makeable, no method
        for n in ["bread", "cheese", "jam"]:
            PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get(name=n))

    def test_sr_2_4_steps_split_on_sentences_and_lines(self):
        self.assertEqual(
            self.toast.steps(),
            ["Toast the bread.", "Add the cheese!", "Grill until bubbling."],
        )
        self.assertEqual(Recipe(instructions="Mix.\n\nBake for 1.5 hours").steps(), ["Mix.", "Bake for 1.5 hours"])
        self.assertEqual(Recipe(instructions="  ").steps(), [])

    def test_sr_2_4_card_shows_name_ingredients_and_numbered_method(self):
        resp = self.client.get(reverse("home"))
        self.assertTemplateUsed(resp, "pantry/_recipe_card.html")
        self.assertContains(resp, "<h3>Cheese toast</h3>", html=True)
        self.assertContains(resp, "<ul><li>bread</li><li>cheese</li></ul>", html=True)
        self.assertContains(
            resp,
            "<ol><li>Toast the bread.</li><li>Add the cheese!</li><li>Grill until bubbling.</li></ol>",
            html=True,
        )

    def test_sr_2_4_method_collapsed_behind_details(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, "<summary>Show method</summary>", count=2, html=True)
        self.assertNotContains(resp, "<details open")

    def test_sr_2_4_every_suggestion_has_all_three_parts(self):
        resp = self.client.get(reverse("home"))
        html = resp.content.decode()
        cards = html.split('<article class="recipe-card">')[1:]
        self.assertEqual(len(cards), len(resp.context["recipes"]))
        for card in cards:
            with self.subTest(card=card[:40]):
                self.assertIn("<h3>", card)
                self.assertIn("<h4>Ingredients</h4>", card)
                self.assertIn("<summary>Show method</summary>", card)
        self.assertContains(resp, "No method written yet.")  # Jam toast

    def test_sr_2_4_page_has_mobile_viewport(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, 'name="viewport" content="width=device-width, initial-scale=1"')


class RecipeFixtureTests(TestCase):
    """SCRUM-52: the recipe dataset in pantry/fixtures/recipes.json."""

    def setUp(self):
        call_command("loaddata", "recipes", verbosity=0)

    def test_at_least_25_recipes(self):
        self.assertGreaterEqual(Recipe.objects.count(), 25)

    def test_every_recipe_is_complete(self):
        for recipe in Recipe.objects.prefetch_related("ingredients"):
            with self.subTest(recipe=recipe.name):
                self.assertTrue(recipe.name.strip())
                self.assertTrue(recipe.instructions.strip())
                self.assertGreaterEqual(recipe.ingredients.count(), 1)

    def test_ingredient_names_are_normalised(self):
        for name in Ingredient.objects.values_list("name", flat=True):
            self.assertEqual(name, name.strip().lower())

    def test_some_recipes_need_only_a_few_ingredients(self):
        short = [r for r in Recipe.objects.prefetch_related("ingredients") if r.ingredients.count() <= 3]
        self.assertGreaterEqual(len(short), 5)

    def test_loading_twice_does_not_duplicate(self):
        recipes, ingredients = Recipe.objects.count(), Ingredient.objects.count()
        call_command("loaddata", "recipes", verbosity=0)
        self.assertEqual(Recipe.objects.count(), recipes)
        self.assertEqual(Ingredient.objects.count(), ingredients)

    def test_fixture_recipes_match_a_pantry(self):  # KUR-02 with real data
        user = User.objects.create_user(username="fixture", password="strong-password-123")
        for n in ["bread", "cheese"]:
            PantryItem.objects.create(user=user, ingredient=Ingredient.objects.get(name=n))
        self.assertIn("Cheese toast", [r.name for r in makeable_recipes()])


class SingularSeedTests(TestCase):
    def test_seed_ingredients_are_singular(self):  # migration 0003
        names = set(Ingredient.objects.values_list("name", flat=True))
        self.assertTrue({"egg", "tomato"} <= names)
        self.assertFalse({"eggs", "tomatoes"} & names)


class CookedConfirmationUITests(TestCase):
    """SCRUM-91: 'I cooked this' button and pre-ticked non-staple confirmation UI."""

    def setUp(self):
        self.user = User.objects.create_user(username="cook", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.fried_egg = make_recipe("Fried egg", "egg", "salt", "oil")
        self.toast = make_recipe("Cheese toast", "bread", "cheese")
        for n in ("egg", "salt", "bread", "cheese"):
            PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get(name=n))

    def test_every_recipe_card_shows_i_cooked_this_button(self):
        resp = self.client.get(reverse("home"))
        cards = resp.content.decode().split('<article class="recipe-card">')[1:]
        self.assertEqual(len(cards), 2)
        for card in cards:
            self.assertIn(">I cooked this</button>", card)
        self.assertContains(resp, f'action="{reverse("confirm_cooked", args=[self.fried_egg.pk])}"')
        self.assertContains(resp, f'hx-get="{reverse("confirm_cooked", args=[self.toast.pk])}"')

    def test_confirm_cooked_lists_only_pantry_non_staples_pre_ticked(self):
        egg = Ingredient.objects.get(name="egg")
        url = reverse("confirm_cooked", args=[self.fried_egg.pk])

        for headers in ({}, {"HTTP_HX_REQUEST": "true"}):
            with self.subTest(htmx=bool(headers)):
                resp = self.client.get(url, **headers)
                self.assertEqual(resp.status_code, 200)
                if headers:
                    self.assertTemplateUsed(resp, "pantry/_cooked_confirm.html")
                    self.assertTemplateNotUsed(resp, "pantry/cooked_confirm.html")
                else:
                    self.assertTemplateUsed(resp, "pantry/cooked_confirm.html")
                self.assertContains(
                    resp,
                    f'<input type="checkbox" name="ingredients" value="{egg.pk}" checked>',
                    html=True,
                )
                self.assertContains(resp, f'action="{reverse("cooked_recipe", args=[self.fried_egg.pk])}"')
                self.assertNotContains(resp, "salt")
                self.assertNotContains(resp, "oil")
                self.assertNotContains(resp, "bread")

    def test_htmx_cancel_restores_trigger_button(self):
        url = reverse("confirm_cooked", args=[self.fried_egg.pk])
        resp = self.client.get(url, {"cancel": "1"}, HTTP_HX_REQUEST="true")
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "pantry/_cooked_trigger.html")
        self.assertContains(resp, "I cooked this")

    def test_confirm_cooked_requires_login_and_404s_for_missing_recipe(self):
        missing_url = reverse("confirm_cooked", args=[99999])
        self.assertEqual(self.client.get(missing_url).status_code, 404)

        self.client.logout()
        url = reverse("confirm_cooked", args=[self.fried_egg.pk])
        self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")


class CookedBatchRemoveTests(TestCase):
    """SCRUM-92: batch-remove ticked non-staples in one POST and refresh suggestions."""

    def setUp(self):
        self.user = User.objects.create_user(username="batchcook", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.omelette = make_recipe("Omelette", "egg", "butter", "cheese")
        self.toast = make_recipe("Cheese toast", "bread", "cheese")
        for n in ("egg", "butter", "cheese", "bread", "salt"):
            PantryItem.objects.create(user=self.user, ingredient=Ingredient.objects.get(name=n))

    def test_batch_post_removes_ticked_keeps_unticked_and_updates_suggestions(self):
        egg = Ingredient.objects.get(name="egg")
        butter = Ingredient.objects.get(name="butter")
        url = reverse("cooked_recipe", args=[self.omelette.pk])

        resp = self.client.post(url, {"ingredients": [egg.pk, butter.pk]}, follow=True)
        self.assertRedirects(resp, reverse("home"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["bread", "cheese", "salt"],
        )
        self.assertNotContains(resp, "<h3>Omelette</h3>", html=True)
        self.assertContains(resp, "<h3>Cheese toast</h3>", html=True)
        self.assertContains(resp, "Cooked Omelette — removed butter, egg.")

    def test_htmx_batch_post_updates_pantry_and_suggestions_in_place(self):
        egg = Ingredient.objects.get(name="egg")
        butter = Ingredient.objects.get(name="butter")
        cheese = Ingredient.objects.get(name="cheese")
        url = reverse("cooked_recipe", args=[self.omelette.pk])

        resp = self.client.post(
            url,
            {"ingredients": [egg.pk, butter.pk, cheese.pk]},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "pantry/_fridge_and_suggestions.html")
        self.assertTemplateNotUsed(resp, "pantry/home.html")
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["bread", "salt"],
        )
        self.assertNotContains(resp, "<h3>Omelette</h3>", html=True)
        self.assertNotContains(resp, "<h3>Cheese toast</h3>", html=True)
        self.assertContains(resp, "No recipes found with your current ingredients")

    def test_batch_post_ignores_staples_unrelated_items_invalid_ids_and_other_users(self):
        bob = User.objects.create_user(username="bob", password="strong-password-123")
        egg = Ingredient.objects.get(name="egg")
        salt = Ingredient.objects.get(name="salt")
        bread = Ingredient.objects.get(name="bread")
        PantryItem.objects.create(user=bob, ingredient=egg)

        url = reverse("cooked_recipe", args=[self.omelette.pk])
        resp = self.client.post(
            url,
            {"ingredients": [salt.pk, bread.pk, "not-an-id", egg.pk]},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["bread", "butter", "cheese", "salt"],
        )
        self.assertTrue(PantryItem.objects.filter(user=bob, ingredient=egg).exists())

    def test_cooked_recipe_requires_post_and_login(self):
        url = reverse("cooked_recipe", args=[self.omelette.pk])
        self.assertEqual(self.client.get(url).status_code, 405)

        self.client.logout()
        self.assertRedirects(self.client.post(url), f"{reverse('login')}?next={url}")


class CookedUndoTests(TestCase):
    """SCRUM-93: 'Undo' action in cooked success feedback restores removed items."""

    def setUp(self):
        self.user = User.objects.create_user(username="undocook", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.toast = make_recipe("Cheese toast", "bread", "cheese")
        self.bread = Ingredient.objects.get(name="bread")
        self.cheese = Ingredient.objects.get(name="cheese")
        for ing in (self.bread, self.cheese):
            PantryItem.objects.create(user=self.user, ingredient=ing)

    def test_cooked_shows_undo_control_and_restores_items_non_js(self):
        cook_resp = self.client.post(
            reverse("cooked_recipe", args=[self.toast.pk]),
            {"ingredients": [self.bread.pk, self.cheese.pk]},
            follow=True,
        )
        self.assertContains(cook_resp, "Cooked Cheese toast — removed bread, cheese.")
        self.assertContains(cook_resp, f'action="{reverse("undo_cooked")}"')
        self.assertContains(cook_resp, ">Undo</button>")
        self.assertNotContains(cook_resp, "<h3>Cheese toast</h3>", html=True)

        undo_resp = self.client.post(reverse("undo_cooked"), follow=True)
        self.assertRedirects(undo_resp, reverse("home"))
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["bread", "cheese"],
        )
        self.assertContains(undo_resp, "<h3>Cheese toast</h3>", html=True)
        self.assertContains(undo_resp, "Restored bread, cheese.")
        self.assertNotIn("undo_cooked", self.client.session)

    def test_htmx_cooked_shows_undo_and_htmx_undo_restores_in_place(self):
        cook_resp = self.client.post(
            reverse("cooked_recipe", args=[self.toast.pk]),
            {"ingredients": [self.bread.pk, self.cheese.pk]},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(cook_resp.status_code, 200)
        self.assertTemplateUsed(cook_resp, "pantry/_fridge_and_suggestions.html")
        self.assertContains(cook_resp, "Cooked Cheese toast — removed bread, cheese.")
        self.assertContains(cook_resp, f'hx-post="{reverse("undo_cooked")}"')
        self.assertContains(cook_resp, ">Undo</button>")

        undo_resp = self.client.post(reverse("undo_cooked"), HTTP_HX_REQUEST="true")
        self.assertEqual(undo_resp.status_code, 200)
        self.assertTemplateUsed(undo_resp, "pantry/_fridge_and_suggestions.html")
        self.assertTemplateNotUsed(undo_resp, "pantry/home.html")
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["bread", "cheese"],
        )
        self.assertContains(undo_resp, "<h3>Cheese toast</h3>", html=True)
        self.assertContains(undo_resp, "Restored bread, cheese.")

    def test_consuming_undo_clears_snapshot_and_handles_readded_items(self):
        self.client.post(
            reverse("cooked_recipe", args=[self.toast.pk]),
            {"ingredients": [self.bread.pk, self.cheese.pk]},
        )
        # Re-add bread manually before clicking Undo.
        PantryItem.objects.create(user=self.user, ingredient=self.bread)

        self.client.post(reverse("undo_cooked"), follow=True)
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["bread", "cheese"],
        )

        # Remove bread manually; a second Undo click must not re-add it.
        PantryItem.objects.filter(user=self.user, ingredient=self.bread).delete()
        second = self.client.post(reverse("undo_cooked"), follow=True)
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["cheese"],
        )
        self.assertNotContains(second, "Restored")

    def test_undo_cooked_requires_post_and_login(self):
        url = reverse("undo_cooked")
        self.assertEqual(self.client.get(url).status_code, 405)

        self.client.logout()
        self.assertRedirects(self.client.post(url), f"{reverse('login')}?next={url}")


class CookedEndToEndAndEdgeCaseTests(TestCase):
    """SCRUM-94: end-to-end KUR-01/KUR-03 flow and edge cases for cooked & undo."""

    def setUp(self):
        self.user = User.objects.create_user(username="e2ecook", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.toast = make_recipe("Cheese toast", "bread", "cheese")
        self.salted_water = make_recipe("Salted water", "salt", "water")
        self.bread = Ingredient.objects.get(name="bread")
        self.cheese = Ingredient.objects.get(name="cheese")
        PantryItem.objects.create(user=self.user, ingredient=self.bread)
        PantryItem.objects.create(user=self.user, ingredient=self.cheese)

    def test_staples_only_recipe_confirmation_has_no_checkboxes(self):
        resp = self.client.get(reverse("confirm_cooked", args=[self.salted_water.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "All ingredients for Salted water are staples")
        self.assertNotContains(resp, 'type="checkbox"')
        self.assertNotContains(resp, "Confirm removal")

    def test_empty_selection_post_leaves_pantry_and_suggestions_unchanged(self):
        resp = self.client.post(reverse("cooked_recipe", args=[self.toast.pk]), {}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["bread", "cheese"],
        )
        self.assertEqual(makeable_recipes(user=self.user), [self.toast, self.salted_water])
        self.assertNotContains(resp, 'class="cooked-undo-banner"')
        self.assertNotIn("undo_cooked", self.client.session)

    def test_kur_01_kur_03_end_to_end_cook_refresh_and_undo_flow(self):
        # Initially Cheese toast is makeable (KUR-03).
        self.assertIn(self.toast, makeable_recipes(user=self.user))

        # Confirm page -> submit partial removal (only bread ticked, cheese kept).
        confirm_resp = self.client.get(reverse("confirm_cooked", args=[self.toast.pk]))
        self.assertEqual(confirm_resp.status_code, 200)

        cook_resp = self.client.post(
            reverse("cooked_recipe", args=[self.toast.pk]),
            {"ingredients": [self.bread.pk]},
            follow=True,
        )
        # KUR-01 / KUR-03: bread is gone, cheese stays, Cheese toast is no longer makeable.
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["cheese"],
        )
        self.assertNotIn(self.toast, makeable_recipes(user=self.user))
        self.assertContains(cook_resp, "Cooked Cheese toast — removed bread.")

        # A plain refresh hides the one-time banner, while Undo can still be invoked if needed.
        refresh_resp = self.client.get(reverse("home"))
        self.assertNotContains(refresh_resp, "Cooked Cheese toast — removed bread.")

        # Undo restores bread and makes Cheese toast makeable again.
        undo_resp = self.client.post(reverse("undo_cooked"), follow=True)
        self.assertIn(self.toast, makeable_recipes(user=self.user))
        self.assertContains(undo_resp, "Restored bread.")

    def test_cooked_recipe_returns_404_for_missing_recipe(self):
        resp = self.client.post(reverse("cooked_recipe", args=[99999]), {"ingredients": [self.bread.pk]})
        self.assertEqual(resp.status_code, 404)
