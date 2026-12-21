"""Server-side contract for the new eight-step sector operator applications.

The step data is versioned separately from legacy participant applications.
The field names here are the API contract used by the new operator forms.
"""

SECOND_EXPORT_DECLARATION = (
    "I confirm this information is true and complete, and I understand this "
    "submission is not a regulatory approval or export permit."
)

COMMON = {
    1: ("registeredName", "cacNumber", "tin", "address", "state", "lga", "businessEmail", "businessPhone", "yearEstablished", "description"),
    2: ("fullName", "jobTitle", "workEmail", "phone", "relationship", "authorised"),
    8: ("accurate", "authority", "notApproval"),
}

SECTOR_FIELDS = {
    "export": {
        1: ("primaryActivity",),
        2: ("signatoryDesignation",),
        3: ("registrationStatus", "nepcReference", "mineralAuthorisation", "issuingAuthority", "authorisationReference", "operatingScope"),
        4: ("mineralProducts", "productForm", "productDescription", "sourcingStates", "sourcingModel", "destinationCountries", "buyerCategory", "activityDescription"),
        5: ("sourceType", "supplierIdentification", "originDeclaration", "supplierVerification", "acquisitionRecords", "aggregationArrangements", "materialIdentification", "chainOfCustody", "weighingControls", "assayEvidence", "recordkeeping"),
        6: ("regulatoryOperations",),
        7: ("readiness",),
    },
    "processing": {
        1: ("organisationType",),
        3: ("primaryMethod", "minerals", "monthlyCapacityKg", "feedstock", "inputForm", "outputForm", "operatingStates", "customerCategories", "serviceModel"),
        4: ("facilities",),
        5: ("equipment", "processFlow", "feedstockHandling", "productRecovery", "tailingsManagement", "segregation", "samplingPoints", "weighing", "monitoring"),
        6: ("applicability",),
        7: ("readiness",),
    },
    "warehousing": {
        1: ("organisationType",),
        3: ("primaryService", "minerals", "storageTypes", "customerCategories", "operatingGeography", "ownershipModel", "operatingSchedule"),
        4: ("facilities",),
        5: ("storageZones", "segregation", "loading", "weighbridge", "handlingEquipment", "security", "accessControl", "fireSafety", "environmentalControls", "maintenance", "inventoryProcedures"),
        6: ("corporateRegistration", "facilityOccupation", "authorisations", "hseFireSafety", "environmentalControls", "securityProcedures", "insurance", "custodyStockControl"),
        7: ("readiness",),
    },
}

READINESS_COUNTS = {"export": 24, "processing": 21, "warehousing": 8}


def _filled(value):
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def missing_fields(application):
    """Return stable step.field paths for anything that blocks submission."""
    if application.flow_version != 2:
        return []
    missing = []
    for number in range(1, 9):
        data = application.steps.get(str(number), {})
        if not isinstance(data, dict):
            missing.append(f"steps.{number}")
            continue
        fields = COMMON.get(number, ()) + SECTOR_FIELDS[application.sector].get(number, ())
        for field in fields:
            if not _filled(data.get(field)):
                missing.append(f"steps.{number}.{field}")
    declarations = application.steps.get("8", {})
    if not isinstance(declarations, dict):
        declarations = {}
    for field in ("accurate", "authority", "notApproval"):
        if declarations.get(field) is not True and f"steps.8.{field}" not in missing:
            missing.append(f"steps.8.{field}")
    if application.sector == "export" and declarations.get("secondDeclarationConfirmed") is not True:
        missing.append("steps.8.secondDeclarationConfirmed")
    for number in (4, 5, 7):
        data = application.steps.get(str(number), {})
        if not isinstance(data, dict):
            continue
        for field in ("facilities", "equipment", "readiness"):
            if field not in SECTOR_FIELDS[application.sector].get(number, ()):
                continue
            entries = data.get(field)
            if not isinstance(entries, list) or not entries or any(not isinstance(entry, dict) for entry in entries):
                missing.append(f"steps.{number}.{field}")
    step_seven = application.steps.get("7", {})
    readiness = step_seven.get("readiness", []) if isinstance(step_seven, dict) else []
    if isinstance(readiness, list):
        if len(readiness) != READINESS_COUNTS[application.sector]:
            missing.append("steps.7.readiness.count")
        categories = [entry.get("category") for entry in readiness if isinstance(entry, dict) and isinstance(entry.get("category"), str)]
        if len(categories) != len(set(categories)):
            missing.append("steps.7.readiness.duplicate_category")
        uploaded = set(application.documents.filter(is_current=True).values_list("title", flat=True))
        for index, entry in enumerate(readiness):
            if not isinstance(entry, dict) or not isinstance(entry.get("category"), str) or not _filled(entry.get("category")):
                missing.append(f"steps.7.readiness.{index}.category")
                continue
            if entry.get("ready") is True and entry["category"] not in uploaded:
                missing.append(f"steps.7.readiness.{index}.file")
            if application.sector == "warehousing":
                if not _filled(entry.get("reference")):
                    missing.append(f"steps.7.readiness.{index}.reference")
                if entry.get("status") in {"pending", "to_be_confirmed", None}:
                    missing.append(f"steps.7.readiness.{index}.status")
                if entry.get("status") == "not_applicable" and not _filled(entry.get("basis")):
                    missing.append(f"steps.7.readiness.{index}.basis")
    return list(dict.fromkeys(missing))
