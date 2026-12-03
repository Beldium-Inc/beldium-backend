"""Check that the virus scanner answers, end to end, through the app's own code.

    python manage.py check_scanner

Sends two small in-memory files through ``inspect_upload``, the same function
every upload uses: a harmless file, which must come back "clean", and the
standard EICAR test string, which every scanner reports as a virus on purpose
and which cannot harm anything. Nothing is stored. Exit status 0 only if both
answers are right, so it can be run after setting CLAMAV_HOST (runbook
section 8) and again whenever uploads show "Not scanned yet".
"""
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management.base import BaseCommand, CommandError

from common.scanning import inspect_upload

# The EICAR string, split so this file is not itself flagged by a scanner.
EICAR = (
    b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$"
    + b"EICAR-STANDARD-ANTIVIRUS-TEST-FILE!"
    + b"$H+H*"
)
CLEAN = b"%PDF-1.4\nBeldium scanner check, harmless text.\n%%EOF\n"


class Command(BaseCommand):
    help = "Send a harmless file and the EICAR test file to the virus scanner and report what it says."

    def handle(self, *args, **options):
        host = getattr(settings, "CLAMAV_HOST", "")
        if not host:
            raise CommandError(
                "CLAMAV_HOST is not set, so uploads show 'Not scanned yet'. "
                "Set it under web in deploy/ecs/config.json (runbook section 8)."
            )
        port = getattr(settings, "CLAMAV_PORT", 3310)
        self.stdout.write(f"Scanner: {host}:{port}")

        clean = inspect_upload(SimpleUploadedFile("clean.pdf", CLEAN))["scan_status"]
        infected = inspect_upload(SimpleUploadedFile("eicar.txt", EICAR))["scan_status"]
        self.stdout.write(f"Harmless file: {clean} (expected clean)")
        self.stdout.write(f"EICAR test file: {infected} (expected infected)")

        if clean == "pending" and infected == "pending":
            raise CommandError(
                "The scanner did not answer (files stayed 'pending'). Check that the ClamAV task is "
                "running and healthy, that its security group allows port 3310 from the web tasks, "
                "and that CLAMAV_HOST is its DNS name."
            )
        if clean != "clean" or infected != "infected":
            raise CommandError("The scanner answered, but not as expected. Do not rely on it yet.")
        self.stdout.write(self.style.SUCCESS("Scanner works: clean file passed, test virus was caught."))
