"""Deterministic review gates and idempotent expiry monitoring."""
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.audit import record_account_event
from accounts.models import User
from common.exceptions import ConflictError
from compliance.logistics_documents import (
    LOGISTICS_DOCUMENT_CONDITIONS, LOGISTICS_DOCUMENT_DOMAINS, LOGISTICS_DOCUMENT_TITLES, LOGISTICS_DOCUMENTS,
    LOGISTICS_REQUIRED_DOCUMENT_TYPES,
)
from logistics import data_platform, metadata, mineral, models as m

EDITABLE = {'draft', 'awaiting_information', 'rejected'}
REVIEWABLE = {'under_review', 'awaiting_information', 'conditionally_approved'}


def is_independent(company):
    """An owner-driver filed through the independent operator flow."""
    return (company.representative or {}).get('relationship') == 'Owner-driver'


def lifecycle_email(application, event):
    """Log and send one application milestone email (LC-02)."""
    from common import lifecycle

    company = application.company
    return lifecycle.record(
        event, sector='logistics', application=application, reference=company.reference,
        organisation=company.organisation,
        recipient=lifecycle.applicant_email(contact=company.contact_email, user=application.created_by,
                                            organisation=company.organisation),
        link=lifecycle.portal_link(
            application.created_by, '/logistics/partner/application',
            logistics_path='/independent/compliance' if is_independent(company) else '/portal/application-record'),
        cycle=lifecycle.cycle_of(application.submitted_at),
        when=application.reviewed_at if event == lifecycle.VERIFIED else timezone.now(),
        label='independent logistics operator' if is_independent(company) else 'logistics',
    )


def audit(request, company, event, **metadata):
    record_account_event(request, 'logistics.' + event, company_id=str(company.pk), organisation_id=str(company.organisation_id), **metadata)


def desk_users():
    """Active members of every verified compliance partner working logistics.

    The same audience ``organisations.access`` lets onto the logistics desk, so
    an application nobody has claimed yet still reaches someone who can claim
    it. Without this, in-app alerts only reached people already tied to the
    company, which before a claim is nobody on the desk.
    """
    from organisations import access
    from organisations.models import Organisation, OrganisationType

    partners = Organisation.objects.filter(
        organisation_type__in=[OrganisationType.COMPLIANCE_PARTNER, OrganisationType.INSPECTION_BODY],
        verification_status='verified',
    ).select_related('compliance_application').prefetch_related('sector_grants')
    allowed = [org.pk for org in partners if access.sector_allowed(org, 'logistics')]
    return User.objects.filter(
        is_active=True,
        organisation_memberships__organisation_id__in=allowed,
        organisation_memberships__is_active=True,
    )


COMPANY = 'company'
REVIEWERS = 'reviewers'
DESK = 'desk'


def notify(company, title, body, *, to=(COMPANY, REVIEWERS), exclude=None):
    """Create an in-app notification for each person in the chosen audiences.

    ``company`` is the company's own members; ``reviewers`` is staff, holders
    of a grant on the company and the reviewer who claimed it; ``desk`` adds
    every verified logistics compliance partner, for events that have to reach
    the desk before anyone has claimed the application. ``exclude`` is the
    person who did the thing, who does not need telling.
    """
    query = Q(pk__in=[])
    if COMPANY in to:
        query |= Q(organisation_memberships__organisation=company.organisation, organisation_memberships__is_active=True)
    if REVIEWERS in to or DESK in to:
        query |= (
            Q(is_staff=True) |
            Q(logisticsaccessgrant__company=company, logisticsaccessgrant__is_active=True) |
            # The desk reviewer who claimed it holds no grant, but is the one waiting.
            Q(logistics_reviews__company=company)
        )
    ids = set(User.objects.filter(is_active=True).filter(query).values_list('pk', flat=True))
    if DESK in to:
        ids |= set(desk_users().values_list('pk', flat=True))
    if exclude is not None:
        ids.discard(exclude.pk)
    m.Notification.objects.bulk_create([m.Notification(company=company, recipient_id=pk, title=title, body=body) for pk in ids])


def review_audience(application):
    """Who hears about partner activity: the claimed reviewer, or the whole desk while unclaimed."""
    return (REVIEWERS,) if application.reviewer_id else (REVIEWERS, DESK)


DECISION_LABELS = {
    'approved': 'Approved',
    'conditionally_approved': 'Conditionally approved',
    'rejected': 'Not approved',
}


def request_body(item):
    """An information request in words the partner can act on: what, and by when."""
    lines = [item.message.strip() or item.reason]
    if item.items:
        lines.append('Documents requested: ' + '; '.join(item.items) + '.')
    if item.due_date:
        due = item.due_date.strftime('%d %b %Y') if hasattr(item.due_date, 'strftime') else item.due_date
        lines.append(f'Due {due}.')
    return '\n'.join(lines)


def sync_organisation_status(application, actor):
    """Carry a logistics decision onto the company's organisation record.

    A haulage company is vetted on the logistics desk, not on the partner
    vetting desk, so without this its organisation kept saying "under review"
    after the desk approved it, and every screen that reads the organisation
    (onboarding status, timeline) disagreed with the logistics workspace.
    Only a logistics company is touched: its type grants no desk power, so
    marking it verified opens nothing beyond its own workspace.
    """
    from organisations.models import OrganisationType

    organisation = application.company.organisation
    if organisation is None or organisation.organisation_type != OrganisationType.LOGISTICS_COMPANY:
        return
    if application.status in {'approved', 'conditionally_approved'}:
        organisation.verification_status = 'verified'
        organisation.verified_at, organisation.verified_by = timezone.now(), actor
        organisation.rejection_reason = ''
    elif application.status == 'rejected' and organisation.verification_status == 'verified':
        # A logistics rejection can be fixed and resubmitted, so the
        # organisation is not marked rejected (that would also disable its join
        # code); it just stops claiming to be verified.
        organisation.verification_status = 'under_review'
        organisation.rejection_reason = application.rationale
    else:
        return
    organisation.save(update_fields=['verification_status', 'verified_at', 'verified_by', 'rejection_reason', 'updated_at'])


def assert_state(application, states):
    if application.status not in states:
        raise ConflictError(f'This action is unavailable while the application is {application.status}.', code='invalid_application_state')


def resume_review(application):
    """Hand the application back to the desk once nothing waits on the applicant.

    A request or a rejected document parks the application on
    ``awaiting_information``, and a decision is only recorded from
    ``under_review``. Without this the reviewer accepts the replacement and
    still cannot decide, because nothing else moves the status back.
    """
    if application.status != 'awaiting_information':
        return
    if application.requests.exclude(status='accepted').exists():
        return
    if application.documents.filter(is_current=True, status='rejected').exists():
        return
    application.status = 'under_review'
    application.save(update_fields=['status', 'updated_at'])


def outstanding_condition_for(application, data, previous):
    """The open condition an upload answers when the uploader did not name one.

    The version being replaced may already be evidence for an open condition,
    or exactly one open condition may ask for this document type. Anything
    less certain stays unlinked; the reviewer can link it by hand.
    """
    if previous is not None and previous.condition_id and not previous.condition.cleared_at:
        return previous.condition
    matches = list(application.conditions.filter(cleared_at__isnull=True, requested_document_type=data['document_type'])[:2])
    return matches[0] if len(matches) == 1 else None


def supersede_for_condition(application, data, condition):
    """Retire the current version of this document type so the upload can answer ``condition``.

    The replaced file may never have been linked to a condition (an original
    CAC uploaded at onboarding), so unlike an ordinary new version the link
    may change. The review section, scope, vehicle and driver carry over, which
    keeps the register to one current row per document type.
    Returns the replaced version (or None) and the fields the new one inherits.
    """
    if condition.application_id != application.pk or condition.cleared_at:
        raise ConflictError('Choose an outstanding condition for this application.', code='condition_not_open')
    if condition.requested_document_type and data['document_type'] != condition.requested_document_type:
        raise ConflictError('Upload the document type this condition asks for.', code='condition_document_type')
    if condition.domain and data['domain'] != condition.domain:
        raise ConflictError('Upload this evidence to the section the condition names.', code='condition_domain')
    previous = application.documents.filter(document_type=data['document_type'], is_current=True).first()
    if previous is None:
        return None, {'service_scope': data.get('service_scope') or condition.service_scope}
    if previous.domain != data['domain']:
        raise ConflictError('A document version must retain its domain, scope and linked records.', code='document_identity_changed')
    if previous.condition_id and previous.condition_id != condition.pk and not previous.condition.cleared_at:
        raise ConflictError('That document is evidence for another open condition.', code='document_linked_elsewhere')
    previous.is_current = False
    previous.save(update_fields=['is_current'])
    return previous, {'service_scope': previous.service_scope, 'vehicle': previous.vehicle, 'driver': previous.driver}


def is_mineral_company(company):
    return mineral.services_mention_minerals(company)


def set_mineral_applicability(application, data=None):
    """Make the mineral domain applicable exactly when minerals are required.

    A change of applicability throws away any verdict the domain held: a
    "passed" recorded while it was not applicable says nothing about a
    declaration the reviewer has not seen, so it goes back to pending.
    """
    section = application.sections.filter(key=m.Domain.MINERAL).first()
    if section is None:
        return
    applicable = mineral.mineral_required(application, section.data if data is None else data)
    if section.applicable == applicable:
        return
    section.applicable = applicable
    section.status, section.score = 'pending', 0
    section.reviewed_by, section.reviewed_at, section.review_notes = None, None, ''
    section.save(update_fields=['applicable', 'status', 'score', 'reviewed_by', 'reviewed_at', 'review_notes', 'updated_at'])


def sync_mineral_section(company):
    """Keep the mineral domain in step with the declared services while the applicant can still edit."""
    application = m.LogisticsApplication.objects.filter(company=company, status__in=EDITABLE).first()
    if application:
        set_mineral_applicability(application)


def initialise(application):
    mineral = is_mineral_company(application.company)
    m.DomainReview.objects.bulk_create([
        m.DomainReview(application=application, key=key, applicable=key != 'mineral' or mineral)
        for key in m.Domain.values
    ])
    application.domain_weights = {key: 1 for key in m.Domain.values}
    application.save(update_fields=['domain_weights'])


def valid_documents(application):
    return application.documents.filter(is_current=True).exclude(status='rejected').filter(Q(expires_on__isnull=True) | Q(expires_on__gte=timezone.localdate()))


def checklist(application, show_driver_evidence=True):
    """The document checklist with where this application stands on each item.

    ``satisfied`` follows the same rule as the submission gate in ``progress``:
    the current file must not be rejected and must not be past its expiry. The
    driver schedule is reported as ``restricted`` to readers who may not see
    driver evidence, so a regulator never learns more than the register shows.
    """
    today = timezone.localdate()
    current = {doc.document_type: doc for doc in application.documents.filter(
        is_current=True, document_type__in=LOGISTICS_DOCUMENT_TITLES)}
    rows = []
    for document_type, title, required, _ in LOGISTICS_DOCUMENTS:
        domain = LOGISTICS_DOCUMENT_DOMAINS[document_type]
        document = current.get(document_type)
        row = {'document_type': document_type, 'title': title, 'required': required,
               'applies_when': LOGISTICS_DOCUMENT_CONDITIONS[document_type], 'domain': domain,
               'status': 'not_submitted', 'satisfied': False,
               'document_id': None, 'version': None, 'expires_on': None}
        if domain == 'driver' and not show_driver_evidence:
            row['status'] = 'restricted'
        elif document:
            expired = bool(document.expires_on and document.expires_on < today)
            row.update(document_id=document.pk, version=document.version, expires_on=document.expires_on,
                       status='rejected' if document.status == 'rejected' else 'expired' if expired else document.status,
                       satisfied=document.status != 'rejected' and not expired)
        rows.append(row)
    return rows


def evidence_checks(application, data):
    """Reviewer-only advice on an upload, read from the file before it is stored."""
    found = metadata.inspect(data['file'])
    duplicates = application.documents.filter(is_current=True, file_metadata__sha256=found['sha256']).exclude(
        document_type=data['document_type']).values_list('title', flat=True)
    return {'file_metadata': found,
            'review_tags': metadata.advise(found, issued_on=data.get('issued_on'), duplicates=list(duplicates))}


def pass_blockers(application, section):
    """Current reasons a domain cannot hold a passed verdict."""
    if not section.applicable:
        return []
    reasons = []
    if not section.data:
        reasons.append('section_data')
    if section.key == m.Domain.DATA:
        reasons.extend(data_platform.missing(section.data or {}))
    documents = application.documents.filter(domain=section.key, is_current=True)
    required = {key for key in LOGISTICS_REQUIRED_DOCUMENT_TYPES if LOGISTICS_DOCUMENT_DOMAINS[key] == section.key}
    if section.key == m.Domain.DATA and getattr(settings, 'LOGISTICS_DATA_EVIDENCE_REQUIRED', False):
        required.add('logistics_data_protection_evidence')
    supplied = set(documents.values_list('document_type', flat=True))
    reasons.extend(f'document:{key}' for key in sorted(required - supplied))
    if documents.exclude(status='verified').exists():
        reasons.append('documents_not_verified')
    if documents.filter(expires_on__lt=timezone.localdate()).exists():
        reasons.append('documents_expired')
    return reasons


def progress(application):
    sections = list(application.sections.all())
    required = [section for section in sections if section.applicable]
    supplied = set(valid_documents(application).values_list('document_type', flat=True))
    missing_data = [section.key for section in required if not section.data or (section.key == m.Domain.DATA and data_platform.missing(section.data))]
    missing_types = LOGISTICS_REQUIRED_DOCUMENT_TYPES - supplied
    if getattr(settings, 'LOGISTICS_DATA_EVIDENCE_REQUIRED', False) and 'logistics_data_protection_evidence' not in supplied:
        missing_types.add('logistics_data_protection_evidence')
    missing_evidence = sorted({LOGISTICS_DOCUMENT_DOMAINS[key] for key in missing_types})
    checks = {
        'account': bool(application.created_by.is_active and application.created_by.email_verified_at),
        'company': bool(application.company.contact_email and application.company.services),
        'fleet': application.company.vehicles.filter(is_active=True).exists(),
        'drivers': application.company.drivers.filter(is_active=True).exists(),
        'sections': bool(required) and not missing_data,
        'documents': bool(required) and not missing_types,
        'requests': not application.requests.exclude(status='accepted').exists(),
    }
    return {'percent': round(sum(checks.values()) / len(checks) * 100), 'checks': checks,
            'missing_sections': missing_data, 'missing_document_domains': missing_evidence,
            'missing_document_types': sorted(missing_types),
            'documents_submitted': application.documents.filter(is_current=True).count(),
            'domains_required': len(required)}


def risk(application):
    sections = [s for s in application.sections.all() if s.applicable]
    total = sum(application.domain_weights.get(s.key, 1) for s in sections)
    score = round(sum(s.score * application.domain_weights.get(s.key, 1) for s in sections) / total, 2) if total else 0
    return {'compliance_score': score, 'risk_band': 'low' if score >= 85 else 'medium' if score >= 65 else 'high',
            'policy_version': application.policy_version, 'weights': application.domain_weights,
            'domains': {s.key: {'score': s.score, 'status': s.status} for s in sections}}


def require_complete(application):
    result = progress(application)
    if result['percent'] != 100:
        raise ConflictError('Complete the application and resolve outstanding information requests.', code='application_incomplete', details=result)
    invalid = application.documents.filter(is_current=True).filter(Q(status='rejected') | Q(expires_on__lt=timezone.localdate()))
    if invalid.exists():
        raise ConflictError('Replace rejected or expired evidence before submission.', code='invalid_evidence')


def require_approval(application, conditional=False):
    require_complete(application)
    if application.documents.filter(is_current=True).exclude(status='verified').exists():
        raise ConflictError('All current evidence must be verified.', code='documents_not_verified')
    allowed = {'passed', 'attention'} if conditional else {'passed'}
    if application.sections.filter(applicable=True).exclude(status__in=allowed).exists():
        raise ConflictError('Complete the required domain sign-offs.', code='domains_not_cleared')
    blocked = {section.key: pass_blockers(application, section) for section in application.sections.filter(applicable=True)}
    blocked = {key: reasons for key, reasons in blocked.items() if reasons}
    if blocked:
        raise ConflictError('Passed domains have outstanding requirements.', code='domain_evidence_incomplete', details={'domains': blocked})
    # A verdict with nothing behind it (recorded while the domain was not
    # applicable, or before the applicant supplied it) is not a pass.
    empty = [s.key for s in application.sections.filter(applicable=True, status='passed') if not s.data]
    if empty:
        raise ConflictError('A passed domain has no applicant details behind it; review it again.',
                            code='domain_data_missing', details={'domains': empty})
    if not conditional and application.conditions.filter(cleared_at__isnull=True).exists():
        raise ConflictError('Clear all approval conditions first.', code='conditions_not_cleared')
    if not conditional and application.company.restrictions.filter(resolved_at__isnull=True).exists():
        raise ConflictError('Resolve active service restrictions before full approval.', code='scope_restricted')


def credential_event(company, key, kind, message, document=None):
    event, created = m.MonitoringEvent.objects.get_or_create(event_key=key, defaults={
        'company': company, 'kind': kind, 'message': message, 'document': document})
    if created:
        notify(company, 'Credential ' + kind, message)
    return event, created


@transaction.atomic
def monitor_expiries():
    """No file parsing or claimed government/telematics integration."""
    today = timezone.localdate()
    created = 0
    for application in m.LogisticsApplication.objects.select_for_update().select_related('company'):
        if application.status in {'draft', 'rejected'}:
            continue
        company = application.company
        for document in application.documents.filter(is_current=True, expires_on__isnull=False):
            days = (document.expires_on - today).days
            if days > 30:
                continue
            kind = 'expired' if days < 0 else 'expiring'
            _, new = credential_event(company, f'document:{document.pk}:{kind}', kind,
                                      f'{document.title} expires on {document.expires_on}.', document)
            created += int(new)
            if days < 0 and document.service_scope:
                # All monitor runs lock the application, preventing duplicate restrictions.
                if not company.restrictions.filter(source_document=document, automatic=True, resolved_at__isnull=True).exists():
                    m.ScopeRestriction.objects.create(company=company, service_scope=document.service_scope,
                        reason=f'Credential expired: {document.title}', source_document=document, automatic=True)
        for model, fields in [(m.Vehicle, ['insurance_expiry', 'roadworthiness_expiry']), (m.Driver, ['licence_expiry', 'medical_expiry'])]:
            for obj in model.objects.filter(company=company, is_active=True):
                for field in fields:
                    expiry = getattr(obj, field)
                    # Declared dates may be left blank on the application; there is nothing to monitor then.
                    if expiry is None:
                        continue
                    if (expiry - today).days <= 30:
                        kind = 'expired' if expiry < today else 'expiring'
                        _, new = credential_event(company, f'{model.__name__}:{obj.pk}:{field}:{expiry}:{kind}', kind,
                            f'{model.__name__} {obj.pk}: {field} is due on {expiry}.')
                        created += int(new)
    return {'new_events': created}
