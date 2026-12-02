"""List logistics applications that never answered the mineral question (LC-03).

Applications created before the explicit declaration have no yes or no answer,
so the Mineral transport domain was decided from their services alone. By
default this only prints them. With --raise-requests it shows the information
requests it would raise; add --commit to raise them, one per application under
review, in the name of the reviewer given with --reviewer.
"""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import AccountAuditEvent
from logistics import mineral, services
from logistics.models import InformationRequest, LogisticsApplication

REASON = 'Mineral haulage declaration'
MESSAGE = (
    'Please tell us whether you transport solid minerals. If you do, complete the mineral '
    'haulage section: the minerals, haulage services, vehicle access, capacity, operating '
    'states and corridors, your authorisation, and the chain of custody declarations.'
)


def missing_declaration():
    rows = []
    applications = (LogisticsApplication.objects.exclude(status='draft')
                    .select_related('company__organisation').prefetch_related('sections'))
    for application in applications:
        section = next((s for s in application.sections.all() if s.key == 'mineral'), None)
        if section is None or mineral.declaration(section.data) is not None:
            continue
        rows.append((application, section))
    return rows


class Command(BaseCommand):
    help = 'List applications with no mineral haulage declaration, and optionally ask them for one.'

    def add_arguments(self, parser):
        parser.add_argument('--raise-requests', action='store_true',
                            help='Show the information requests that would be raised.')
        parser.add_argument('--commit', action='store_true',
                            help='Actually raise them. Needs --raise-requests and --reviewer.')
        parser.add_argument('--reviewer', help='Email of the reviewer the requests are raised as.')
        parser.add_argument('--due-days', type=int, default=14)

    def handle(self, *args, **options):
        rows = missing_declaration()
        if not rows:
            self.stdout.write('Every submitted application has a mineral declaration.')
            return
        self.stdout.write(f'{len(rows)} application(s) have no mineral declaration:')
        for application, section in rows:
            self.stdout.write(
                f'  {application.pk}  {application.company.organisation.name}  status={application.status}  '
                f'mineral services={"yes" if mineral.services_mention_minerals(application.company) else "no"}  '
                f'domain={"applicable" if section.applicable else "not applicable"}/{section.status}')

        if not options['raise_requests']:
            return
        reviewable = [(a, s) for a, s in rows if a.status in services.REVIEWABLE
                      and not a.requests.filter(reason=REASON, status='open').exists()]
        self.stdout.write(f'{len(reviewable)} of them are under review with no open mineral request.')
        if not options['commit']:
            self.stdout.write('Dry run: no request raised. Add --commit --reviewer <email> to raise them.')
            return
        if not options['reviewer']:
            raise CommandError('--commit needs --reviewer, the person the requests are raised as.')
        try:
            reviewer = get_user_model().objects.get(email__iexact=options['reviewer'], is_active=True)
        except get_user_model().DoesNotExist:
            raise CommandError(f'No active user with email {options["reviewer"]}.')

        due = timezone.localdate() + timedelta(days=options['due_days'])
        for application, _ in reviewable:
            with transaction.atomic():
                item = InformationRequest.objects.create(
                    application=application, reason=REASON, message=MESSAGE, items=[], due_date=due,
                    raised_by=reviewer)
                application.status = 'awaiting_information'
                application.save(update_fields=['status', 'updated_at'])
                AccountAuditEvent.objects.create(
                    actor=reviewer, event_type='logistics.information_requested',
                    metadata={'company_id': str(application.company_id),
                              'organisation_id': str(application.company.organisation_id),
                              'request_id': str(item.pk), 'source': 'mineral_declaration_gaps'})
            services.notify(application.company, f'Information requested: {REASON}',
                            services.request_body(item), to=(services.COMPANY,))
            self.stdout.write(f'  raised {item.pk} on {application.pk}')
