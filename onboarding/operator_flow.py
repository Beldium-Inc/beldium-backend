"""Server-side contract for the new eight-step sector operator applications.

The step data is versioned separately from legacy participant applications.
The field names here are the API contract used by the new operator forms.
"""
import uuid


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
        6: ("regulatoryReadiness",),
        7: ("readiness",),
        8: ("secondDeclarationConfirmed",),
    },
    "processing": {
        1: ("organisationType",),
        3: ("primaryMethod", "methods", "minerals", "monthlyCapacityKg", "feedstock", "inputForm", "outputForm", "operatingStates", "customerCategories", "serviceModel"),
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
        6: ("corporateRegistration", "facilityOccupation", "authorisations", "hseFireSafety", "environmentalControls", "securityProcedures", "insurance", "custodyStockControl", "bondedAuthorisationBasis", "collateralControlArrangements"),
        7: ("readiness",),
    },
}

READINESS_CATEGORIES = {
    "export": (
        ("cac_incorporation", "CAC incorporation evidence", "corporate_registration", "organisation", ()),
        ("tax_documentation", "Tax documentation", "corporate_registration", "organisation", ()),
        ("nepc_registration", "NEPC registration evidence", "corporate_registration", "organisation", ()),
        ("mineral_export_authorisation", "Mineral trading/export authorisation", "corporate_registration", "organisation", ()),
        ("authorised_representative", "Authorised representative declaration", "corporate_registration", "organisation", ()),
        ("supplier_identification", "Supplier identification", "mineral_sourcing", "organisation", ()),
        ("mineral_origin_records", "Mineral origin records", "mineral_sourcing", "organisation", ()),
        ("source_authorisation", "Source authorisation evidence", "mineral_sourcing", "organisation", ()),
        ("chain_of_custody", "Chain of custody procedures", "mineral_sourcing", "organisation", ()),
        ("sampling_procedures", "Sampling procedures", "quality_control", "organisation", ()),
        ("laboratory_arrangements", "Laboratory testing arrangements", "quality_control", "organisation", ()),
        ("assay_report_availability", "Assay report availability", "quality_control", "organisation", ()),
        ("quality_certificate_management", "Quality certificate management", "quality_control", "organisation", ()),
        ("product_identification", "Product identification procedures", "quality_control", "organisation", ()),
        ("transport_arrangements", "Transport arrangements", "logistics_custody", "organisation", ()),
        ("warehouse_arrangements", "Warehouse/consolidation arrangements", "logistics_custody", "organisation", ()),
        ("cargo_handling_controls", "Cargo handling controls", "logistics_custody", "organisation", ()),
        ("material_movement_records", "Material movement records", "logistics_custody", "organisation", ()),
        ("shipment_security", "Shipment security arrangements", "logistics_custody", "organisation", ()),
        ("record_retention", "Record retention", "governance", "organisation", ()),
        ("compliance_contact", "Compliance contact", "governance", "organisation", ()),
        ("document_control", "Document control", "governance", "organisation", ()),
        ("incident_reporting", "Incident reporting", "governance", "organisation", ()),
        ("buyer_transaction_records", "Buyer and transaction records", "governance", "organisation", ()),
    ),
    "processing": (
        ("cac_incorporation", "CAC certificate of incorporation", "corporate_registration", "organisation", ()),
        ("tin_evidence", "TIN evidence", "corporate_registration", "organisation", ()),
        ("authorised_representative_resolution", "Authorised representative board resolution", "corporate_registration", "organisation", ()),
        ("mineral_processing_permission", "Mineral processing permission", "processing_authorisations", "organisation", ()),
        ("facility_operating_authorisation", "Facility operating authorisation", "processing_authorisations", "facility", ()),
        ("site_occupation", "Land use or site occupation document", "facility_documentation", "facility", ()),
        ("plant_layout_process_flow", "Plant layout and process flow diagram", "facility_documentation", "facility", ()),
        ("equipment_maintenance_register", "Equipment register and maintenance records", "equipment_capability", "facility", ()),
        ("weighing_calibration", "Weighing system calibration certificate", "equipment_capability", "facility", ()),
        ("environmental_assessment", "Environmental assessment or approval, where applicable", "environmental_controls", "organisation", ()),
        ("dust_emissions_control", "Dust and emissions control plan", "environmental_controls", "facility", ("crushing", "screening", "drying", "sorting")),
        ("water_use_discharge", "Water use and discharge controls", "environmental_controls", "facility", ("washing", "dewatering", "flotation", "gravity_separation")),
        ("tailings_management", "Tailings management plan", "environmental_controls", "facility", ("beneficiation", "flotation", "concentration", "gravity_separation")),
        ("reagent_storage_spill", "Reagent storage and spill prevention", "environmental_controls", "facility", ("flotation",)),
        ("hse_hazard_identification", "HSE policy and hazard identification", "occupational_health_safety", "organisation", ()),
        ("emergency_fire_response", "Emergency response and fire safety plan", "occupational_health_safety", "facility", ()),
        ("machine_guarding_noise", "Machine guarding and noise controls", "occupational_health_safety", "facility", ("crushing", "screening", "magnetic_separation")),
        ("process_sampling", "Process control and sampling procedures", "quality_process_controls", "organisation", ()),
        ("laboratory_evidence", "Laboratory evidence references", "quality_process_controls", "organisation", ()),
        ("feedstock_batch_traceability", "Feedstock identification and batch traceability procedure", "material_traceability", "organisation", ()),
        ("material_reconciliation_dispatch", "Material reconciliation and dispatch procedure", "material_traceability", "organisation", ()),
    ),
    "warehousing": (
        ("corporate_registration", "Corporate registration", "organisation", "organisation", ()),
        ("operating_authorisations", "Operating authorisations", "authorisations", "organisation", ()),
        ("insurance_custody", "Insurance and custody arrangements", "insurance_custody", "organisation", ()),
        ("facility_documentation", "Facility documentation", "facility", "facility", ()),
        ("safety_procedures", "Safety procedures", "safety", "facility", ()),
        ("environmental_controls", "Environmental controls", "environmental", "facility", ()),
        ("security_controls", "Security controls", "security", "facility", ()),
        ("equipment_maintenance", "Equipment and maintenance", "equipment", "facility", ()),
    ),
}


def readiness_catalogue(sector):
    """Return the stable, server-owned checklist for an operator sector."""
    return [
        {"key": key, "label": label, "group": group, "scope": scope, "methods": list(methods)}
        for key, label, group, scope, methods in READINESS_CATEGORIES[sector]
    ]


def assign_facility_ids(application, data):
    """Issue stable IDs for facility rows and preserve IDs during edits."""
    payload = dict(data)
    old_step = application.steps.get("4", {})
    old_rows = old_step.get("facilities", []) if isinstance(old_step, dict) else []
    old_by_id = {row.get("id"): row for row in old_rows if isinstance(row, dict) and row.get("id")}
    old_by_name = {row.get("name", "").strip().casefold(): row.get("id") for row in old_rows if isinstance(row, dict) and row.get("id")}
    rows = []
    used = set()
    for row in payload.get("facilities", []):
        if not isinstance(row, dict):
            rows.append(row)
            continue
        row = dict(row)
        facility_id = row.get("id")
        if facility_id:
            if facility_id not in old_by_id:
                from rest_framework import serializers
                raise serializers.ValidationError({"facilities": "Facility IDs must come from the saved step."})
        else:
            facility_id = old_by_name.get(str(row.get("name", "")).strip().casefold()) or str(uuid.uuid4())
        if facility_id in used:
            from rest_framework import serializers
            raise serializers.ValidationError({"facilities": "Facility IDs must be unique."})
        row["id"] = facility_id
        used.add(facility_id)
        rows.append(row)
    payload["facilities"] = rows
    return payload


def assign_equipment_ids(application, data):
    """Issue stable IDs for equipment rows and preserve them during edits."""
    field = "equipment" if application.sector == "processing" else "handlingEquipment"
    payload = dict(data)
    old_step = application.steps.get("5", {})
    old_rows = old_step.get(field, []) if isinstance(old_step, dict) else []
    old_ids = {row.get("id") for row in old_rows if isinstance(row, dict) and row.get("id")}
    rows, used = [], set()
    for row in payload.get(field, []):
        if not isinstance(row, dict):
            rows.append(row)
            continue
        row = dict(row)
        equipment_id = row.get("id")
        if equipment_id and equipment_id not in old_ids:
            from rest_framework import serializers
            raise serializers.ValidationError({field: "Equipment IDs must come from the saved step."})
        equipment_id = equipment_id or str(uuid.uuid4())
        if equipment_id in used:
            from rest_framework import serializers
            raise serializers.ValidationError({field: "Equipment IDs must be unique."})
        row["id"] = equipment_id
        used.add(equipment_id)
        rows.append(row)
    payload[field] = rows
    return payload


def required_readiness_categories(application):
    """Filter conditional processing requirements using declared methods."""
    categories = READINESS_CATEGORIES[application.sector]
    if application.sector != "processing":
        return categories
    services = application.steps.get("3", {})
    methods = services.get("methods", []) if isinstance(services, dict) else []
    if not isinstance(methods, list):
        methods = []
    primary = services.get("primaryMethod") if isinstance(services, dict) else None
    if isinstance(primary, str) and primary:
        methods.append(primary)
    declared = {method.strip().lower().replace(" ", "_") for method in methods if isinstance(method, str)}
    return tuple(category for category in categories if not category[4] or declared.intersection(category[4]))


def required_readiness_entries(application):
    """Expand facility-scoped checklist items once for every declared facility."""
    categories = required_readiness_categories(application)
    facilities = application.steps.get("4", {}).get("facilities", [])
    facility_ids = [row.get("id") for row in facilities if isinstance(row, dict) and row.get("id")]
    entries = []
    for category in categories:
        scope = category[3]
        if scope == "facility" and application.sector in {"processing", "warehousing"}:
            entries.extend((category[0], facility_id) for facility_id in facility_ids)
        else:
            entries.append((category[0], ""))
    return tuple(entries)


def _filled(value):
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


LIST_FIELDS = {
    "minerals", "operatingStates", "customerCategories", "destinationCountries",
    "sourcingStates", "mineralProducts", "facilities", "equipment", "readiness",
    "methods", "storageTypes", "operatingGeography", "regulatoryReadiness", "applicability", "handlingEquipment",
}
PROCESSING_METHODS = {
    "crushing", "screening", "drying", "sorting", "washing", "dewatering", "flotation",
    "gravity_separation", "beneficiation", "concentration", "magnetic_separation",
    "milling", "smelting", "refining", "baling",
}
OBJECT_FIELDS = set()
DECLARATION_FIELDS = {"authorised", "accurate", "authority", "notApproval", "secondDeclarationConfirmed"}


def validate_operator_step(application, number, data):
    """Reject malformed operator step data before it becomes application state."""
    from rest_framework import serializers

    if not isinstance(data, dict):
        raise serializers.ValidationError({"data": "Send a JSON object for this step."})
    sector = application.sector
    allowed = set(COMMON.get(number, ())) | set(SECTOR_FIELDS[sector].get(number, ()))
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise serializers.ValidationError({"data": {key: "Unknown field for this step." for key in unknown}})
    errors = {}
    for field, value in data.items():
        if field in DECLARATION_FIELDS:
            if not isinstance(value, bool):
                errors[field] = "Must be true or false."
        elif field in LIST_FIELDS:
            if not isinstance(value, list):
                errors[field] = "Must be a list."
            elif field in {"facilities", "equipment", "readiness", "regulatoryReadiness", "applicability", "handlingEquipment"} and any(not isinstance(row, dict) for row in value):
                errors[field] = "Each entry must be an object."
            elif field not in {"facilities", "equipment", "readiness", "regulatoryReadiness", "applicability", "handlingEquipment"} and any(not isinstance(item, str) for item in value):
                errors[field] = "Each entry must be text."
            if field == "methods" and sector == "processing" and isinstance(value, list) and any(method not in PROCESSING_METHODS for method in value):
                errors[field] = "Choose supported processing methods."
        elif field == "monthlyCapacityKg":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                errors[field] = "Must be a positive number of kilograms."
        elif field == "primaryMethod" and sector == "processing":
            if not isinstance(value, str) or value not in PROCESSING_METHODS:
                errors[field] = "Choose a supported processing method."
        elif field == "yearEstablished":
            if isinstance(value, bool) or not isinstance(value, int) or value < 1800:
                errors[field] = "Must be a valid year."
        elif not isinstance(value, str):
            errors[field] = "Must be text."
    if errors:
        raise serializers.ValidationError(errors)
    if number == 7:
        allowed_categories = {entry[0] for entry in READINESS_CATEGORIES[sector]}
        category_scopes = {entry[0]: entry[3] for entry in READINESS_CATEGORIES[sector]}
        facility_ids = {
            row.get("id") for row in application.steps.get("4", {}).get("facilities", [])
            if isinstance(row, dict) and row.get("id")
        }
        for index, item in enumerate(data.get("readiness", [])):
            unknown = set(item) - {"category", "ready", "status", "explanation", "facilityId", "reference", "basis"}
            if unknown:
                errors[f"readiness.{index}"] = f"Unknown fields: {', '.join(sorted(unknown))}."
            category = item.get("category")
            if not isinstance(category, str) or category not in allowed_categories:
                errors[f"readiness.{index}.category"] = "Choose a category from the server checklist."
            elif not isinstance(item.get("ready"), bool):
                errors[f"readiness.{index}.ready"] = "Must be true or false."
            if "facilityId" in item and not isinstance(item["facilityId"], str):
                errors[f"readiness.{index}.facilityId"] = "Must be a facility ID."
            facility_id = item.get("facilityId", "")
            if category in category_scopes and category_scopes[category] == "facility" and facility_id not in facility_ids:
                errors[f"readiness.{index}.facilityId"] = "Choose a facility from step 4."
            elif category in category_scopes and category_scopes[category] != "facility" and facility_id:
                errors[f"readiness.{index}.facilityId"] = "Organisation categories must not name a facility."
            if "status" in item and item["status"] not in {
                "available", "in_preparation", "not_available", "not_applicable", "ready",
            }:
                errors[f"readiness.{index}.status"] = "Choose a supported readiness status."
            if "explanation" in item and not isinstance(item["explanation"], str):
                errors[f"readiness.{index}.explanation"] = "Must be text."
        if errors:
            raise serializers.ValidationError(errors)
    if number == 6 and sector in {"export", "processing"}:
        field = "regulatoryReadiness" if sector == "export" else "applicability"
        source_categories = required_readiness_categories(application)
        expected = {item[0] for item in source_categories if sector == "export" or item[0] == "environmental_assessment" or item[4]}
        entries = data.get(field, [])
        actual = set()
        allowed_status = {"available", "in_preparation", "not_available", "not_applicable"} if sector == "export" else {"applicable", "not_applicable"}
        for index, item in enumerate(entries):
            unknown = set(item) - {"category", "status", "explanation"}
            if unknown:
                errors[f"{field}.{index}"] = f"Unknown fields: {', '.join(sorted(unknown))}."
            category = item.get("category")
            status = item.get("status")
            if category not in expected:
                errors[f"{field}.{index}.category"] = "Choose a category from the server checklist."
            elif category in actual:
                errors[f"{field}.{index}.category"] = "Each category may appear once."
            actual.add(category)
            if status not in allowed_status:
                errors[f"{field}.{index}.status"] = "Choose a supported status."
            if status == "not_applicable" and not _filled(item.get("explanation")):
                errors[f"{field}.{index}.explanation"] = "Explain why this requirement does not apply."
        if actual != expected:
            errors[field] = "Include each required category from the server checklist."
    if number == 6 and sector == "warehousing":
        facility_types = {row.get("facilityType") for row in application.steps.get("4", {}).get("facilities", []) if isinstance(row, dict)}
        storage_types = application.steps.get("3", {}).get("storageTypes", [])
        if facility_types.intersection({"bonded_warehouse", "bonded"}) and not _filled(data.get("bondedAuthorisationBasis")):
            errors["bondedAuthorisationBasis"] = "Provide the customs authorisation basis for bonded facilities."
        if "collateral_controlled" in storage_types and not _filled(data.get("collateralControlArrangements")):
            errors["collateralControlArrangements"] = "Describe the collateral control arrangements."
    if errors:
        raise serializers.ValidationError(errors)
    if number == 4 and "facilities" in data:
        facility_errors = {}
        for index, facility in enumerate(data["facilities"]):
            if not isinstance(facility, dict):
                continue
            prefix = f"facilities.{index}"
            unknown = set(facility) - {"id", "name", "address", "state", "lga", "capacity", "capacityUnit", "facilityType", "storageCondition", "minerals", "methods"}
            if unknown:
                facility_errors[prefix] = f"Unknown fields: {', '.join(sorted(unknown))}."
            for field in ("name", "address", "state", "lga"):
                if not isinstance(facility.get(field), str) or not facility[field].strip():
                    facility_errors[f"{prefix}.{field}"] = "This field is required and must be text."
            capacity = facility.get("capacity")
            if isinstance(capacity, bool) or not isinstance(capacity, (int, float)) or capacity <= 0:
                facility_errors[f"{prefix}.capacity"] = "Must be a positive number."
            unit = facility.get("capacityUnit")
            valid_units = {"tonnes", "sqm", "pallets"} if sector == "warehousing" else {"tonnes", "kg"}
            if unit not in valid_units:
                facility_errors[f"{prefix}.capacityUnit"] = "Choose a supported capacity unit."
            for field in ("facilityType", "storageCondition"):
                if not isinstance(facility.get(field), str) or not facility[field].strip():
                    facility_errors[f"{prefix}.{field}"] = "This field is required and must be text."
            if facility.get("storageCondition") not in {"ambient", "cold_chain", "hazmat"}:
                facility_errors[f"{prefix}.storageCondition"] = "Choose a supported storage condition."
            for field in ("minerals", "methods"):
                if field in facility and (not isinstance(facility[field], list) or any(not isinstance(item, str) for item in facility[field])):
                    facility_errors[f"{prefix}.{field}"] = "Must be a list of text values."
            if sector == "processing" and any(method not in PROCESSING_METHODS for method in facility.get("methods", [])):
                facility_errors[f"{prefix}.methods"] = "Choose supported processing methods."
            if sector == "warehousing":
                if facility.get("facilityType") not in {"covered_warehouse", "open_mineral_yard", "bonded_warehouse", "container_terminal", "processing_linked_storage", "ambient", "cold_chain", "bonded", "hazmat", "yard"}:
                    facility_errors[f"{prefix}.facilityType"] = "Choose a supported facility type."
                if facility.get("storageCondition") not in {"ambient", "cold_chain", "hazmat"}:
                    facility_errors[f"{prefix}.storageCondition"] = "Choose a supported storage condition."
            if sector == "processing" and not isinstance(facility.get("methods", []), list):
                facility_errors[f"{prefix}.methods"] = "Must be a list of methods."
        if facility_errors:
            raise serializers.ValidationError(facility_errors)
    if number == 5 and sector in {"processing", "warehousing"}:
        field = "equipment" if sector == "processing" else "handlingEquipment"
        facility_ids = {row.get("id") for row in application.steps.get("4", {}).get("facilities", []) if isinstance(row, dict)}
        equipment_errors = {}
        for index, item in enumerate(data.get(field, [])):
            if not isinstance(item, dict):
                continue
            prefix = f"{field}.{index}"
            unknown = set(item) - {"id", "name", "equipmentType", "facilityId", "quantity", "manufacturer", "model", "serialNumber", "capacity", "capacityUnit"}
            if unknown:
                equipment_errors[prefix] = f"Unknown fields: {', '.join(sorted(unknown))}."
            for key in ("name", "equipmentType"):
                if not isinstance(item.get(key), str) or not item[key].strip():
                    equipment_errors[f"{prefix}.{key}"] = "This field is required and must be text."
            if item.get("facilityId") not in facility_ids:
                equipment_errors[f"{prefix}.facilityId"] = "Choose a facility from step 4."
            quantity = item.get("quantity", 1)
            if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
                equipment_errors[f"{prefix}.quantity"] = "Must be a positive whole number."
            for key in ("manufacturer", "model", "serialNumber"):
                if key in item and not isinstance(item[key], str):
                    equipment_errors[f"{prefix}.{key}"] = "Must be text."
            if "capacity" in item and (
                isinstance(item["capacity"], bool) or not isinstance(item["capacity"], (int, float)) or item["capacity"] <= 0
            ):
                equipment_errors[f"{prefix}.capacity"] = "Must be a positive number."
            if "capacityUnit" in item and item["capacityUnit"] not in {"tonnes", "kg", "sqm", "pallets"}:
                equipment_errors[f"{prefix}.capacityUnit"] = "Choose a supported capacity unit."
        if equipment_errors:
            raise serializers.ValidationError(equipment_errors)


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
        expected = set(required_readiness_entries(application))
        pairs = [
            (entry.get("category"), entry.get("facilityId", ""))
            for entry in readiness if isinstance(entry, dict) and isinstance(entry.get("category"), str)
        ]
        if len(pairs) != len(set(pairs)):
            missing.append("steps.7.readiness.duplicate_category")
        if set(pairs) != expected:
            missing.append("steps.7.readiness.categories")
        uploaded = set(application.documents.filter(is_current=True).values_list("title", "facility_id"))
        for index, entry in enumerate(readiness):
            if not isinstance(entry, dict) or not isinstance(entry.get("category"), str) or not _filled(entry.get("category")):
                missing.append(f"steps.7.readiness.{index}.category")
                continue
            pair = (entry["category"], entry.get("facilityId", ""))
            if entry.get("ready") is True and pair not in uploaded:
                missing.append(f"steps.7.readiness.{index}.file")
            if application.sector == "warehousing":
                if not _filled(entry.get("reference")):
                    missing.append(f"steps.7.readiness.{index}.reference")
                if entry.get("status") in {"pending", "to_be_confirmed", None}:
                    missing.append(f"steps.7.readiness.{index}.status")
                if entry.get("status") == "not_applicable" and not _filled(entry.get("basis")):
                    missing.append(f"steps.7.readiness.{index}.basis")
    return list(dict.fromkeys(missing))
