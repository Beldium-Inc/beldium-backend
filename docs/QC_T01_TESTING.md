# T-01 batch flow (S01 to S10): how to test it

This covers the six Quality and Control items built on branch
`claude/clever-wozniak-r2x2dm`: final access for the 12 roles, second
approval, the two certificate checks, field sampling with custody and HOLD,
and the quality decision with the certificate. Nothing here is merged or
deployed.

## What was built

| Item | Where |
|---|---|
| 1. Access for the 12 roles, shown on partner screens | Every batch endpoint checks the access grid (quality/roles.py) and the caller's organisation. `GET /api/v1/quality/batches/{id}/` returns `my_actions`, the steps this person may take now, so a partner screen shows only its own buttons. `GET /api/v1/quality/me/` still returns the grid rights per record type. |
| 2. Second approval on behalf of a company | A batch declared, or an evidence file uploaded, by Q&C on behalf of a company waits for the second approver. Queue: `GET /api/v1/quality/second-approvals/`. Decide: `POST /api/v1/quality/second-approvals/{id}/decide/`. The approver is the `second_approver_email` setting and never approves their own request. |
| 3. No certificate unless every result is a plain PASS | A PASS is refused for a value outside the spec. BORDERLINE always raises a HOLD. FAIL is final, raises an NCR and tells the supplier. The certificate is refused unless the latest decision is PASS on every parameter and every value is inside its limits. The old sample route no longer issues certificates. |
| 4. Complete evidence package, validity from settings | The 12 items are the `evidence_package_items` setting. Each must be uploaded, verified by a second Q&C person, and approved by the second approver when uploaded on behalf of a company. Sign off also compares the seal across 3 records. Validity is `certificate_validity_days` (90). |
| 5. Field sampling, custody and HOLD | Site inspection and sampling with phone GPS and time, seal format and reuse checks, two signature handovers, laboratory receipt. HOLDs: more than 500 m from the site, site inspection GPS, giver and receiver apart, phone clock gap, custody time gap, seal mismatch or broken, site mismatch, BORDERLINE, raised by hand. Only Q&C releases a HOLD. |
| 6. Quality decision and certificate | Assay report (PDF, every parameter with its uncertainty), decision per parameter, evidence sign off, certificate with the seal compared across 5 records, public check. |

All stage changes go through one function, `quality.workflow.sync`, which
checks the gate, the role and writes the stage change and audit entry in the
same transaction. Every batch record is append only in code and by database
triggers (migration 0015). Every decision stores its rule version.

## 1. Run the automated tests

From the backend folder, with Python 3.13:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

All tests (about 1020, under a minute):

```bash
python manage.py test --parallel 4
```

Only the quality app:

```bash
python manage.py test quality
```

Only the new batch flow tests:

```bash
python manage.py test quality.test_batch_flow
```

Test files for today's work:

| File | Covers |
|---|---|
| quality/test_batch_flow.py | Items 1 to 6, including wrong role and wrong owner refusals |
| quality/test_rule_versions.py | Rule version on every decision, settings history locked in the database |
| quality/test_lab_privacy.py | Laboratory privacy switch on the old sample endpoints |
| quality/test_legacy_read_only.py | Legacy rows read only |

To run the quality tests on PostgreSQL as well (production uses it), point
the `DB_*` variables at a throwaway local PostgreSQL database and run
`python manage.py test quality`.

## 2. Local setup for the walkthrough

Use only a local database. These steps create test accounts and enter made
up TEST values for every placeholder setting. The command refuses to run
unless `ENVIRONMENT` is `local`, `development` or `ci`.

If you have no `.env` yet, copy the example first (`cp .env.example .env`).
It defaults to SQLite and `ENVIRONMENT=local`.

```bash
python manage.py migrate
python manage.py seed_t01_demo --fill-placeholders
python manage.py runserver
```

The seed command prints the organisation, mine site and buyer spec ids, and
the password for every account. The accounts are:

| Account | Role |
|---|---|
| t01.qc@beldium.local | Q&C Partner |
| t01.qc2@beldium.local | Q&C Partner (second person, verifies evidence) |
| t01.approver@beldium.local | Second approver (stands in for David), CEO |
| t01.supplier@beldium.local | Supplier |
| t01.inspector@beldium.local | Inspector |
| t01.sampler@beldium.local | Sampler |
| t01.driver@beldium.local | Logistics |
| t01.lab@beldium.local | Laboratory |
| t01.buyer@beldium.local | Buyer |

Every test value is stored with the reason "LOCAL TEST VALUE, not from
Q&C". You can see them in `GET /api/v1/quality/settings/` as Q&C.

## 3. Walkthrough of the whole batch (items 5 and 6)

In a second terminal, from the backend folder, with `jq` installed:

```bash
API=http://localhost:8000/api/v1 bash docs/qc_t01_walkthrough.sh
```

It signs in as each person and takes one batch from S01 to S10. Check that
the output shows, in order:

1. The batch is declared at `S01`. The laboratory trying to declare gets `permission_denied`.
2. The inspector's screen shows `["submit_site_inspection"]` and nothing else.
3. The sample taken 650 m from the site leaves the batch at `S03` with `on_hold: true`.
4. After Q&C releases the HOLD the batch moves to `S04`.
5. Two handovers, each confirmed by the receiver, then the laboratory receipt: `S06`.
6. The laboratory view shows `names_hidden: true`, no declaration, and "Hidden from laboratory" for the giving companies.
7. The assay report moves the batch to `S07`. A decision missing a parameter is refused.
8. PASS on every parameter: `S08`. A certificate asked for now gets `wrong_stage`.
9. 12 evidence items uploaded, each verified by the second Q&C person, signed off: `S09`.
10. The certificate: `S10`, `valid_until` 90 days from now, the seal number and the rule version.
11. The public check says `valid`, with the batch reference and seal, and no supplier name.
12. Stage history lists S01 to S10.

To try the HOLD rules by hand, repeat a step from the script with changed
values (the script is plain curl):

| Try | Expect |
|---|---|
| Seal number not starting with `TEST-GS-` | `seal_format` |
| A seal already used on another batch | `seal_already_used` |
| `device_time` more than 10 minutes off | HOLD `clock_gap` |
| Receiver confirms 1 km from the giver | HOLD `custody_gps`, stage does not move |
| Receiver reads a different seal number | HOLD `seal_mismatch` |
| `seal_intact: false` | HOLD `seal_broken` |
| Inspector sets `site_matches_declaration: false` | HOLD `site_mismatch` |
| Q&C `POST batches/{id}/holds/` with a `detail` | Manual HOLD. Every next step answers `batch_on_hold` |
| A partner tries `POST batches/{id}/holds/{hold_id}/release/` | 403. Only Q&C releases |

## 4. Item by item checks

Sign in for a token (any account above):

```bash
TOKEN=$(curl -s -X POST http://localhost:8000/api/v1/auth/token/ -H 'Origin: http://localhost:8080' -H 'Content-Type: application/json' -d '{"email":"t01.qc@beldium.local","password":"Pilot-Test-2026!"}' | jq -r .access)
```

### Item 1: access for the 12 roles

1. As each account, `GET /api/v1/quality/me/`. `role_codes` and `permissions` match the grid in quality/roles.py.
2. As each account, `GET /api/v1/quality/batches/`. Q&C, CEO, TL and Admin see every batch. A supplier sees only its own. Inspector, sampler, laboratory and logistics see a batch only once their organisation is named on it. Buyer, Legal and Export agent see no batches.
3. Open one batch as each account at each stage. `my_actions` lists only the step that person can take now, and is empty for read only roles.
4. Try a step from `my_actions` of another person. Expect 403 for the wrong role and 404 for a batch outside the person's scope.

### Item 2: second approval

1. As `t01.qc`, declare for the supplier: `POST /api/v1/quality/batches/` with the usual body plus `"supplier_organisation_id": "<supplier_org_id>"`. The batch shows `on_behalf: true`, `declaration_approved: false`.
2. Assign the inspector and submit the site inspection. The batch stays at `S01`.
3. As `t01.qc`, `POST /api/v1/quality/second-approvals/{id}/decide/` with `{"decision":"approved"}`. Expect 403: Q&C is not the second approver.
4. As `t01.approver`, `GET /api/v1/quality/second-approvals/?status=pending`, then decide `approved`. Deciding again answers 409.
5. As `t01.qc`, the batch now offers `advance`. `POST batches/{id}/advance/` moves it to `S02`.
6. For evidence: at S08, upload one item with `-F on_behalf_of_id=<supplier_org_id>`. Sign off is refused until the approver approves that request.

### Item 3: plain PASS only

1. At S07, record `{"parameters":[{"analyte":"Sn","outcome":"BORDERLINE"},{"analyte":"As","outcome":"PASS"}]}`. The batch stays at S07 with a `borderline` HOLD.
2. Release the HOLD as Q&C, then record PASS on both. The new decision supersedes the old one and the batch moves to S08.
3. On a new batch, upload an assay with `Sn` value `55` (spec minimum 60) and try PASS. Expect `pass_outside_spec`.
4. On a new batch, record `FAIL` for any parameter. The stage becomes `FAILED`, an NCR appears in `GET /api/v1/quality/non-conformities/`, the supplier gets a notification, and every later step answers `batch_failed`.
5. `POST /api/v1/quality/samples/{id}/certificate/` on any old sample answers `certificate_requires_batch`.

### Item 4: evidence package and validity

1. At S08, sign off with fewer than 12 items. Expect `evidence_incomplete` with the reason per item.
2. Upload as `t01.qc` and verify as `t01.qc` too: expect `same_person`. Verify as `t01.qc2` instead.
3. Upload an item name that is not one of the 12: expect `unknown_evidence_item`.
4. As Q&C, try to set `evidence_package_items` to 11 names: expect `value_out_of_range`.
5. After the certificate, `valid_until` is 90 days after issue and `rule_version` names the rule version in force. The value is read from `certificate_validity_days` at the moment of issue, so a later change applies only to later certificates.

### Item 5 and 6

Covered by the walkthrough in section 3.

## 5. Placeholders

Each is a setting with no value. Any check that needs it refuses with
`rule_not_set` and names the setting. Q&C enters the value on Rule settings
with an effective date and the reason. Owner for all: Q&C Partner.

| Setting | What it is | Used at |
|---|---|---|
| `mineral_codes` | Mineral codes | Declaration (S01) |
| `id_sequence_rule` | Number format for batch, sample, assignment, test request and certificate | Every numbered record |
| `seal_number_prefix` | Seal prefix | Sampling record (S04) |
| `assignment_number_prefix` | Assignment prefix | Inspector and sampler assignment |
| `custody_time_gap_minutes` | Longest gap between custody events | Handover and confirmation |
| `hold_deadline_days` | HOLD deadline | Every HOLD. While it is a placeholder the HOLD is still raised, with no deadline |
| `borderline_rule` | BORDERLINE rule, one entry per test parameter | Quality decision (S08) |
| `gps_tolerance_site_verification_m` | Site inspection distance from the registered site | Site inspection (S02) |
| `gps_tolerance_custody_m` | Custody GPS tolerance | Handover confirmation |
| `device_clock_gap_seconds` | Phone clock against server clock | Site inspection, sampling, custody |
| `evidence_package_items` | The 12 evidence item names (exactly 12) | Evidence upload and sign off |
| `second_approver_email` | The second approver. David is proposed, not confirmed | Second approval |

Not settings, but still to confirm (each is a TODO in the code):

1. The 12 role names and the access grid are read from Figure 5 of the pack (quality/roles.py). The names and the restricted view fields still need checking against PRS-014.
2. The names of stages S01 to S10 are working names in the order of the record types in the access grid.
3. Which 3 records are compared at evidence sign off. Built as: sampling record, laboratory receipt, assay report.
4. What the custody GPS tolerance measures. Built as: the distance between the giver's and the receiver's phones at one handover.
5. What happens when the phone clock gap or the custody time gap is exceeded. Built as: a HOLD.
6. The severity of the NCR raised by a FAIL. Built as: major.
7. Who may act on behalf of a company. Built as: the Q&C Partner.
8. The FAIL dispute window with one retest at a second laboratory is not built at all, and no setting exists for it, as CLAUDE.md requires. Until the rule arrives a FAIL stays final.

Not built in this round: the four photos at sampling, offline use of the
field app, the e signature and QR image on the certificate, and everything
after stage 10.
