"""The mineral haulage declaration and what it decides (LC-03).

An operator says whether it transports solid minerals. Yes makes the Mineral
transport domain applicable and requires the capability details below; No is
an explicit, recorded non-mineral declaration that lets the reviewer close the
domain as not applicable. Without a declaration the declared services decide,
as they always have for organisation onboarding.
"""
from datetime import date

from common.exceptions import ConflictError

DECLARATION_KEY = 'transports_minerals'

HAULAGE_SERVICES = {
    'mine_to_warehouse', 'mine_to_processing', 'facility_to_port', 'inter_facility', 'other',
}
VEHICLE_ACCESS = {'owned', 'leased', 'contracted', 'assigned_vehicle', 'driver_only'}
CUSTODY_DECLARATIONS = ('loading', 'weighing', 'securing', 'delivery_evidence', 'incident_reporting')


def services_mention_minerals(company):
    return any('mineral' in service.lower() for service in company.services)


def declaration(data):
    """True or False when the operator answered the question, None when it never did."""
    value = (data or {}).get(DECLARATION_KEY)
    return value if isinstance(value, bool) else None


def mineral_required(application, data=None):
    """Whether the Mineral transport domain applies to this application."""
    if services_mention_minerals(application.company):
        return True
    if data is None:
        section = application.sections.filter(key='mineral').first()
        data = section.data if section else {}
    return declaration(data) is True


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _texts(value):
    return isinstance(value, list) and bool(value) and all(_text(item) for item in value)


def _positive(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def validate_declaration(application, data):
    """Refuse an incomplete or contradictory mineral declaration.

    Only checked when the operator answered the question, so the free-form
    declarations the organisation flow already saves keep working.
    """
    answer = declaration(data)
    if DECLARATION_KEY in data and answer is None:
        raise ConflictError('Answer whether you transport solid minerals with yes or no.', code='mineral_declaration_invalid')
    if answer is None:
        return
    if answer is False:
        if services_mention_minerals(application.company):
            raise ConflictError('Your declared services include mineral haulage, so declare the mineral capability.',
                                code='mineral_declaration_conflict')
        return

    missing = []
    if not _texts(data.get('minerals')):
        missing.append('minerals')
    if 'other' in (data.get('minerals') or []) and not _text(data.get('minerals_other')):
        missing.append('minerals_other')
    services = data.get('haulage_services')
    if not _texts(services) or not set(services) <= HAULAGE_SERVICES:
        missing.append('haulage_services')
    access = data.get('vehicle_access')
    if not _texts(access) or not set(access) <= VEHICLE_ACCESS:
        missing.append('vehicle_access')
    depends = data.get('capacity_depends_on_assigned_vehicle') is True
    if depends and access != ['driver_only'] and 'driver_only' not in (access or []):
        missing.append('capacity_depends_on_assigned_vehicle')
    if not depends:
        if not _positive(data.get('payload_tonnes_per_trip')):
            missing.append('payload_tonnes_per_trip')
        if not _positive(data.get('monthly_capacity_tonnes')):
            missing.append('monthly_capacity_tonnes')
    if not _texts(data.get('operating_states')):
        missing.append('operating_states')
    if not _texts(data.get('corridors')):
        missing.append('corridors')

    authorisation = data.get('authorisation')
    if not isinstance(authorisation, dict) or authorisation.get('status') not in {'held', 'not_applicable'}:
        missing.append('authorisation')
    elif authorisation['status'] == 'held':
        for key in ('reference', 'issuer', 'expires_on'):
            if not _text(authorisation.get(key)):
                missing.append(f'authorisation.{key}')
        try:
            if _text(authorisation.get('expires_on')) and date.fromisoformat(authorisation['expires_on']) < date.today():
                missing.append('authorisation.expires_on')
        except ValueError:
            missing.append('authorisation.expires_on')
    elif not _text(authorisation.get('not_applicable_reason')):
        missing.append('authorisation.not_applicable_reason')

    custody = data.get('custody')
    if not isinstance(custody, dict) or not all(custody.get(key) is True for key in CUSTODY_DECLARATIONS):
        missing.append('custody')

    if missing:
        raise ConflictError('Complete the mineral haulage declaration.', code='mineral_declaration_incomplete',
                            details={'missing': missing})
