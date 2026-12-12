"""The Django admin sign-in: password, then the account's authenticator code.

The admin site used Django's stock form, which asks for a password only and
has no limit on wrong guesses. This form adds two things:

1. A limit on failed sign-ins: after 5 failures for one email, or 20 from one
   address, within 15 minutes, the form refuses every try until the window
   passes. It counts in the cache, so it needs no database table.
2. The second step from accounts/mfa.py. An account that has an authenticator
   app set up must type a current code (or one of its backup codes). While
   ADMIN_SECOND_STEP_REQUIRED is on, an account without one cannot sign in to
   the admin at all; it sets one up first in the Beldium app.

The site is pointed at this form in core/urls.py.
"""
import hashlib

from django import forms
from django.conf import settings
from django.contrib.admin.forms import AdminAuthenticationForm
from django.core.cache import cache
from rest_framework.throttling import BaseThrottle

from accounts import mfa

MAX_FAILURES_PER_EMAIL = 5
MAX_FAILURES_PER_ADDRESS = 20
WINDOW_SECONDS = 15 * 60

TOO_MANY = "Too many failed sign-ins. Wait 15 minutes and try again."
NEEDS_AUTHENTICATOR = (
    "This account has no authenticator app set up, and the admin site needs one. "
    "Sign in to the Beldium app with this account, set up two-step sign-in, then come back."
)
WRONG_CODE = "That code is not right. Check your authenticator app and try again."


def _client_address(request):
    if request is None:
        return "unknown"
    # Same reading of X-Forwarded-For (with NUM_PROXIES) as the API throttles.
    return BaseThrottle().get_ident(request) or "unknown"


def _keys(request, username):
    email = str(username or "").strip().lower()
    digest = hashlib.sha256(email.encode()).hexdigest() if email else "missing"
    return (
        (f"admin-login:email:{digest}", MAX_FAILURES_PER_EMAIL),
        (f"admin-login:addr:{_client_address(request)}", MAX_FAILURES_PER_ADDRESS),
    )


def is_blocked(request, username):
    return any((cache.get(key) or 0) >= limit for key, limit in _keys(request, username))


def record_failure(request, username):
    for key, _limit in _keys(request, username):
        if cache.add(key, 1, WINDOW_SECONDS):
            continue
        try:
            cache.incr(key)
        except ValueError:
            cache.set(key, 1, WINDOW_SECONDS)


def clear_failures(request, username):
    # Only the email's count; the address keeps its count so one good
    # sign-in cannot reset a guessing run against other accounts.
    cache.delete(_keys(request, username)[0][0])


class AdminLoginForm(AdminAuthenticationForm):
    code = forms.CharField(
        label="Authenticator or backup code",
        required=False,
        max_length=20,
        widget=forms.TextInput(attrs={"autocomplete": "one-time-code", "inputmode": "numeric"}),
    )

    def clean(self):
        username = self.cleaned_data.get("username")
        if is_blocked(self.request, username):
            raise forms.ValidationError(TOO_MANY, code="too_many_attempts")
        try:
            cleaned = super().clean()
        except forms.ValidationError:
            record_failure(self.request, username)
            raise
        user = self.get_user()
        if user is None:
            # Email or password left blank: the field errors already say so.
            return cleaned
        device = mfa.confirmed_device(user)
        if device is None:
            if getattr(settings, "ADMIN_SECOND_STEP_REQUIRED", True):
                record_failure(self.request, username)
                raise forms.ValidationError(NEEDS_AUTHENTICATOR, code="authenticator_required")
        else:
            try:
                mfa.verify(device, cleaned.get("code"))
            except mfa.MfaLocked:
                record_failure(self.request, username)
                raise forms.ValidationError(TOO_MANY, code="too_many_attempts")
            except mfa.InvalidMfaCode:
                record_failure(self.request, username)
                raise forms.ValidationError(WRONG_CODE, code="invalid_code")
        clear_failures(self.request, username)
        return cleaned
