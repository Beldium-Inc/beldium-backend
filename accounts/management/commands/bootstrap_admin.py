from django.conf import settings
from django.core.management.base import BaseCommand

from accounts.models import User
from common.environment_guard import require_safe_environment


class Command(BaseCommand):
    """Creates the superuser from ADMIN_EMAIL/ADMIN_BOOTSTRAP_SECRET.

    Exists so you can reach /admin/ without Render shell access. Always syncs
    the password to ADMIN_BOOTSTRAP_SECRET on every boot; this is also the
    recovery path if that password is ever lost: change the env var, redeploy,
    log in with the new value.

    It never promotes an ordinary account. If ADMIN_EMAIL belongs to an
    account that is not already staff (for example one someone registered
    through the app, or one carried over from the legacy import), it stops
    and changes nothing, because anyone who can register that address would
    otherwise become a superuser on the next deploy. Use a dedicated address,
    or promote the account by hand if that is really what you want.
    """

    help = "Create the admin user, or sync its password, from ADMIN_EMAIL/ADMIN_BOOTSTRAP_SECRET."

    def add_arguments(self, parser):
        parser.add_argument(
            "--confirm-environment",
            help="Type the environment's name (for example production) to run it outside ci and local.",
        )

    def handle(self, *args, **options):
        require_safe_environment("bootstrap_admin", confirmed_environment=options.get("confirm_environment"))
        email = getattr(settings, "ADMIN_EMAIL", "").strip().lower()
        password = getattr(settings, "ADMIN_BOOTSTRAP_SECRET", "")
        if not email or not password:
            self.stdout.write("ADMIN_EMAIL/ADMIN_BOOTSTRAP_SECRET not set, skipping admin bootstrap.")
            return

        user, created = User.objects.get_or_create(
            email=email,
            defaults={"is_staff": True, "is_superuser": True, "is_active": True},
        )
        if not created and not user.is_staff:
            self.stderr.write(
                f"{email} belongs to an existing account that is not staff. "
                "Refusing to make it an admin; set ADMIN_EMAIL to a dedicated address."
            )
            return
        user.is_staff = True
        user.is_superuser = True
        user.is_active = True
        user.set_password(password)
        user.save(update_fields=["is_staff", "is_superuser", "is_active", "password"])
        self.stdout.write(f"{'Created' if created else 'Synced'} admin user {email}.")
