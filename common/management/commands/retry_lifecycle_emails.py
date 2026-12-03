from django.core.management.base import BaseCommand

from common.lifecycle import retry_failed
from common.models import LifecycleEmail, LifecycleEmailStatus


class Command(BaseCommand):
    help = "Resend application milestone emails that failed. Delivered emails are never sent again."

    def handle(self, *args, **options):
        sent = retry_failed()
        failed = LifecycleEmail.objects.filter(status=LifecycleEmailStatus.FAILED).count()
        self.stdout.write(f"Sent {sent}. Still failed: {failed}.")
