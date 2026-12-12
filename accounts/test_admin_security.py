"""Django admin fixes from the December 2026 security review.

1. The admin sign-in asks for the account's authenticator code and limits
   failed sign-ins (accounts/admin_login.py).
2. bootstrap_admin never turns an ordinary account into a superuser.
"""
from io import StringIO

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts import totp
from accounts.models import AuthenticatorDevice, User

PASSWORD = "SafePassword-2026!"


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class AdminSignInTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = User.objects.create_superuser("admin@example.com", PASSWORD)
        self.url = reverse("admin:login")

    def add_authenticator(self):
        return AuthenticatorDevice.objects.create(
            user=self.admin, secret=totp.generate_secret(), confirmed_at=timezone.now(),
        )

    def sign_in(self, password=PASSWORD, code=""):
        return self.client.post(self.url, {"username": self.admin.email, "password": password, "code": code})

    def signed_in(self):
        return self.client.get(reverse("admin:index")).status_code == 200

    def test_the_sign_in_page_asks_for_the_code(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="code"')

    def test_password_alone_is_refused_when_an_authenticator_is_set_up(self):
        self.add_authenticator()
        response = self.sign_in()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.signed_in())

    def test_wrong_code_is_refused(self):
        self.add_authenticator()
        self.sign_in(code="000000")
        self.assertFalse(self.signed_in())

    def test_password_and_current_code_sign_in(self):
        device = self.add_authenticator()
        response = self.sign_in(code=totp.code_at_step(device.secret, totp.current_step()))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.signed_in())

    def test_an_account_without_an_authenticator_cannot_sign_in(self):
        response = self.sign_in()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "no authenticator app set up")
        self.assertFalse(self.signed_in())

    @override_settings(ADMIN_SECOND_STEP_REQUIRED=False)
    def test_the_setting_lets_an_account_without_one_sign_in_for_setup(self):
        response = self.sign_in()
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.signed_in())

    @override_settings(ADMIN_SECOND_STEP_REQUIRED=False)
    def test_repeated_wrong_passwords_lock_the_sign_in(self):
        for _ in range(5):
            self.sign_in(password="wrong-password")
        response = self.sign_in()
        self.assertContains(response, "Too many failed sign-ins")
        self.assertFalse(self.signed_in())

    @override_settings(ADMIN_SECOND_STEP_REQUIRED=False)
    def test_a_few_wrong_passwords_do_not_lock_it(self):
        for _ in range(3):
            self.sign_in(password="wrong-password")
        self.assertEqual(self.sign_in().status_code, 302)


@override_settings(
    ENVIRONMENT="ci",
    ADMIN_EMAIL="admin@example.com",
    ADMIN_BOOTSTRAP_SECRET="not-a-real-secret-0123",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
)
class BootstrapAdminTests(TestCase):
    def run_command(self):
        out, err = StringIO(), StringIO()
        call_command("bootstrap_admin", stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_creates_the_admin_when_the_address_is_free(self):
        self.run_command()
        admin = User.objects.get(email="admin@example.com")
        self.assertTrue(admin.is_superuser and admin.is_staff)
        self.assertTrue(admin.check_password("not-a-real-secret-0123"))

    def test_does_not_promote_an_ordinary_account(self):
        user = User.objects.create_user("admin@example.com", "their-own-password-123")
        _out, err = self.run_command()
        self.assertIn("Refusing", err)
        user.refresh_from_db()
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertTrue(user.check_password("their-own-password-123"))

    def test_still_syncs_the_password_of_an_existing_admin(self):
        User.objects.create_superuser("admin@example.com", "old-password-123")
        self.run_command()
        admin = User.objects.get(email="admin@example.com")
        self.assertTrue(admin.check_password("not-a-real-secret-0123"))
