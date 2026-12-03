# QC fault probe report

Date: 2026-10-10. Branch: fix/deploy-wait-timeout at fa94535. Report only. No fix was made and no existing file was changed.

How it was tested. One probe file, `quality/audit_probe_faults.py`, signs each user in through the real token endpoint and calls the API with the bearer token. It ran on the throwaway in memory SQLite database that the Django test runner creates and destroys. Staging and production were not touched. The only outside calls were a public DNS lookup and two public health checks. The full record of all 90 requests is in `QC_FAULT_PROBE_TRANSCRIPT.txt`.

To run it again:

```bash
DATABASE_URL= DB_ENGINE=sqlite ENVIRONMENT=ci SECRET_KEY=ci-only-not-a-real-key-ci-only-not-a-real-key-0123456789 .venv/bin/python manage.py test quality.audit_probe_faults -v 1
```

The file name does not start with "test", so the normal test run and CI ignore it. The 434 existing tests are untouched.

What could not be checked. The AWS command line session on this machine has expired, so nothing in the AWS account was read. Every backup setting in Part C is what the setup guide says should exist, not what was seen. The commands to confirm each one are given.

## Part A. Faults

All paths below start with `/api/v1/quality`. `{id}` is the id of the record made by user A.

### Fault 1. One organisation can read or change another organisation's records

| Check | Verdict | Request that proved it | Result | Code |
|---|---|---|---|---|
| Other mining company reads A's sample | NOT CONFIRMED | `GET /samples/{id}/` as b.owner@mine-b.test | 404, and the list returns 0 | quality/views.py:373 |
| Other mining company edits A's sample | CONFIRMED | `POST /samples/{id}/custody/` body `{"action": "Tampered by other mine"}` as b.owner@mine-b.test | 200. Sample moved from registered to in_transit, custody entry signed by user B | quality/views.py:371, 420 |
| Other mining company changes status directly | NOT CONFIRMED | `PATCH /samples/{id}/` body `{"status": "rejected"}` as user B | 403 (miners may not set status) | quality/views.py:414 |
| Anyone deletes a sample through the API | NOT CONFIRMED | `DELETE /samples/{id}/` as user B and as A's colleague | 405. `PUT` is also 405 | quality/views.py:360 |
| A laboratory that was never given the sample takes it over | CONFIRMED | `POST /samples/{id}/test-request/` body `{"methods": ["XRF"], "priority": "standard"}` as lab2@lab-two.test | 200. The sample is now assigned to Lab Two | quality/views.py:465 to 468 |
| That laboratory then reads it | CONFIRMED | `GET /samples/{id}/` as lab2 (404 before the step above) | 200, shows the miner's name | quality/views.py:379 |
| That laboratory enters results, reviews its own work and rejects the sample | CONFIRMED | `PATCH /samples/{id}/results/{rid}/` `{"value": "99"}`, then `POST /samples/{id}/review/` `{"verdict": "pass"}`, then `PATCH /samples/{id}/` `{"status": "rejected"}` | 200, 200, 200 | quality/views.py:476, 498, 408 |
| Same organisation, different role | CONFIRMED | `GET /samples/{id}/` and `POST /samples/{id}/custody/` as a.member@mine-a.test (role member, A is owner) | 200 and 200. The membership role is never looked at | quality/services.py:40 to 61 |
| User with no organisation reads quality data | CONFIRMED | `GET /dashboard/` as nobody@no-org.test | 200 with platform wide totals and the 10 newest applications in full, including each organisation's details | quality/views.py:95 to 109 |
| Any signed in user reads every nonconformity | CONFIRMED | `GET /non-conformities/{id}/` as b.owner@mine-b.test | 200 with title, who it is against, and detail | quality/views.py:602 to 609 |
| Unrelated laboratory adds a corrective action to someone else's nonconformity | CONFIRMED | `POST /non-conformities/{id}/capa/` as lab2 | 201 | quality/views.py:627 to 630 |
| Laboratory acts on another laboratory's accreditation application | CONFIRMED | `POST /applications/{id}/assign/` as lab2 on Lab One's application | 200. Lab Two is now the assigned reviewer and the status is in_review | quality/views.py:129, 245 |
| Laboratory replaces another laboratory's document | CONFIRMED | `POST /applications/{id}/documents/doc-1/upload/` as lab2 | 201. A verified document was replaced and set back to pending | quality/views.py:174 to 197 |
| Laboratory files an application in another organisation's name | CONFIRMED | `POST /applications/` body `{"organisation_id": "<Lab One id>"}` as lab2 | 201. The id from the client is trusted | quality/views.py:142 to 145 |

Root cause. `get_queryset` filters by organisation only for read requests. For every write request it returns all records (quality/views.py:129 to 130 and 371 to 372), and each action then checks only the broad role (miner, partner, operator), never who owns the record. Nonconformities and the dashboard have no filter at all.

Summary for Fault 1: CONFIRMED for edit. Direct read is blocked, but there are three working ways round it (take over the sample, the dashboard, nonconformities). Delete through the API is NOT CONFIRMED.

### Fault 2. A certificate can be issued when results fail or are missing

In every case the miner registered the sample, the laboratory requested the test, and a Beldium operator called `POST /samples/{id}/certificate/`.

| Case | Verdict | Request that proved it | Result |
|---|---|---|---|
| FAIL result on file (Fe 40 against a limit of at least 60, stored verdict "fail") | CONFIRMED | Lab: `POST /samples/{id}/review/` `{"verdict": "pass"}` gives 200. Operator: `POST /samples/{id}/certificate/` | 201, certificate active. The public link `GET /certificates/verify/{hash}/` returns 200 and shows it as active |
| BORDERLINE | CONFIRMED, and the state does not exist | `POST /samples/{id}/review/` `{"verdict": "borderline"}` and `{"verdict": "hold"}` both give 400. `{"verdict": "conditional"}` gives 200, then the certificate request | 201. There is no BORDERLINE and no HOLD anywhere. A value exactly on the limit is stored as a plain pass |
| No result (test requested, no value ever entered, verdict "pending") | CONFIRMED | Lab: `POST /samples/{id}/review/` `{"verdict": "pass"}` gives 200. Operator: certificate request | 201 |
| No result, reviewer says "pending" | CONFIRMED | Lab: `POST /samples/{id}/review/` `{"verdict": "pending"}` gives 200. Operator: certificate request | 201 |
| Never tested at all (freshly registered) | NOT CONFIRMED | Certificate request, and a review request | 409 and 409 |
| FAIL result and the reviewer also types fail | NOT CONFIRMED | `POST /samples/{id}/review/` `{"verdict": "fail"}`, then certificate request | Sample rejected, 409 |

Root cause. The certificate step checks one thing only: that the sample status is "reviewed" (quality/views.py:524). The review step sets "reviewed" for any verdict the reviewer types except "fail" (quality/views.py:513). Nothing ever compares the reviewer's verdict with the stored results. The reviewer can be the same laboratory that entered the results (quality/services.py:75 to 78). The only safeguard is that issuing needs a Beldium staff account (quality/views.py:521).

Also seen: validity is fixed in code at 365 days, not the 90 day setting (quality/views.py:529). There is no evidence package check of any kind.

### Can audit entries or certificates be edited or deleted?

| Check | Verdict | Request that proved it | Code |
|---|---|---|---|
| Certificate edited or deleted through the API | NOT CONFIRMED | `PATCH`, `PUT`, `DELETE /certificates/{id}/` as operator all give 405 | quality/views.py:543 |
| Certificate revoked with no trace | CONFIRMED | `POST /certificates/{id}/revoke/` gives 200. No audit entry is written anywhere | quality/views.py:560 to 571 |
| Certificate edited in the admin site | CONFIRMED | `POST /admin/quality/certificate/{id}/change/` as superuser gives 302. A revoked certificate became active again, with a new issuer name and an expiry of 2099 | quality/admin.py:26 to 30 |
| Certificate deleted in the admin site | CONFIRMED | `POST /admin/quality/certificate/{id}/delete/` gives 302, row gone | quality/admin.py:26 |
| Sample audit trail, results and custody edited in the admin site | CONFIRMED | `GET /admin/quality/sample/{id}/change/` gives 200 and the form has editable audit, results and custody fields | quality/admin.py:13 to 17, quality/models.py:176 to 180 |
| Sample deleted in the admin site, taking its audit trail and certificates with it | CONFIRMED | `POST /admin/quality/sample/{id}/delete/` gives 302, row gone | quality/models.py:191 (cascade) |
| Account audit event deleted in the admin site | CONFIRMED | `POST /admin/accounts/accountauditevent/{id}/delete/` gives 302, row gone | accounts/admin.py:8 |

The quality audit trail is not a table. It is a list stored inside each sample or application row, rewritten in full on every save (quality/services.py:99, quality/views.py:416). Refused attempts are not recorded.

### Are uploaded files scanned or fingerprinted?

NOT scanned and NOT fingerprinted in quality. CONFIRMED by test: a file starting with a Windows program header, named `accreditation.pdf` and sent as `application/pdf`, was accepted with 201 (`POST /applications/{id}/documents/doc-1/upload/`). The check trusts the file type the browser claims and the file name ending (quality/serializers.py:21 to 26, quality/models.py:13). The stored record has no hash column (quality/models.py:206 to 221). No virus scanner is in requirements.txt. Only the logistics app computes a SHA 256 fingerprint (logistics/metadata.py:123).

### Where are auth tokens stored on the frontend?

In the browser's localStorage, under the key `beldium.auth.v1`, both the access token and the 7 day refresh token (beldium-new-frontend/src/lib/api/tokens.ts:13, 43, 57). The miner hub copy does the same (Beldium-Miner-Hub/src/lib/api/tokens.ts). This was found by reading the code, not by a test. Any script that runs on the page can read these tokens. Refresh tokens are rotated and old ones are blacklisted (core/settings.py:328 to 331), which limits the damage but does not remove it.

## Part B. Live use

### What is live today

`api.beldium.com` points at the AWS load balancer and answers 200. The old Render service answers 503, which matches "suspended". So production runs on AWS ECS and the Procfile is not in use.

### Read only queries for production

Open the tunnel in one Terminal window and leave it open:

```bash
bash deploy/db-tunnel.sh production 15433
```

In a second window, connect with writes switched off for the whole session:

```bash
PGOPTIONS='-c default_transaction_read_only=on' psql "$(bash deploy/db-url.sh production 15433)"
```

Then paste these. With that setting any write fails with an error, so nothing can be changed by mistake.

```sql
-- 1. Users. "looks_test" covers the seeded and example addresses.
SELECT count(*) AS all_users,
       count(*) FILTER (WHERE is_staff) AS staff,
       count(*) FILTER (WHERE email ILIKE '%.test' OR email ILIKE '%@beldium.local'
                          OR email ILIKE '%@example.%' OR email ILIKE '%+test%') AS looks_test,
       count(*) FILTER (WHERE NOT is_staff AND is_active AND email_verified_at IS NOT NULL
                          AND NOT (email ILIKE '%.test' OR email ILIKE '%@beldium.local'
                                   OR email ILIKE '%@example.%' OR email ILIKE '%+test%')) AS real_verified,
       count(*) FILTER (WHERE NOT is_staff AND last_login IS NOT NULL
                          AND NOT (email ILIKE '%.test' OR email ILIKE '%@beldium.local'
                                   OR email ILIKE '%@example.%' OR email ILIKE '%+test%')) AS real_ever_signed_in
FROM accounts_user;

-- 1b. Look at the domains yourself. Test accounts on a normal mail domain will not be caught above.
SELECT split_part(email, '@', 2) AS domain, count(*) FROM accounts_user GROUP BY 1 ORDER BY 2 DESC;

-- 1c. Seeded test logins. These share one password that is written in the repository.
SELECT email, is_staff, is_superuser, is_active, last_login FROM accounts_user WHERE email ILIKE '%@beldium.test';

-- 2. Quality records.
SELECT 'quality samples' AS record, count(*) FROM quality_sample
UNION ALL SELECT 'quality applications', count(*) FROM quality_qualityapplication
UNION ALL SELECT 'quality nonconformities', count(*) FROM quality_qualitynonconformity
UNION ALL SELECT 'quality buyer specs', count(*) FROM quality_buyerspec
UNION ALL SELECT 'mining samples', count(*) FROM mining_sample;

SELECT status, count(*) FROM quality_sample GROUP BY 1 ORDER BY 2 DESC;

-- 2b. Run on its own. This table is new and fails harmlessly if its migration is not on production yet.
SELECT count(*) AS quality_professional_applications FROM quality_qualityprofessionalapplication;

-- 3. Certificates ever issued.
SELECT status, count(*), min(issued_at) AS first_issued, max(issued_at) AS last_issued
FROM quality_certificate GROUP BY 1;
SELECT count(*) AS warehousing_certificates FROM warehousing_certificate;

-- 3b. Was any certificate issued over a result that is not a pass? (Fault 2 in real data.)
SELECT c.reference AS certificate, c.status, c.issued_at, s.reference AS sample,
       s.quality_review->>'verdict' AS reviewer_verdict,
       jsonb_array_length(s.results) AS result_rows,
       (SELECT count(*) FROM jsonb_array_elements(s.results) r WHERE r->>'verdict' <> 'pass') AS rows_not_pass
FROM quality_certificate c JOIN quality_sample s ON s.id = c.sample_id
ORDER BY c.issued_at;

-- 4. Public verify link opened.
SELECT reference, status, issued_at, scans FROM quality_certificate WHERE scans > 0 ORDER BY scans DESC;
```

Limits you should know. Certificates deleted in the admin site leave no trace, so query 3 counts what exists now, not "ever". For query 4, the system keeps only a counter (quality/views.py:685). It does not record who opened the link, so the database cannot tell a staff visitor from a member of the public. The public endpoint needs no sign in, so any count above zero means someone or something fetched it. To see when, search the web logs (this reads logs only):

```bash
aws logs start-query --log-group-name /ecs/beldium-production --start-time $(date -v-90d +%s) --end-time $(date +%s) --query-string 'fields @timestamp, @message | filter @message like "/quality/certificates/verify/" | sort @timestamp desc | limit 200'
```

Then `aws logs get-query-results --query-id <id from above>`. The visitor address in these lines may be the load balancer, not the real visitor.

### What runs on start

Your suspicion is right for the old Render setup and wrong for AWS.

**AWS, live today**

| Step | Where | What it does | Can it destroy live data? |
|---|---|---|---|
| `collectstatic` | Dockerfile:27, at image build | Gathers static files. No database | No |
| `migrate --noinput` | deploy.yml:99 to 124, entrypoint:35 to 37. One task per deploy, before the new code goes live | Applies every pending schema and data migration | Yes, if a migration drops or rewrites a column. No backup is taken first |
| `check --deploy --tag security` | entrypoint:13, every web start | Checks settings only | No |
| gunicorn, celery worker | entrypoint:14, 23 | Serve requests and jobs | No |
| celery beat, hourly `logistics.tasks.check_expiring_credentials` | entrypoint:31, core/settings.py:453 | Writes logistics expiry notices and restrictions | Changes logistics records. I did not check it for deletes |

`delete_test_users`, `bootstrap_admin` and `import_legacy_users` do not run on start on AWS. Their variables are also not in the list passed to the containers (deploy/ecs/config.json:6 to 22). They can still be run by hand as `manage <command>` (entrypoint:38 to 41). Confirm no such variable is stored (names only, no values shown):

```bash
aws ssm get-parameters-by-path --path /beldium/production/ --query 'Parameters[].Name' --output text
```

**Render, suspended. Procfile:1 runs all of this on every start**

| Command | What it does | Can it destroy live data? |
|---|---|---|
| `collectstatic`, `migrate` | As above | Migrate: yes, as above |
| `import_legacy_users` | Does nothing unless `LEGACY_DATABASE_URL` is set. Copies users from the old database, password hash and staff and superuser flags included. Skips emails that already exist | No deletes. It can bring in old admin rights |
| `delete_test_users` | Does nothing unless `DELETE_TEST_USER_EMAILS` is set. Deletes every listed user and everything that cascades from them, on every start for as long as the variable stays set (delete_test_users.py:26 to 50) | YES. A real address in that list is gone for good |
| `bootstrap_admin` | Does nothing unless `ADMIN_EMAIL` and `ADMIN_BOOTSTRAP_SECRET` are set. Makes that account a superuser and resets its password on every start (bootstrap_admin.py:27 to 35) | No deletes. If the address belongs to a real user, their account is taken over |

If the Render service is ever resumed, all of this runs again against the Render database.

**Other commands that must never be run on live**

| Command | Risk |
|---|---|
| `purge_demo_data --yes` | Deletes every organisation whose name starts with "Beldium " and everything under it (purge_demo_data.py:20). A real company with that name start would be wiped. Dry run without `--yes` |
| `dedupe_organisations --apply` | Deletes organisation rows it judges to be duplicates. Dry run without `--apply` |
| `seed_test_accounts` | Creates `@beldium.test` logins that share one password written in the repository, including a staff quality operator who can issue certificates (seed_test_accounts.py:36, 140). Query 1c shows whether they exist on production |
| `seed_quality`, `seed_mining`, `seed_processing`, `seed_marketplace`, `seed_logistics`, `seed_ecosystem` | Add demo companies and records that mix with real ones |
| `copy_media_to_s3`, `monitor_logistics` | Copy files without overwriting; run the hourly logistics check by hand. Low risk |

## Part C. Backup and restore

### What is known

| Item | Finding | Source | Seen live? |
|---|---|---|---|
| Hosting | AWS RDS PostgreSQL, instance name `beldium-production`, region us-east-1, reached only from inside the private network | deploy/db-tunnel.sh:33, docs/aws-deployment.md:198 | DNS confirms AWS. Instance not seen |
| Automated backups | The guide says to create production with 14 days of retention, a standby copy in a second zone, and deletion protection. Staging with 7 days | docs/aws-deployment.md:207, 223 | NO |
| Encryption | Guide says on | docs/aws-deployment.md:202 | NO |
| Uploaded files | S3 bucket. The status script expects versioning to be on | deploy/aws-status.sh:107 | NO |
| Old Render databases | Kept as a fallback for 1 to 2 weeks after cutover, then to be deleted | docs/CUTOVER.md:213, 236 | NO |
| Restore ever tested from an RDS backup | No record anywhere in the repository. The only restores on record are loading the Render dumps | docs/CUTOVER.md:124 | |

So the honest answer to "are backups on and for how long" is: the guide says 14 days, and I could not confirm it. Run `aws login`, then these three read only commands:

```bash
aws rds describe-db-instances --region us-east-1 --db-instance-identifier beldium-production --query 'DBInstances[0].{RetentionDays:BackupRetentionPeriod,BackupWindow:PreferredBackupWindow,LatestRestorable:LatestRestorableTime,MultiAZ:MultiAZ,DeletionProtection:DeletionProtection,Encrypted:StorageEncrypted,Class:DBInstanceClass,SubnetGroup:DBSubnetGroup.DBSubnetGroupName,SecurityGroups:VpcSecurityGroups[].VpcSecurityGroupId}'
```

```bash
aws rds describe-db-snapshots --region us-east-1 --db-instance-identifier beldium-production --query 'DBSnapshots[].[DBSnapshotIdentifier,SnapshotType,SnapshotCreateTime,Status]' --output table
```

```bash
aws s3api get-bucket-versioning --bucket "$(aws ssm get-parameter --region us-east-1 --name /beldium/production/AWS_STORAGE_BUCKET_NAME --query Parameter.Value --output text)"
```

`RetentionDays` of 0 means automated backups are off. `LatestRestorable` should be within the last few minutes.

### Test restore into a separate instance

This makes a new database from the backups. It reads the backups only and never writes to production. Not run by me.

1. Read the settings with the first command above. Note `SubnetGroup` and the first of `SecurityGroups`.

2. Restore to a new instance with its own name:

```bash
aws rds restore-db-instance-to-point-in-time --region us-east-1 --source-db-instance-identifier beldium-production --target-db-instance-identifier beldium-restore-test --use-latest-restorable-time --db-instance-class db.t4g.small --db-subnet-group-name <SubnetGroup> --vpc-security-group-ids <SecurityGroup> --no-publicly-accessible --no-multi-az --no-deletion-protection --tags Key=purpose,Value=restore-test
```

3. Wait until it is ready (10 to 30 minutes), and time it. That time is your real recovery time:

```bash
time aws rds wait db-instance-available --region us-east-1 --db-instance-identifier beldium-restore-test
```

4. Open a tunnel to the restored copy on its own port, 15440. This is `deploy/db-tunnel.sh` with the host swapped, because that script only knows the main instance:

```bash
TASK=$(aws ecs list-tasks --region us-east-1 --cluster beldium-production --service-name beldium-production-worker --desired-status RUNNING --query 'taskArns[0]' --output text); RUNTIME=$(aws ecs describe-tasks --region us-east-1 --cluster beldium-production --tasks "$TASK" --query 'tasks[0].containers[?name==`Main`].runtimeId | [0]' --output text); HOST=$(aws rds describe-db-instances --region us-east-1 --db-instance-identifier beldium-restore-test --query 'DBInstances[0].Endpoint.Address' --output text); aws ssm start-session --region us-east-1 --target "ecs:beldium-production_${TASK##*/}_${RUNTIME}" --document-name AWS-StartPortForwardingSessionToRemoteHost --parameters "{\"host\":[\"$HOST\"],\"portNumber\":[\"5432\"],\"localPortNumber\":[\"15440\"]}"
```

5. In a second window, connect to the copy. A restored copy keeps the same user and password, so the production URL works through port 15440. Port 15440 reaches the copy only. Do not use 15433 here:

```bash
PGOPTIONS='-c default_transaction_read_only=on' psql "$(bash deploy/db-url.sh production 15440)"
```

6. Run the Part B queries on the copy and compare the counts with production. Also run `SELECT max(created_at) FROM accounts_user;` to see how recent the restored data is. Matching counts and a recent timestamp mean the restore works.

7. Delete the copy so it stops costing money:

```bash
aws rds delete-db-instance --region us-east-1 --db-instance-identifier beldium-restore-test --skip-final-snapshot --delete-automated-backups
```

Check the name in step 7 twice before running it. Production should refuse deletion anyway if deletion protection is on, which step 1 tells you.

## Part D. Summary for Mr Imala Ikechukwu

**Subject: Quality and Control system check, 10 October 2026**

We tested the present quality system on a private copy with made up companies. No real data was touched. This is what we found.

**What is confirmed**

1. A certificate can be issued for a sample that failed. The system stores the laboratory's numbers and correctly marks them as failed. But when it is time to issue, it only asks whether a reviewer said "reviewed". It never looks back at the numbers. In our test a sample that failed its iron test received an active certificate, and the public checking page showed that certificate as genuine. The same happened for a sample with no test numbers at all.

2. There is no BORDERLINE and no HOLD in the present system. A result exactly on the limit is treated as a normal pass.

3. One company can interfere with another company's sample. A second mining company added a handover entry to a sample it did not own. A laboratory that was never given the sample assigned the sample to itself, entered results, approved its own work and then rejected the sample.

4. Any person with a login, even one who belongs to no company, can see the list of quality problems raised against others and the details of recent laboratory applications.

5. Records that should be permanent can be changed. A person with full administrator rights can edit a certificate, bring a cancelled certificate back to life, change its expiry date, delete it, and edit or delete the history of a sample. Cancelling a certificate leaves no record of who did it.

6. Uploaded files are not checked for viruses and are not fingerprinted, so we cannot prove later that a file is the same one that was first uploaded.

**What works**

Nobody can delete a sample or certificate from the normal screens. One company cannot open another company's sample directly. Only Beldium staff can press the button that issues a certificate. A sample that was never sent for testing cannot be certified.

**How risky this is today**

High if any certificate from the present system is being relied on by a buyer. Changing a record or issuing a certificate needs a person who already holds a company or staff login to act wrongly or carelessly. The system would not stop that person, and in most cases would not record it. Reading is wider: anyone can register an account, and any account can see the items in point 4. In its present form the system cannot support a Beldium verification certificate.

**Whether real users or certificates exist**

We do not know yet. The live system is running on Amazon. We were not signed in to it, so we did not look. Emmanuel has a short list of safe, look only questions to run on the live system. They will tell us how many real users there are, how many certificates have ever been issued, whether any of them was issued over a failed or missing result, and whether any public checking link has been opened. We also could not yet confirm that daily backups are switched on. The setup notes say they are kept for 14 days. This needs one look to confirm.

**What I recommend this week**

1. Run the look only questions on the live system and report the numbers to you.
2. If any certificate exists, treat every one as "legacy, not verified", as already agreed, and do not issue any more from the present system until the pass rule is enforced by the system itself.
3. Confirm backups are on, and carry out one practice recovery into a separate copy to prove we can get the data back.
4. Remove the ability to edit or delete certificates and sample history from the administrator screens.
5. Close the gap that lets one company act on another company's records.
6. Remove the old start up instructions left over from the previous hosting company. They include steps that delete users and reset the administrator password, and they would run again if that old service were ever switched back on.

Items 4 to 6 are small pieces of work. The larger rules (BORDERLINE to HOLD, the 12 item evidence package, 90 day validity) are part of the pilot build and are not quick fixes.
