#!/usr/bin/env bash
# Walk one batch S01 to S10 against a local server. Needs jq.
set -u
API=${API:-http://localhost:8000/api/v1}
PW='Pilot-Test-2026!'
login() { curl -s -X POST "$API/auth/token/" -H 'Origin: http://localhost:8080' -H 'Content-Type: application/json' \
  -d "{\"email\":\"t01.$1@beldium.local\",\"password\":\"$PW\"}" | jq -r .access; }
call() { local who=$1 method=$2 path=$3; shift 3; curl -s -X "$method" "$API/quality/$path" -H "Authorization: Bearer ${TOKEN[$who]}" "$@"; }
json() { local who=$1 path=$2 body=$3; call "$who" POST "$path" -H 'Content-Type: application/json' -d "$body"; }
now() { date -u +%Y-%m-%dT%H:%M:%SZ; }
declare -A TOKEN
for who in qc qc2 approver supplier inspector sampler driver lab buyer; do TOKEN[$who]=$(login $who); done
SITE_LAT=9.896527; SITE_LNG=8.858331
SEAL="TEST-GS-$(date +%s)"
# Ids printed by seed_t01_demo, read back here so the script needs no copying.
ids=$(cd "${REPO:-.}" && python manage.py seed_t01_demo 2>/dev/null | grep '_id=')
eval "$ids"

step() { echo; echo "== $1"; }
show() { jq -c '{stage, on_hold, my_actions, error: .error.code, message}'; }

step "S01 supplier declares the batch"
B=$(json supplier batches/ "{\"mine_site_id\":\"$mine_site_id\",\"mineral_code\":\"SN\",\"declared_quantity_kg\":\"1000\",\"declared_grade\":\"65% Sn\",\"buyer_spec_id\":\"$buyer_spec_id\"}")
echo "$B" | jq -c '{reference, stage}'; BATCH=$(echo "$B" | jq -r .id)

step "Wrong role: the laboratory tries to declare (expect permission_denied)"
json lab batches/ "{\"mine_site_id\":\"$mine_site_id\",\"mineral_code\":\"SN\",\"declared_quantity_kg\":\"1\",\"buyer_spec_id\":\"$buyer_spec_id\"}" | show

step "Q&C assigns the inspector"
json qc batches/$BATCH/assign/ "{\"kind\":\"site_inspection\",\"organisation_id\":\"$inspector_org_id\"}" | show
step "Inspector screen (my_actions)"; call inspector GET batches/$BATCH/ | show
step "S02 inspector reports from the site"
json inspector batches/$BATCH/site-inspection/ "{\"latitude\":\"$SITE_LAT\",\"longitude\":\"$SITE_LNG\",\"device_time\":\"$(now)\",\"site_matches_declaration\":true}" | show

step "S03 Q&C assigns the sampler and the laboratory"
json qc batches/$BATCH/assign/ "{\"kind\":\"sampling\",\"organisation_id\":\"$sampler_org_id\"}" | show
json qc batches/$BATCH/test-request/ "{\"laboratory_id\":\"$lab_org_id\"}" | show

step "S04 sampler records the sample 650 m from the site (expect a HOLD, stage stays S03)"
json sampler batches/$BATCH/sampling-record/ "{\"latitude\":\"9.902366\",\"longitude\":\"$SITE_LNG\",\"device_time\":\"$(now)\",\"seal_number\":\"$SEAL\",\"sample_mass_kg\":\"2.5\",\"no_conflict_of_interest\":true}" | show
HOLD=$(call qc GET batches/$BATCH/ | jq -r '.holds[0].id')
step "Q&C releases the HOLD (batch moves to S04)"
json qc batches/$BATCH/holds/$HOLD/release/ '{"reason":"Walkthrough: second pit is on the licence"}' | show

step "S05 sampler hands to logistics, driver confirms"
json sampler batches/$BATCH/handover/ "{\"to_organisation_id\":\"$logistics_org_id\",\"latitude\":\"$SITE_LAT\",\"longitude\":\"$SITE_LNG\",\"device_time\":\"$(now)\",\"seal_number\":\"$SEAL\",\"seal_intact\":true}" | show
json driver batches/$BATCH/confirm-handover/ "{\"latitude\":\"$SITE_LAT\",\"longitude\":\"$SITE_LNG\",\"device_time\":\"$(now)\",\"seal_number\":\"$SEAL\",\"seal_intact\":true}" | show
step "Driver hands to the laboratory, laboratory confirms"
json driver batches/$BATCH/handover/ "{\"to_organisation_id\":\"$lab_org_id\",\"latitude\":\"$SITE_LAT\",\"longitude\":\"$SITE_LNG\",\"device_time\":\"$(now)\",\"seal_number\":\"$SEAL\",\"seal_intact\":true}" | show
json lab batches/$BATCH/confirm-handover/ "{\"latitude\":\"$SITE_LAT\",\"longitude\":\"$SITE_LNG\",\"device_time\":\"$(now)\",\"seal_number\":\"$SEAL\",\"seal_intact\":true}" | show

step "S06 laboratory receipt"
json lab batches/$BATCH/lab-receipt/ "{\"seal_number\":\"$SEAL\",\"seal_intact\":true}" | show
step "Laboratory view: supplier and buyer names hidden"
call lab GET batches/$BATCH/ | jq -c '{names_hidden, has_declaration: has("declaration"), custody_from: [.custody.transfers[].from]}'

step "S07 laboratory uploads the assay report"
REPORT=$(mktemp); printf "%%PDF-1.4 walkthrough report" > "$REPORT"
call lab POST batches/$BATCH/assay-report/ -F "file=@$REPORT;type=application/pdf" -F "seal_number=$SEAL" \
  -F 'results=[{"analyte":"Sn","value":"65","uncertainty":"0.5"},{"analyte":"As","value":"0.2","uncertainty":"0.02"}]' | show

step "Q&C tries PASS with a missing parameter (expect decision_parameters_mismatch)"
json qc batches/$BATCH/decision/ '{"parameters":[{"analyte":"Sn","outcome":"PASS"}]}' | show
step "S08 Q&C records PASS on every parameter"
json qc batches/$BATCH/decision/ '{"parameters":[{"analyte":"Sn","outcome":"PASS"},{"analyte":"As","outcome":"PASS"}]}' | show

step "Certificate before the evidence package (expect wrong_stage)"
call qc POST batches/$BATCH/certificate/ | show

step "S09 Q&C uploads 12 evidence items, a second Q&C person verifies each"
EVIDENCE=$(mktemp); printf "walkthrough evidence" > "$EVIDENCE"
for n in $(seq 1 12); do
  ITEM=$(call qc POST batches/$BATCH/evidence/ -F "item_key=Test evidence item $n" -F "file=@$EVIDENCE;type=application/pdf" \
    | jq -r ".evidence.items[] | select(.item_key==\"Test evidence item $n\") | .evidence_item_id")
  json qc2 batches/$BATCH/evidence/$ITEM/review/ '{"verified":true}' > /dev/null
done
json qc batches/$BATCH/evidence-sign-off/ '{}' | show

step "S10 Q&C issues the certificate"
C=$(call qc POST batches/$BATCH/certificate/)
echo "$C" | jq -c '{stage, certificate: .certificate | {reference, valid_until, seal_number, rule_version}}'
HASH=$(echo "$C" | jq -r .certificate.verification_hash)
step "Public check (no sign in)"
curl -s "$API/quality/certificates/verify/$HASH/" | jq -c '{verification, batch_reference, seal_number, valid_until}'
step "Stage history"
call qc GET batches/$BATCH/ | jq -c '[.stage_history[].to]'
