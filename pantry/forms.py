from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm

from .models import Allergen, UserPreferences

User = get_user_model()


class SignUpForm(UserCreationForm):
    """KUR-05 / SCRUM-78: sign-up with an email address, used only for password resets."""

    email = forms.EmailField(
        required=True,
        help_text="Only used to send you a password reset link.",
    )

    class Meta(UserCreationForm.Meta):
        model = User
        fields = ("username", "email")

    def clean_email(self):
        email = User.objects.normalize_email(self.cleaned_data["email"]).strip()
        # One account per address, so a reset link can only ever reach one account.
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("An account with this email address already exists.")
        return email


class PreferencesForm(forms.ModelForm):
    """SR-6.2: tick boxes for the diets a user follows and allergens they avoid."""

    class Meta:
        model = UserPreferences
        fields = ("vegetarian", "vegan", "gluten_free", "dairy_free", "allergens")
        labels = {"allergens": "Allergies"}
        widgets = {"allergens": forms.CheckboxSelectMultiple}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["allergens"].queryset = Allergen.objects.order_by("name")
        self.fields["allergens"].required = False

    def diet_fields(self):
        return [self[name] for name in ("vegetarian", "vegan", "gluten_free", "dairy_free")]


class DeleteAccountForm(forms.Form):
    """KUR-05 / SCRUM-78: re-enter your password to confirm deleting your account."""

    password = forms.CharField(
        label="Your password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
    )

    def __init__(self, user, *args, **kwargs):
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_password(self):
        password = self.cleaned_data["password"]
        if not self.user.check_password(password):
            raise forms.ValidationError("That password is incorrect.")
        return password
