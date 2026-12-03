# Pre-test security sweep, December 2026

Work pack task B3 (card OR-006). Run on 3 December 2026 against `main` at d9661a6 (after PR #53). Nothing in AWS was read or changed. Dependency patches from PR #50 and #53 were already merged.

## Summary

| # | Check | Result | Fix |
|---|---|---|---|
| 1 | `manage.py check --deploy`, production settings | No findings | None needed |
| 2 | `pip-audit` on `requirements.txt` | No known vulnerabilities | None needed |
| 3 | Sign-in throttles | In place and tested | None needed |
| 4 | Secrets in git history | No real secret found; two hygiene items | `.gitignore` entry added |
| 5 | Runbook SSM command | `get-parameter` was missing `--with-decryption` | Fixed in `docs/RELEASE_1_RUNBOOK.md` section 5 |
| 6 | `QC_FAULT_PROBE_REPORT.md` | Was not committed | Committed with this report (evidence for OR-006) |

## 1. Django deployment check

Command:

```bash
ENVIRONMENT=production <production variables> python manage.py check --deploy --tag security --fail-level WARNING
```

Finding: "System check identified no issues", exit code 0. This covers Django's own checks (HSTS, SSL redirect, secure cookies, debug off, secret key strength) and the project's own checks in `common/checks.py` (placeholder secret key, per-process cache).

Control: the same command with `ENVIRONMENT=local` reports `security.W004`, `W008`, `W012`, `W016` and `beldium.W002`, so the check does fail when settings are weak.

Limits of this result:
- The production values live in SSM Parameter Store and were not read. The run used the settings shipped in `core/settings.py` and `deploy/ecs/config.json`, with placeholder values for `SECRET_KEY`, `DATABASE_URL` and the other required variables. The result proves the code enforces strict settings when `ENVIRONMENT=production`; it does not prove the real values are well chosen.
- To check the real values, run the same command inside a running production task, for example with ECS Exec: `python manage.py check --deploy --tag security --fail-level WARNING`. The entrypoint already runs `check --deploy --tag security` on every web start (`deploy/docker-entrypoint.sh`), but with `--fail-level ERROR`, so a warning is printed in the task log and does not stop the container. Consider `--fail-level WARNING` there, since the check is clean today.
- `SECOND_FACTOR_ENFORCED` is `"False"` in `deploy/ecs/config.json`. That is expected until task B4 (O6 first) and is not a check failure.

The full `check --deploy` without `--tag security` also prints 201 messages from `drf_spectacular` about API schema naming. They are documentation warnings and have no security effect.

## 2. Dependency audit

Command:

```bash
pip-audit -r requirements.txt --no-deps --disable-pip
```

(pip-audit 2.10.1.) Finding: "No known vulnerabilities found" for the 63 pinned packages.

Why `--no-deps --disable-pip`: `requirements.txt` is a full pinned list, so auditing exactly those pins is what production installs. Letting pip resolve them fresh failed on the Python version used for the sweep (no `psycopg-binary` 3.3.2 wheel), which is unrelated to security. pip-audit warns that the file is not hash-pinned; adding hashes (`pip-compile --generate-hashes`) is a possible later hardening step.

Re-run before the penetration test starts, since advisories change daily.

## 3. Sign-in throttles

Configuration (`core/settings.py`, `accounts/throttles.py`, `accounts/views.py`):

| Scope | Limit | Key | Applied to |
|---|---|---|---|
| `login` | 10 per 15 minutes | caller address + email | `VerifiedTokenObtainPairView` (sign-in) |
| `login_email` | 20 per hour | email only | same view, so a spread-out attack on one account still hits a ceiling |
| `mfa_verify` | 20 per 10 minutes | caller address | second sign-in step, plus a per-account lockout in `accounts/mfa.py` |
| `registration` | 10 per hour | caller address | sign-up |
| `token_refresh` | 120 per hour | caller address | refresh |
| `verification_issue` / `verification_attempt` | 5 and 10 per 10 minutes | caller address + email | email codes and password reset |

Tests run: `python manage.py test accounts.test_auth_hardening accounts.test_mfa`, 27 tests, all pass. They include 30 wrong passwords from one address (stopped with 429, at most 10 answered 401), 40 wrong passwords from rotating addresses against one account (at most 20 answered 401), registration with a rotating `X-Forwarded-For` header, and the second-factor lockout.

Conditions for this to hold in production:
- The counters live in the cache. Production uses Redis because `REDIS_URL` is required and becomes `CACHE_URL` when deployed. With the per-process fallback cache each of the 3 gunicorn workers would keep its own counter; the project check `beldium.W002` warns about that and did not fire.
- `NUM_PROXIES` must be exactly the number of proxies in front of the app (it is a required setting), or the address used for the throttle can be spoofed.

## 4. Secrets in git history

Scope: all 230 commits on all branches and remotes fetched on 3 December. No dedicated scanner (gitleaks, trufflehog) was installed, so this used `git log --all -p` with patterns, plus a list of file names that were ever committed.

Patterns searched in added lines: AWS access key IDs (`AKIA`, `ASIA`), private key blocks, GitHub tokens (`ghp_`, `github_pat_`), `sk-` style API keys, Slack tokens, Google API keys, database URLs with a password, `aws_secret_access_key`, `TERMII_*` and `EMAIL_HOST_PASSWORD` assignments.

Finding: no real secret.
- Database URLs with a password: all are placeholders or local-only (`beldium:beldium@localhost` in the CI test database, `merge:local-only@127.0.0.1` in the migration notes, `<DB_PASSWORD>`, `user:pass`).
- `aws_secret_access_key` appears twice as a Python argument name in migration scripts (`aws_secret_access_key=secret`), not a value.
- No private key block, no `.env` file (only `.env.example`, which holds no values), no certificate or key file. File names ever committed that matched sensitive patterns: `.env.example`, `migration/verify.sql` (a SQL script, no data).
- `core/settings.py` carries a placeholder `SECRET_KEY` default. A deployed instance refuses to start without a real one (`REQUIRED_WHEN_DEPLOYED`) and `beldium.W001` flags the placeholder, so this is intended.

Hygiene items:
- `db.sqlite3.backup` sits untracked in a developer checkout. `*.sqlite3` was ignored but this name was not, so a careless `git add .` would have committed a local database. Fix: `*.sqlite3.backup` added to `.gitignore`. Nothing was ever committed under that name.
- The seeded test logins share one password that is written in the repository (see `QC_FAULT_PROBE_REPORT.md`, Part B). The report's query 1c checks whether those accounts exist on production. That query was not run here (it needs a production database tunnel).

A scanner with a maintained rule set would be a stronger check than the patterns above. Adding gitleaks to CI is a cheap follow-up.

## 5. Runbook fix

`docs/RELEASE_1_RUNBOOK.md` section 5: the bucket name is stored as a SecureString, so `aws ssm get-parameter` without `--with-decryption` returns the encrypted value and the next command fails. Added `--with-decryption`. `deploy/db-url.sh` already had it. The other `get-parameters-by-path` calls in the guides only list names, so they do not need it.

## 6. Quality and Control fault probe

`QC_FAULT_PROBE_REPORT.md` (dated 10 October 2026, evidence for OR-006) is now committed. It is a point-in-time report: the faults in it were found on the October code and this sweep did not re-run them. `QC_FAULT_PROBE_TRANSCRIPT.txt` and `quality/audit_probe_faults.py`, which the report refers to, are not committed here.
