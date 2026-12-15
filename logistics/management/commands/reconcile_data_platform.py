from django.core.management.base import BaseCommand
from django.db import transaction

from accounts.models import AccountAuditEvent
from logistics.models import DomainReview
from logistics.services import pass_blockers


class Command(BaseCommand):
    help = "List passed logistics domains with new blockers; use --apply to reopen them."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--include-decided", action="store_true", help="Include approved, conditionally approved and rejected applications.")

    def handle(self, *args, **options):
        count = 0
        sections = DomainReview.objects.filter(status="passed", applicable=True)
        if not options["include_decided"]:
            sections = sections.exclude(application__status__in=["approved", "conditionally_approved", "rejected"])
        for section in sections.select_related("application__company").iterator():
            blockers = pass_blockers(section.application, section)
            if not blockers:
                continue
            count += 1
            self.stdout.write(f"{section.application_id} {section.key}: {', '.join(blockers)}")
            if options["apply"]:
                with transaction.atomic():
                    locked = DomainReview.objects.select_for_update().get(pk=section.pk)
                    blockers = pass_blockers(locked.application, locked)
                    if not blockers or locked.status != "passed":
                        continue
                    locked.status = "pending"
                    locked.score = 0
                    note = "Reopened after policy reconciliation: " + ", ".join(blockers)
                    locked.review_notes = (locked.review_notes + "\n" + note).strip()
                    locked.save(update_fields=["status", "score", "review_notes", "updated_at"])
                    AccountAuditEvent.objects.create(event_type="logistics.domain_reopened", metadata={
                        "company_id": str(locked.application.company_id), "application_id": str(locked.application_id),
                        "domain": locked.key, "blockers": blockers,
                    })
        self.stdout.write(f"{count} passed domain(s) with blockers; {'reopened' if options['apply'] else 'dry run only'}.")
