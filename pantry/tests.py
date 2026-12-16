import json
import re
import time
from datetime import date, timedelta
from io import StringIO
from pathlib import Path

from django.contrib import messages
from django.core import mail
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core.management import call_command
from django.db.models import Q
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .benchmark import create_dummy_recipes
from .models import (
    Allergen,
    Ingredient,
    IngredientAlias,
    MissingStaple,
    PantryItem,
    Recipe,
    UserPreferences,
    resolve_ingredient,
)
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
                "email": "alice@example.com",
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


class AccountTests(TestCase):
    """KUR-05 / SCRUM-78: password reset, change password, delete account, privacy note."""

    password = "strong-password-123"

    def setUp(self):
        self.user = User.objects.create_user(
            username="alice", email="alice@example.com", password=self.password
        )

    # Sign-up and privacy note

    def test_kur_05_signup_page_shows_privacy_note(self):
        resp = self.client.get(reverse("signup"))
        self.assertContains(resp, "What we store")
        self.assertContains(resp, "email address (only used for password resets)")
        self.assertContains(resp, "hashed copy of your password")
        self.assertContains(resp, "Only you can see your ingredients")
        self.assertContains(resp, "delete your account and all of this data")

    def test_kur_05_signup_requires_unique_email(self):
        base = {"password1": self.password, "password2": self.password}
        resp = self.client.post(reverse("signup"), {"username": "bob", **base})
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(User.objects.filter(username="bob").exists())

        resp = self.client.post(reverse("signup"), {"username": "bob", "email": "ALICE@example.com", **base})
        self.assertContains(resp, "An account with this email address already exists.")
        self.assertFalse(User.objects.filter(username="bob").exists())

        resp = self.client.post(reverse("signup"), {"username": "bob", "email": "bob@example.com", **base})
        self.assertRedirects(resp, reverse("home"))
        self.assertEqual(User.objects.get(username="bob").email, "bob@example.com")

    # Password reset

    def test_kur_05_login_page_links_to_password_reset(self):
        resp = self.client.get(reverse("login"))
        self.assertContains(resp, f'href="{reverse("password_reset")}"')

    def test_kur_05_password_reset_pages_use_site_template(self):
        resp = self.client.get(reverse("password_reset"))
        self.assertTemplateUsed(resp, "pantry/base.html")
        self.assertContains(resp, "Reset your password")

    def test_kur_05_forgotten_password_can_be_reset_by_email(self):
        resp = self.client.post(reverse("password_reset"), {"email": "alice@example.com"})
        self.assertRedirects(resp, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["alice@example.com"])
        self.assertEqual(email.subject, "Reset your Fridge Forward password")

        link = re.search(r"https?://[^/\s]+(/accounts/reset/\S+/)", email.body).group(1)
        # Django swaps the token in the URL for a session value, then redirects.
        resp = self.client.get(link, follow=True)
        self.assertContains(resp, "Choose a new password")
        set_password_url = resp.redirect_chain[-1][0]
        resp = self.client.post(
            set_password_url,
            {"new_password1": "a-brand-new-password-456", "new_password2": "a-brand-new-password-456"},
        )
        self.assertRedirects(resp, reverse("password_reset_complete"))

        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("a-brand-new-password-456"))
        self.assertFalse(self.user.check_password(self.password))
        self.assertTrue(self.client.login(username="alice", password="a-brand-new-password-456"))

    def test_kur_05_password_reset_for_unknown_email_sends_nothing_and_does_not_reveal_it(self):
        resp = self.client.post(reverse("password_reset"), {"email": "nobody@example.com"})
        self.assertRedirects(resp, reverse("password_reset_done"))
        self.assertEqual(len(mail.outbox), 0)

    def test_kur_05_invalid_reset_link_is_rejected(self):
        resp = self.client.get(reverse("password_reset_confirm", args=["MQ", "bad-token"]))
        self.assertContains(resp, "This reset link is invalid")

    # Change password

    def test_kur_05_change_password_requires_login(self):
        resp = self.client.get(reverse("password_change"))
        self.assertRedirects(resp, f"{reverse('login')}?next={reverse('password_change')}")

    def test_kur_05_user_can_change_password_and_stays_logged_in(self):
        self.client.force_login(self.user)
        account = self.client.get(reverse("account"))
        self.assertContains(account, f'href="{reverse("password_change")}"')

        resp = self.client.post(
            reverse("password_change"),
            {
                "old_password": self.password,
                "new_password1": "a-brand-new-password-456",
                "new_password2": "a-brand-new-password-456",
            },
        )
        self.assertRedirects(resp, reverse("password_change_done"))
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("a-brand-new-password-456"))
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)

    def test_kur_05_change_password_rejects_wrong_old_password(self):
        self.client.force_login(self.user)
        resp = self.client.post(
            reverse("password_change"),
            {
                "old_password": "wrong-password",
                "new_password1": "a-brand-new-password-456",
                "new_password2": "a-brand-new-password-456",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.password))

    # Account page and deletion

    def test_kur_05_header_links_to_account_page(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, f'href="{reverse("account")}"')
        account = self.client.get(reverse("account"))
        self.assertContains(account, "alice@example.com")
        self.assertContains(account, f'href="{reverse("delete_account")}"')

    def test_kur_05_account_pages_require_login(self):
        for name in ("account", "delete_account"):
            with self.subTest(name=name):
                url = reverse(name)
                self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")
        self.client.post(reverse("delete_account"), {"password": self.password})
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_kur_05_delete_account_removes_user_and_all_their_data(self):
        egg, _ = Ingredient.objects.get_or_create(name="egg")
        salt = Ingredient.objects.get(name="salt", is_staple=True)  # seeded by migration
        make_recipe("Boiled egg", "egg")
        bob = User.objects.create_user(username="bob", email="bob@example.com", password=self.password)
        PantryItem.objects.create(user=bob, ingredient=egg)

        self.client.force_login(self.user)
        self.client.post(reverse("add_ingredient"), {"names": "egg, mystery spice"})
        MissingStaple.objects.create(user=self.user, ingredient=salt)
        self.assertEqual(PantryItem.objects.filter(user=self.user).count(), 2)

        # GET only shows the confirmation page; nothing is deleted yet.
        self.assertContains(self.client.get(reverse("delete_account")), "Delete my account and data")
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

        resp = self.client.post(reverse("delete_account"), {"password": self.password})
        self.assertRedirects(resp, reverse("account_deleted"))

        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
        self.assertFalse(PantryItem.objects.filter(user_id=self.user.pk).exists())
        self.assertFalse(MissingStaple.objects.filter(user_id=self.user.pk).exists())
        # The ingredient only alice typed is gone; shared ones stay.
        self.assertFalse(Ingredient.objects.filter(name="mystery spice").exists())
        self.assertTrue(Ingredient.objects.filter(name="egg").exists())
        self.assertTrue(Ingredient.objects.filter(name="salt").exists())
        # Other users are untouched.
        self.assertTrue(PantryItem.objects.filter(user=bob, ingredient=egg).exists())

        # Logged out, and the old password no longer works.
        self.assertRedirects(
            self.client.get(reverse("home")), f"{reverse('login')}?next={reverse('home')}"
        )
        self.assertFalse(self.client.login(username="alice", password=self.password))

    def test_kur_05_delete_account_needs_correct_password(self):
        self.client.force_login(self.user)
        self.client.post(reverse("add_ingredient"), {"names": "egg"})
        resp = self.client.post(reverse("delete_account"), {"password": "wrong-password"})
        self.assertContains(resp, "That password is incorrect.")
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())
        self.assertEqual(PantryItem.objects.filter(user=self.user).count(), 1)


class AddIngredientTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="tester", password="strong-password-123")
        self.client.force_login(self.user)

    def test_home_has_visible_ingredient_label(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, '<label for="ingredient-input">Add an ingredient</label>', html=True)

    def test_add_one_item(self):  # KUR-01, KUR-04
        resp = self.client.post(reverse("add_ingredient"), {"names": "  Egg  "}, follow=True)
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["egg"],
        )
        self.assertContains(resp, "Added egg")

    def test_add_shows_confirmation_and_keeps_input_cleared_and_focused(self):
        home_resp = self.client.get(reverse("home"))
        self.assertContains(home_resp, 'id="ingredient-input"')
        self.assertContains(home_resp, "autofocus")
        self.assertContains(home_resp, '<button type="submit" class="btn btn-primary">Add</button>', html=True)
        self.assertContains(home_resp, ".focus()")

        resp = self.client.post(reverse("add_ingredient"), {"names": "tomato"}, follow=True)
        self.assertRedirects(self.client.post(reverse("add_ingredient"), {"names": "garlic"}), reverse("home"))
        self.assertContains(resp, "Added tomato")
        self.assertContains(resp, "autofocus")
        input_tag = resp.content.decode().split('id="ingredient-input"', 1)[1].split(">", 1)[0]
        self.assertNotIn("value=", input_tag)

    def test_add_five_ingredients_sequentially_without_leaving_home(self):
        ingredients = ["egg", "butter", "bread", "cheese", "tomato"]
        for name in ingredients:
            resp = self.client.post(reverse("add_ingredient"), {"names": name}, follow=True)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, f"Added {name}")
            self.assertContains(resp, "autofocus")

        self.assertEqual(
            sorted(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            sorted(ingredients),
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

    def test_confirmation_uses_canonical_name(self):  # with SCRUM-63's "Added ..." message
        make_recipe("Courgette frittata", "courgette", "egg")  # so neither gets SR-4.7's "unused" note
        resp =self.client.post(reverse("add_ingredient"), {"names": "Zucchini, eggs"}, follow=True)
        self.assertContains(resp, "Added courgette, egg")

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
            Ingredient.objects.create(name=name, is_curated=True)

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
            Ingredient.objects.create(name=f"chili {i:02}", is_curated=True)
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


class PerUserStapleTests(TestCase):
    """SCRUM-75 / SR-3.4: each user can untick staples they have run out of."""

    def setUp(self):
        self.user = User.objects.create_user(username="cook", password="strong-password-123")
        self.other = User.objects.create_user(username="other", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.fried_egg = make_recipe("Fried egg", "egg", "salt", "oil")
        self.boiled_egg = make_recipe("Boiled egg", "egg", "water")
        self.oil = Ingredient.objects.get(name="oil")
        for u in (self.user, self.other):
            PantryItem.objects.create(user=u, ingredient=Ingredient.objects.get(name="egg"))

    def staple_ids(self, *names):
        return [str(Ingredient.objects.get(name=n).pk) for n in names]

    def save_staples(self, *ticked, **extra):
        return self.client.post(reverse("update_staples"), {"staples": self.staple_ids(*ticked)}, **extra)

    def test_sr_3_4_new_users_have_every_staple_ticked(self):
        resp = self.client.get(reverse("home"))
        self.assertEqual([s.name for s in resp.context["staples"]], ["oil", "pepper", "salt", "water"])
        self.assertTrue(all(s.has_it for s in resp.context["staples"]))
        self.assertContains(
            resp,
            f'<input type="checkbox" id="staple-{self.oil.pk}" name="staples" value="{self.oil.pk}" checked>',
            html=True,
        )
        self.assertEqual(makeable_recipes(self.user), [self.boiled_egg, self.fried_egg])

    def test_sr_3_4_unticking_oil_hides_recipes_that_need_oil(self):
        resp = self.save_staples("pepper", "salt", "water")
        self.assertRedirects(resp, reverse("home"))
        self.assertEqual(list(MissingStaple.objects.filter(user=self.user).values_list("ingredient__name", flat=True)), ["oil"])
        self.assertEqual(makeable_recipes(self.user), [self.boiled_egg])

    def test_sr_3_4_other_users_are_unaffected(self):
        self.save_staples("pepper", "salt", "water")
        self.assertEqual(makeable_recipes(self.other), [self.boiled_egg, self.fried_egg])

    def test_sr_3_4_unticked_staple_counts_again_if_added_to_pantry(self):
        self.save_staples("pepper", "salt", "water")
        PantryItem.objects.create(user=self.user, ingredient=self.oil)
        self.assertIn(self.fried_egg, makeable_recipes(self.user))

    def test_sr_3_4_reticking_restores_the_staple(self):
        self.save_staples("pepper", "salt", "water")
        self.save_staples("oil", "pepper", "salt", "water")
        self.assertFalse(MissingStaple.objects.filter(user=self.user).exists())
        self.assertIn(self.fried_egg, makeable_recipes(self.user))

    def test_sr_3_4_unticking_everything_then_saving_again_is_idempotent(self):
        self.save_staples()
        self.save_staples()
        self.assertEqual(MissingStaple.objects.filter(user=self.user).count(), 4)
        self.assertEqual(makeable_recipes(self.user), [])

    def test_sr_3_4_non_staple_and_junk_ids_are_ignored(self):
        egg = Ingredient.objects.get(name="egg")
        self.client.post(reverse("update_staples"), {"staples": self.staple_ids("oil", "pepper", "salt", "water") + [str(egg.pk), "abc"]})
        self.assertFalse(MissingStaple.objects.filter(user=self.user).exists())

    def test_sr_3_4_htmx_save_returns_updated_suggestions_and_unticked_box(self):
        resp = self.save_staples("pepper", "salt", "water", HTTP_HX_REQUEST="true")
        self.assertTemplateUsed(resp, "pantry/_fridge_and_suggestions.html")
        self.assertNotContains(resp, "<h3>Fried egg</h3>", html=True)
        self.assertContains(
            resp,
            f'<input type="checkbox" id="staple-{self.oil.pk}" name="staples" value="{self.oil.pk}">',
            html=True,
        )

    def test_sr_3_4_form_works_without_javascript(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, f'action="{reverse("update_staples")}"')
        self.assertContains(resp, '<noscript><button type="submit" class="btn btn-secondary">Save kitchen basics</button></noscript>', html=True)

    def test_sr_3_4_card_only_greys_staples_the_user_has(self):
        self.save_staples("pepper", "salt", "water")
        PantryItem.objects.create(user=self.user, ingredient=self.oil)
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, '<li class="staple">salt (staple)</li>', html=True)
        self.assertContains(resp, "<li>oil</li>", html=True)

    def test_sr_3_4_requires_login_and_post(self):
        self.assertEqual(self.client.get(reverse("update_staples")).status_code, 405)
        self.client.logout()
        resp = self.save_staples()
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("login"), resp.url)
        self.assertFalse(MissingStaple.objects.exists())

    def test_sr_3_4_query_count_unchanged(self):
        self.save_staples("pepper", "salt", "water")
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

    # session + user + kitchen basics (SR-3.4) + pantry list + matching recipes + their ingredients
    # + preferences summary (SR-6.2)
    HOME_QUERIES = 7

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


class UseByDateTests(TestCase):
    """SCRUM-85 / SR-7.1: optional use-by date recorded next to each pantry item."""

    def setUp(self):
        self.user = User.objects.create_user(username="useby", password="strong-password-123")
        self.client.force_login(self.user)

    def test_sr_7_1_add_item_works_with_no_date_and_add_box_stays_text_only(self):
        home_resp = self.client.get(reverse("home"))
        add_form = home_resp.content.decode().split("</form>", 2)[1]
        self.assertIn('action="/add/"', add_form)
        self.assertNotIn('type="date"', add_form)

        resp = self.client.post(reverse("add_ingredient"), {"names": "milk"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        item = PantryItem.objects.get(user=self.user, ingredient__name="milk")
        self.assertIsNone(item.use_by)
        self.assertContains(resp, f'action="{reverse("set_use_by", args=[item.pk])}"')
        self.assertContains(resp, 'type="date" name="use_by"')
        self.assertContains(resp, 'name="days" value="0"')
        self.assertContains(resp, 'name="days" value="3"')
        self.assertContains(resp, 'name="days" value="7"')

    def test_sr_7_1_set_change_and_clear_use_by_date_htmx_and_post(self):
        self.client.post(reverse("add_ingredient"), {"names": "milk"})
        item = PantryItem.objects.get(user=self.user, ingredient__name="milk")
        url = reverse("set_use_by", args=[item.pk])

        # Set via HTMX
        htmx_resp = self.client.post(url, {"use_by": "2026-12-25"}, HTTP_HX_REQUEST="true")
        self.assertEqual(htmx_resp.status_code, 200)
        self.assertTemplateUsed(htmx_resp, "pantry/_fridge_and_suggestions.html")
        self.assertTemplateNotUsed(htmx_resp, "pantry/home.html")
        item.refresh_from_db()
        self.assertEqual(item.use_by, date(2026, 12, 25))
        self.assertContains(htmx_resp, 'value="2026-12-25"')
        self.assertContains(htmx_resp, 'name="clear"')

        # Change via normal form POST
        post_resp = self.client.post(url, {"use_by": "2026-12-30"}, follow=True)
        self.assertEqual(post_resp.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.use_by, date(2026, 12, 30))
        self.assertContains(post_resp, 'value="2026-12-30"')

        # Clear via empty date input
        clear_empty = self.client.post(url, {"use_by": ""}, HTTP_HX_REQUEST="true")
        self.assertEqual(clear_empty.status_code, 200)
        item.refresh_from_db()
        self.assertIsNone(item.use_by)
        self.assertNotContains(clear_empty, 'name="clear"')

        # Set again, then clear via clear button
        self.client.post(url, {"use_by": "2026-12-31"})
        clear_btn = self.client.post(url, {"use_by": "2026-12-31", "clear": "1"}, follow=True)
        self.assertEqual(clear_btn.status_code, 200)
        item.refresh_from_db()
        self.assertIsNone(item.use_by)

    def test_sr_7_1_shortcut_buttons_set_today_three_days_and_one_week(self):
        self.client.post(reverse("add_ingredient"), {"names": "milk"})
        item = PantryItem.objects.get(user=self.user, ingredient__name="milk")
        url = reverse("set_use_by", args=[item.pk])
        today = timezone.localdate()

        for days_str, expected in (("0", today), ("3", today + timedelta(days=3)), ("7", today + timedelta(days=7))):
            with self.subTest(days=days_str):
                resp = self.client.post(url, {"days": days_str, "use_by": ""}, HTTP_HX_REQUEST="true")
                self.assertEqual(resp.status_code, 200)
                item.refresh_from_db()
                self.assertEqual(item.use_by, expected)
                self.assertContains(resp, f'value="{expected.isoformat()}"')

    def test_sr_7_1_invalid_date_keeps_previous_value_and_shows_error(self):
        self.client.post(reverse("add_ingredient"), {"names": "milk"})
        item = PantryItem.objects.get(user=self.user, ingredient__name="milk")
        item.use_by = date(2026, 12, 20)
        item.save()

        resp = self.client.post(reverse("set_use_by", args=[item.pk]), {"use_by": "not-a-date"}, follow=True)
        self.assertContains(resp, "Please enter a valid use-by date.")
        item.refresh_from_db()
        self.assertEqual(item.use_by, date(2026, 12, 20))

    def test_sr_7_1_requires_post_and_ignores_other_users_items(self):
        self.client.post(reverse("add_ingredient"), {"names": "milk"})
        item = PantryItem.objects.get(user=self.user, ingredient__name="milk")
        url = reverse("set_use_by", args=[item.pk])

        self.assertEqual(self.client.get(url).status_code, 405)

        bob = User.objects.create_user(username="bob", password="strong-password-123")
        self.client.force_login(bob)
        self.client.post(url, {"use_by": "2026-12-25"})
        item.refresh_from_db()
        self.assertIsNone(item.use_by)


class UseByPriorityTests(TestCase):
    """SCRUM-86: expiry labels with icons, recipe sorting by earliest use-by, and card callouts."""

    def setUp(self):
        self.user = User.objects.create_user(username="waste", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        self.today = timezone.localdate()

    def have(self, name, offset_days=None):
        ing, _ = Ingredient.objects.get_or_create(name=name)
        use_by = None if offset_days is None else self.today + timedelta(days=offset_days)
        return PantryItem.objects.create(user=self.user, ingredient=ing, use_by=use_by)

    def test_pantry_shows_expiry_text_and_icon_not_only_colour(self):
        self.have("cheese", -1)
        self.have("milk", 0)
        self.have("spinach", 1)
        self.have("egg", 2)
        self.have("bread", None)

        resp = self.client.get(reverse("home"))
        self.assertContains(resp, '<span class="expiry-icon" aria-hidden="true">\u26a0</span>', count=2)
        self.assertContains(resp, '<span class="expiry-icon" aria-hidden="true">\u23f3</span>', count=2)
        self.assertContains(resp, "Out of date")
        self.assertContains(resp, "Expires today")
        self.assertContains(resp, "Expires tomorrow")
        self.assertContains(resp, "Expires in 2 days")

    def test_suggestions_sorted_by_earliest_use_by_then_name_no_date_last(self):
        self.have("carrot", -1)
        self.have("spinach", 1)
        self.have("egg", 5)
        self.have("cheese", 2)
        self.have("bread", None)
        self.have("banana", None)

        make_recipe("Apple toast", "bread")
        make_recipe("Banana smoothie", "banana")
        make_recipe("Cheese toast", "bread", "cheese")
        make_recipe("Spinach omelette", "egg", "spinach")
        make_recipe("Expired soup", "carrot")
        make_recipe("Carrot salad", "carrot")  # ties with Expired soup on -1 day; C before E

        names = [r.name for r in makeable_recipes(user=self.user)]
        self.assertEqual(
            names,
            [
                "Carrot salad",
                "Expired soup",
                "Spinach omelette",
                "Cheese toast",
                "Apple toast",
                "Banana smoothie",
            ],
        )

    def test_recipe_card_shows_earliest_expiring_ingredient_callout(self):
        self.have("spinach", 1)
        self.have("egg", 5)
        self.have("bread", None)
        make_recipe("Spinach omelette", "egg", "spinach")
        make_recipe("Plain toast", "bread")

        resp = self.client.get(reverse("home"))
        html = resp.content.decode()
        cards = html.split('<article class="recipe-card">')[1:]
        self.assertEqual(len(cards), 2)
        self.assertIn("Spinach omelette", cards[0])
        self.assertIn("Uses your spinach (expires tomorrow)", cards[0])
        self.assertNotIn("Uses your egg", cards[0])
        self.assertIn("Plain toast", cards[1])
        self.assertNotIn("expiry-callout", cards[1])

    def test_expiry_callout_and_sort_are_scoped_per_user(self):
        make_recipe("Spinach salad", "spinach")
        self.have("spinach", 1)

        other = User.objects.create_user(username="other", password="strong-password-123")
        PantryItem.objects.create(
            user=other,
            ingredient=Ingredient.objects.get(name="spinach"),
            use_by=self.today + timedelta(days=4),
        )

        self.assertContains(self.client.get(reverse("home")), "Uses your spinach (expires tomorrow)")
        self.client.force_login(other)
        self.assertContains(self.client.get(reverse("home")), "Uses your spinach (expires in 4 days)")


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


class CuratedAutocompleteTests(TestCase):
    """SCRUM-77: user-typed unknown ingredients stay uncurated and out of autocomplete."""

    def setUp(self):
        self.user_a = User.objects.create_user(username="user_a", password="strong-password-123")
        self.user_b = User.objects.create_user(username="user_b", password="strong-password-123")

    def test_user_typed_unknown_ingredient_not_suggested_to_other_users(self):
        call_command("loaddata", "recipes", verbosity=0)

        self.client.force_login(self.user_a)
        self.client.post(reverse("add_ingredient"), {"names": "chiken, asdf"})
        self.assertFalse(Ingredient.objects.get(name="chiken").is_curated)
        self.assertFalse(Ingredient.objects.get(name="asdf").is_curated)

        self.client.force_login(self.user_b)
        chi_results = self.client.get(reverse("search_ingredients"), {"q": "chi"}).json()["results"]
        self.assertIn("chicken", chi_results)
        self.assertNotIn("chiken", chi_results)

        as_results = self.client.get(reverse("search_ingredients"), {"q": "as"}).json()["results"]
        self.assertNotIn("asdf", as_results)

    def test_fixture_recipe_and_alias_ingredients_are_suggested(self):
        call_command("loaddata", "recipes", verbosity=0)
        self.assertTrue(Ingredient.objects.get(name="chicken").is_curated)

        make_recipe("Truffle pasta", "pasta", "truffle")

        self.client.force_login(self.user_b)
        tr_results = self.client.get(reverse("search_ingredients"), {"q": "tr"}).json()["results"]
        self.assertIn("truffle", tr_results)

        zuc_results = self.client.get(reverse("search_ingredients"), {"q": "zuc"}).json()["results"]
        self.assertIn("zucchini", zuc_results)

    def test_admin_added_ingredient_defaults_to_curated(self):
        admin = User.objects.create_superuser(username="admin", password="strong-password-123")
        self.client.force_login(admin)

        add_url = reverse("admin:pantry_ingredient_add")
        form_resp = self.client.get(add_url)
        self.assertEqual(form_resp.status_code, 200)
        self.assertContains(form_resp, 'name="is_curated"')

        resp = self.client.post(add_url, {"name": "paprika", "is_curated": "on"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(Ingredient.objects.get(name="paprika").is_curated)

        self.client.force_login(self.user_b)
        results = self.client.get(reverse("search_ingredients"), {"q": "pap"}).json()["results"]
        self.assertIn("paprika", results)


class UnknownIngredientFeedbackTests(TestCase):
    """SCRUM-76 / SR-4.7: close-match suggestions, one-click swap, and unused markers."""

    def setUp(self):
        self.user = User.objects.create_user(username="typos", password="strong-password-123")
        self.client.force_login(self.user)
        Recipe.objects.all().delete()
        make_recipe("Grilled chicken", "chicken")

    def test_sr_4_7_typo_adds_item_and_shows_did_you_mean_prompt(self):
        resp = self.client.post(reverse("add_ingredient"), {"names": "chiken"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        item = PantryItem.objects.get(user=self.user)
        self.assertEqual(item.ingredient.name, "chiken")
        self.assertContains(resp, "We don't know 'chiken'. Did you mean chicken?")
        self.assertContains(resp, f'action="{reverse("swap_ingredient", args=[item.pk])}"')
        self.assertContains(resp, 'name="replacement" value="chicken"')
        self.assertContains(resp, "Use chicken")
        self.assertContains(resp, 'class="pantry-item unused-ingredient"')
        self.assertContains(resp, "not used in any recipe yet")

    def test_sr_4_7_one_click_swap_replaces_typo_with_suggested_ingredient(self):
        self.client.post(reverse("add_ingredient"), {"names": "chiken"})
        item = PantryItem.objects.get(user=self.user, ingredient__name="chiken")

        resp = self.client.post(
            reverse("swap_ingredient", args=[item.pk]),
            {"replacement": "chicken"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["chicken"],
        )
        self.assertFalse(Ingredient.objects.filter(name="chiken").exists())
        self.assertContains(resp, "Grilled chicken")
        self.assertNotContains(resp, "not used in any recipe yet")

    def test_sr_4_7_typo_matches_aliases_and_swaps_to_canonical(self):
        make_recipe("Roasted courgette", "courgette")
        resp = self.client.post(reverse("add_ingredient"), {"names": "zuchini"}, follow=True)
        item = PantryItem.objects.get(user=self.user, ingredient__name="zuchini")
        self.assertContains(resp, "We don't know 'zuchini'. Did you mean zucchini?")

        swap_resp = self.client.post(
            reverse("swap_ingredient", args=[item.pk]),
            {"replacement": "zucchini"},
            follow=True,
        )
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["courgette"],
        )
        self.assertContains(swap_resp, "Roasted courgette")

    def test_sr_4_7_htmx_typo_prompt_and_one_click_swap(self):
        add_resp = self.client.post(
            reverse("add_ingredient"),
            {"names": "chiken"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(add_resp.status_code, 200)
        self.assertTemplateUsed(add_resp, "pantry/_fridge_and_suggestions.html")
        self.assertTemplateNotUsed(add_resp, "pantry/home.html")
        item = PantryItem.objects.get(user=self.user, ingredient__name="chiken")
        self.assertContains(add_resp, "We don't know 'chiken'. Did you mean chicken?")
        self.assertContains(add_resp, f'hx-post="{reverse("swap_ingredient", args=[item.pk])}"')

        swap_resp = self.client.post(
            reverse("swap_ingredient", args=[item.pk]),
            {"replacement": "chicken"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(swap_resp.status_code, 200)
        self.assertTemplateUsed(swap_resp, "pantry/_fridge_and_suggestions.html")
        self.assertTemplateNotUsed(swap_resp, "pantry/home.html")
        self.assertContains(swap_resp, "Grilled chicken")
        self.assertNotContains(swap_resp, "not used in any recipe yet")

    def test_sr_4_7_real_unused_ingredient_shows_informative_note_not_error(self):
        for headers in ({}, {"HTTP_HX_REQUEST": "true"}):
            PantryItem.objects.filter(user=self.user).delete()
            Ingredient.objects.filter(name="saffron").delete()
            with self.subTest(htmx=bool(headers)):
                resp = self.client.post(
                    reverse("add_ingredient"),
                    {"names": "saffron"},
                    follow=not headers,
                    **headers,
                )
                self.assertEqual(resp.status_code, 200)
                self.assertTrue(PantryItem.objects.filter(user=self.user, ingredient__name="saffron").exists())
                self.assertNotContains(resp, "Did you mean")
                self.assertNotContains(resp, 'class="message message-error"')
                self.assertNotContains(resp, 'role="alert"')
                self.assertContains(resp, 'class="message message-info"')
                self.assertContains(resp, "No recipes use it yet")
                self.assertContains(resp, 'class="pantry-item unused-ingredient"')
                self.assertContains(resp, "not used in any recipe yet")
                msgs = list(resp.context["messages"])
                self.assertTrue(msgs)
                self.assertTrue(all(m.level == messages.INFO for m in msgs))

    def test_sr_4_7_swap_when_target_already_in_pantry_deduplicates(self):
        self.client.post(reverse("add_ingredient"), {"names": "chicken"})
        self.client.post(reverse("add_ingredient"), {"names": "chiken"})
        chiken_item = PantryItem.objects.get(user=self.user, ingredient__name="chiken")

        resp = self.client.post(
            reverse("swap_ingredient", args=[chiken_item.pk]),
            {"replacement": "chicken"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            list(PantryItem.objects.filter(user=self.user).values_list("ingredient__name", flat=True)),
            ["chicken"],
        )
        self.assertFalse(Ingredient.objects.filter(name="chiken").exists())

    def test_sr_4_7_mixed_add_gives_one_feedback_line_per_item(self):  # with SCRUM-63 and SCRUM-75
        make_recipe("Fried egg", "egg", "oil")
        resp = self.client.post(reverse("add_ingredient"), {"names": "egg, chiken, saffron, salt"}, follow=True)
        self.assertContains(resp, "Added egg, salt")  # known ingredients (staples included)
        self.assertContains(resp, "We don't know 'chiken'. Did you mean chicken?")
        self.assertContains(resp, "Added &#x27;saffron&#x27;. No recipes use it yet")  # quotes are HTML-escaped
        self.assertNotContains(resp, "Added egg, chiken")
        self.assertContains(resp, "Kitchen basics")  # SR-3.4 section still rendered alongside
        self.assertContains(resp, "<h3>Fried egg</h3>", html=True)

    def test_sr_4_7_swap_requires_post_and_ignores_other_users_items(self):
        self.client.post(reverse("add_ingredient"), {"names": "chiken"})
        item = PantryItem.objects.get(user=self.user, ingredient__name="chiken")

        self.assertEqual(self.client.get(reverse("swap_ingredient", args=[item.pk])).status_code, 405)

        bob = User.objects.create_user(username="bob", password="strong-password-123")
        self.client.force_login(bob)
        self.client.post(reverse("swap_ingredient", args=[item.pk]), {"replacement": "chicken"})
        self.assertTrue(PantryItem.objects.filter(pk=item.pk, user=self.user, ingredient__name="chiken").exists())


class AccessibilityAndStylingTests(TestCase):
    """SCRUM-64: accessible base template, landmarks, skip link, and responsive CSS."""

    def setUp(self):
        self.user = User.objects.create_user(username="a11y", password="strong-password-123")

    def test_base_landmarks_lang_skip_link_and_stylesheet_on_pages(self):
        for url in (reverse("login"), reverse("signup")):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertTemplateUsed(resp, "pantry/base.html")
                self.assertContains(resp, '<html lang="en">')
                self.assertContains(resp, '<a class="skip-link" href="#main-content">Skip to content</a>', html=True)
                self.assertContains(resp, "<header")
                self.assertContains(resp, '<main id="main-content"')
                self.assertContains(resp, "<footer")
                self.assertContains(resp, 'href="/static/pantry/styles.css"')

        self.client.force_login(self.user)
        home_resp = self.client.get(reverse("home"))
        self.assertEqual(home_resp.status_code, 200)
        self.assertTemplateUsed(home_resp, "pantry/base.html")
        self.assertTemplateUsed(home_resp, "pantry/home.html")
        self.assertContains(home_resp, '<html lang="en">')
        self.assertContains(home_resp, '<a class="skip-link" href="#main-content">Skip to content</a>', html=True)
        self.assertContains(home_resp, "<header")
        self.assertContains(home_resp, '<main id="main-content"')
        self.assertContains(home_resp, "<footer")
        self.assertContains(home_resp, 'href="/static/pantry/styles.css"')

    def test_stylesheet_is_discoverable_and_defines_accessibility_rules(self):
        css_path = finders.find("pantry/styles.css")
        self.assertIsNotNone(css_path)
        with open(css_path, encoding="utf-8") as fh:
            css = fh.read()
        self.assertIn("font-size: 1rem;", css)
        self.assertIn(":focus-visible", css)
        self.assertIn(".skip-link", css)
        self.assertIn("@media (min-width:", css)
        self.assertIn("min-height: 2.25rem;", css)
        self.assertIn("min-height: 2.75rem;", css)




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


def tag(name, source, *allergen_codes):
    """SR-6: get or create an ingredient with the given diet source and allergens."""
    ingredient, _ = Ingredient.objects.get_or_create(name=name)
    ingredient.source = source
    ingredient.save()
    ingredient.allergens.set(Allergen.objects.filter(code__in=allergen_codes))
    return ingredient


def set_preferences(user, allergens=(), **diets):
    prefs, _ = UserPreferences.objects.get_or_create(user=user)
    for key, value in diets.items():
        setattr(prefs, key, value)
    prefs.save()
    prefs.allergens.set(Allergen.objects.filter(code__in=allergens))
    return prefs


class DietAndAllergenDataTests(TestCase):
    """SCRUM-82 / SR-6.1: ingredients carry diet and allergen tags; recipes derive theirs."""

    def setUp(self):
        call_command("loaddata", "recipes", verbosity=0)

    def test_sr_6_1_fourteen_uk_allergens_are_seeded(self):
        self.assertEqual(
            set(Allergen.objects.values_list("code", flat=True)),
            {
                "celery", "gluten", "crustaceans", "eggs", "fish", "lupin", "milk",
                "molluscs", "mustard", "nuts", "peanuts", "sesame", "soya", "sulphites",
            },
        )

    def test_sr_6_1_every_fixture_ingredient_is_tagged(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "recipes.json"
        data = json.loads(fixture.read_text())
        names = [o["fields"]["name"] for o in data if o["model"] == "pantry.ingredient"]
        self.assertTrue(names)
        untagged = list(Ingredient.objects.filter(name__in=names, source="").values_list("name", flat=True))
        self.assertEqual(untagged, [], "Tag these ingredients in pantry/fixtures/recipes.json")

    def test_sr_6_1_every_recipe_and_staple_ingredient_is_tagged(self):
        untagged = (
            Ingredient.objects.filter(source="")
            .filter(Q(recipes__isnull=False) | Q(is_staple=True))
            .distinct()
            .values_list("name", flat=True)
        )
        self.assertEqual(list(untagged), [])

    def test_sr_6_1_cheese_toast_reports_gluten_and_milk(self):
        toast = Recipe.objects.get(name="Cheese toast")
        self.assertEqual(toast.allergen_codes(), {"gluten", "milk"})
        self.assertEqual(toast.allergens(), ["Gluten", "Milk"])

    def test_sr_6_1_recipe_diets_derived_from_ingredients(self):
        self.assertEqual(Recipe.objects.get(name="Cheese toast").suitable_diets(), ["vegetarian"])
        self.assertEqual(
            Recipe.objects.get(name="Hummus").suitable_diets(),
            ["vegetarian", "vegan", "gluten_free", "dairy_free"],
        )
        self.assertEqual(Recipe.objects.get(name="Roast chicken").suitable_diets(), ["gluten_free", "dairy_free"])
        self.assertNotIn("vegetarian", Recipe.objects.get(name="Tuna pasta").suitable_diets())

    def test_sr_6_1_untagged_ingredient_means_no_diet_is_claimed(self):
        recipe = make_recipe("Mystery stew", "mystery meat")
        self.assertEqual(recipe.suitable_diets(), [])

    def test_sr_6_1_admin_shows_ingredient_tags(self):
        admin = User.objects.create_superuser(username="admin", password="strong-password-123", email="a@example.com")
        self.client.force_login(admin)
        resp = self.client.get(reverse("admin:pantry_ingredient_changelist") + "?q=cheese")
        self.assertContains(resp, "Allergens")
        self.assertContains(resp, "Milk")
        resp = self.client.get(reverse("admin:pantry_recipe_change", args=[Recipe.objects.get(name="Cheese toast").pk]))
        self.assertContains(resp, "Gluten, Milk")


class PreferencesPageTests(TestCase):
    """SCRUM-83 / SR-6.2: a "My preferences" page to set diets and allergies."""

    def setUp(self):
        self.user = User.objects.create_user(username="prefs", password="strong-password-123")
        self.client.force_login(self.user)
        self.url = reverse("preferences")

    def test_sr_6_2_requires_login(self):
        self.client.logout()
        resp = self.client.get(self.url)
        self.assertRedirects(resp, f"{reverse('login')}?next={self.url}")

    def test_sr_6_2_linked_from_header(self):
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, f'href="{self.url}"')

    def test_sr_6_2_page_lists_diets_and_allergens_with_labels(self):
        resp = self.client.get(self.url)
        for label in ["Vegetarian", "Vegan", "Gluten-free", "Dairy-free", "Peanuts", "Tree nuts", "Sesame"]:
            self.assertContains(resp, label)
        html = resp.content.decode()
        checkboxes = re.findall(r'<input type="checkbox"[^>]*id="([^"]+)"', html)
        self.assertEqual(len(checkboxes), 4 + 14)
        for box_id in checkboxes:
            self.assertIn(f'<label for="{box_id}">', html)
        self.assertContains(resp, "Always check the labels")

    def test_sr_6_2_works_without_javascript(self):
        resp = self.client.get(self.url)
        self.assertContains(resp, f'<form method="post" action="{self.url}" class="preferences-form">')
        self.assertContains(resp, '<button type="submit"')
        self.assertNotContains(resp, "hx-post")

    def test_sr_6_2_saving_persists_across_logout_and_login(self):
        peanuts = Allergen.objects.get(code="peanuts")
        resp = self.client.post(self.url, {"vegetarian": "on", "allergens": [peanuts.pk]})
        self.assertRedirects(resp, reverse("home"))
        self.client.logout()
        self.client.login(username="prefs", password="strong-password-123")
        prefs = UserPreferences.objects.get(user=self.user)
        self.assertTrue(prefs.vegetarian)
        self.assertFalse(prefs.vegan)
        self.assertEqual(list(prefs.allergens.all()), [peanuts])
        resp = self.client.get(self.url)
        self.assertTrue(resp.context["form"]["vegetarian"].value())

    def test_sr_6_2_unticking_clears_preferences(self):
        set_preferences(self.user, allergens=["milk"], vegan=True)
        self.client.post(self.url, {})
        prefs = UserPreferences.objects.get(user=self.user)
        self.assertFalse(prefs.vegan)
        self.assertEqual(prefs.allergens.count(), 0)

    def test_sr_6_2_home_shows_summary_with_change_link(self):
        resp = self.client.get(reverse("home"))
        self.assertNotContains(resp, "preferences-summary")
        set_preferences(self.user, allergens=["nuts"], vegetarian=True)
        resp = self.client.get(reverse("home"))
        self.assertContains(
            resp,
            f'Showing vegetarian, nut-free recipes (<a href="{self.url}">change</a>)',
        )

    def test_sr_6_2_summary_does_not_repeat_diet_and_matching_allergen(self):
        set_preferences(self.user, allergens=["gluten", "peanuts"], gluten_free=True)
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, "Showing gluten-free, peanut-free recipes")

    def test_sr_6_2_deleted_with_account(self):
        set_preferences(self.user, vegan=True)
        self.client.post(reverse("delete_account"), {"password": "strong-password-123"})
        self.assertFalse(UserPreferences.objects.exists())


class DietAndAllergenMatchingTests(TestCase):
    """SCRUM-84 / SR-6.3: never offer a recipe that conflicts with the user's diet or allergies."""

    def setUp(self):
        call_command("loaddata", "recipes", verbosity=0)
        self.user = User.objects.create_user(username="diet", password="strong-password-123")
        self.client.force_login(self.user)
        tag("bacon", "meat")
        make_recipe("Bacon and egg", "bacon", "egg")
        make_recipe("Bacon", "bacon")

    def have(self, *names):
        for name in names:
            PantryItem.objects.get_or_create(user=self.user, ingredient=Ingredient.objects.get(name=name))

    def names(self, user=None):
        return {r.name for r in makeable_recipes(user=user or self.user)}

    def test_sr_6_3_vegetarian_not_offered_bacon_but_still_offered_egg(self):
        self.have("bacon", "egg")
        self.assertIn("Bacon and egg", self.names())
        set_preferences(self.user, vegetarian=True)
        names = self.names()
        self.assertNotIn("Bacon and egg", names)
        self.assertNotIn("Bacon", names)
        self.assertIn("Boiled egg", names)

    def test_sr_6_3_peanut_allergy_hides_every_peanut_recipe(self):
        self.have("bread", "peanut butter")
        self.assertIn("Peanut butter toast", self.names())
        set_preferences(self.user, allergens=["peanuts"])
        peanut_recipes = set(
            Recipe.objects.filter(ingredients__allergens__code="peanuts").values_list("name", flat=True)
        )
        self.assertTrue(peanut_recipes)
        self.assertFalse(self.names() & peanut_recipes)

    def test_sr_6_3_vegan_hides_egg_dairy_and_honey(self):
        self.have("egg", "banana", "milk", "yoghurt", "honey", "apple", "orange")
        set_preferences(self.user, vegan=True)
        names = self.names()
        for name in ["Boiled egg", "Banana smoothie", "Yoghurt with honey"]:
            self.assertNotIn(name, names)
        self.assertIn("Fruit salad", names)

    def test_sr_6_3_gluten_free_and_dairy_free(self):
        # salt too: loading the fixture clears its is_staple flag.
        self.have("bread", "cheese", "butter", "potato", "olive oil", "salt")
        set_preferences(self.user, gluten_free=True)
        names = self.names()
        self.assertNotIn("Cheese toast", names)
        self.assertIn("Jacket potato with cheese", names)
        set_preferences(self.user, dairy_free=True)
        names = self.names()
        self.assertNotIn("Jacket potato with cheese", names)
        self.assertIn("Roast potatoes", names)

    def test_sr_6_3_untagged_ingredients_hidden_once_preferences_set(self):
        make_recipe("Mystery stew", "mystery meat")
        self.have("mystery meat")
        self.assertIn("Mystery stew", self.names())
        set_preferences(self.user, allergens=["sesame"])
        self.assertNotIn("Mystery stew", self.names())

    def test_sr_6_3_preferences_are_per_user(self):
        other = User.objects.create_user(username="other", password="strong-password-123")
        for user in (self.user, other):
            PantryItem.objects.create(user=user, ingredient=Ingredient.objects.get(name="bacon"))
        set_preferences(other, vegetarian=True)
        self.assertIn("Bacon", self.names())
        self.assertNotIn("Bacon", self.names(user=other))

    def test_sr_6_3_no_preferences_changes_nothing(self):
        self.have("bacon", "egg", "bread", "cheese")
        before = self.names()
        set_preferences(self.user)
        self.assertEqual(self.names(), before)

    def test_sr_6_3_query_count_stays_at_two_with_preferences(self):
        self.have("bread", "cheese", "egg")
        set_preferences(self.user, allergens=["peanuts", "sesame"], vegetarian=True, dairy_free=True)
        create_dummy_recipes(200, user=self.user)
        with self.assertNumQueries(2):
            recipes = makeable_recipes(user=self.user)
            for recipe in recipes:
                recipe.allergens()
                recipe.suitable_diets()

    def test_sr_6_3_card_shows_allergen_badges_and_disclaimer(self):
        self.have("bread", "cheese")
        resp = self.client.get(reverse("home"))
        self.assertContains(resp, '<span class="allergen-badge">Gluten</span>', html=True)
        self.assertContains(resp, '<span class="allergen-badge">Milk</span>', html=True)
        self.assertContains(resp, "Always check the labels on your ingredients.")

    def test_sr_6_3_htmx_update_respects_preferences(self):
        set_preferences(self.user, vegetarian=True)
        resp = self.client.post(reverse("add_ingredient"), {"names": "bacon, egg"}, HTTP_HX_REQUEST="true")
        names = {r.name for r in resp.context["recipes"]}
        self.assertNotIn("Bacon", names)
        self.assertIn("Boiled egg", names)
