# MOTABAA — Runbook (Phase 3 stabilization)

Everything below was verified in the test environment described in `PHASE3_REPORT.md`. Items marked **OWNER DECISION** are
provisional defaults that the university must confirm (they are NOT final policy).

## 1. Environments (never mix them)
| | Demo | Production |
|---|---|---|
| Database | SQLite file `demo_data/motabaa_demo.db` | PostgreSQL (`MOTABAA_DATABASE_URL`) |
| Schema | created/upgraded automatically at start (`dbdriver.prepare()`, ladder `DEMO_MIGRATIONS`) | `python scripts/migrate.py` (owner role) |
| Guard | refuses to start if a PostgreSQL variable is set | refuses to start on a database whose schema version differs |

## 2. GPS policy (environment variables, prefix `MOTABAA_`)
| Variable | Default | Meaning | Status |
|---|---|---|---|
| `MAX_ACCURACY_M` | 100 | reject readings with reported accuracy worse than this (m) | unchanged from the original; **OWNER DECISION** after field tests |
| `GPS_MAX_AGE_S` | 60 | reject readings older than this (0 = off). Age is measured on the phone's own clock | provisional, **OWNER DECISION** |
| `GPS_AGE_TOLERANCE_S` | 5 | a reading may look this many seconds "from the future" | provisional |
| `GPS_TIMEOUT_S` | 20 | stop waiting for the phone's location | provisional, **OWNER DECISION** |
| `GPS_HIGH_ACCURACY` | 1 | ask for a high-accuracy reading | provisional |
The server ALWAYS rejects a reading whose accuracy is missing/invalid or whose coordinates are impossible. Browser GPS is a claim made
by the phone: it can be spoofed (mock-location apps, modified browsers) and is not proof of physical presence.

## 3. What is stored about attendance attempts (privacy)
* `attendance`: student, session, Present/Absent, time, note (`left_early`). **No coordinates, accuracy or distance anywhere.**
* `audit_log`: successful attendance (`attendance_ok`) and a throttled record of security-relevant refusals
  (`attendance_rejected`, reason only: bad_code, locked, outside, weak_gps, bad_position, stale_location, not_enrolled).
  Never the typed code, passwords, tokens or positions. One row per student+session+reason per 10 minutes.
* The sentence shown to students ("your coordinates are not saved") therefore remains true. If the university later wants to store
  derived values (distance/accuracy), that needs a decision and a change of that sentence first.
* Retention: `MOTABAA_AUDIT_RETENTION_DAYS` (default 0 = keep forever; **OWNER DECISION**). Only the retention job may delete
  audit rows; the database itself refuses UPDATE/DELETE otherwise (migration 002 / demo ladder v2).

## 4. Database operations (PostgreSQL)
1. **Roles:** run `database/roles.sql` as the OWNER to create `motabaa_app` (DML only). Run the application with that role's URL;
   keep the owner URL for migrations and backups only.
2. **Migrate:** `MOTABAA_DATABASE_URL=<owner url> python scripts/migrate.py` (takes an advisory lock; each migration is one transaction).
3. **Rollback:** the application refuses to start if the database version differs from its `SCHEMA_VERSION`. To go back to older code run
   `database/rollback/NNN_down.sql` first (or restore the pre-upgrade backup).
4. **Backup:** `MOTABAA_BACKUP_DIR=/var/backups/motabaa scripts/backup_postgres.sh` (refuses a directory inside the project; verifies the
   archive; writes a `.sha256`). Copy the files to ANOTHER machine.
5. **Prove the backup works** (do this periodically, and before every migration):
   create an EMPTY database called e.g. `motabaa_restore_test`, then
   `MOTABAA_DATABASE_URL=… MOTABAA_RESTORE_TEST_URL=…/motabaa_restore_test scripts/restore_check.sh` → must print `RESTORE OK`.
6. A real restore: `pg_restore --clean --if-exists --no-owner -d "$MOTABAA_DATABASE_URL" <dump>` and then re-apply `database/roles.sql`.

## 5. Tests
* Demo (SQLite): `cd MOTABAA_DEMO && python -m pytest -q`
* Production (PostgreSQL): create an EMPTY database whose name contains `test` (e.g. `motabaa_test`), owned by a normal (non-superuser) role,
  then `MOTABAA_TEST_DATABASE_URL=postgresql://user:pw@host/motabaa_test python -m pytest -q`.
  The suite wipes that database, so it REFUSES to run unless: the name contains `test`, it is not the application's own URL, the live
  database name matches, and the database is empty (or carries the marker created by an earlier run).
* Not covered by any automated test: real phones/browsers (see `DEVICE_TEST_CHECKLIST.md`), load above the measured sizes, a stolen session token.

## 6. Release checklist
- [ ] `pip-audit -r requirements.txt` clean · [ ] both suites green · [ ] backup taken, `restore_check.sh` printed RESTORE OK
- [ ] migration applied to a COPY first · [ ] app runs with the `motabaa_app` role · [ ] HTTPS in front (geolocation needs it)
- [ ] `DEVICE_TEST_CHECKLIST.md` completed on at least: Android Chrome, iPhone Safari, one Windows browser
- [ ] OWNER DECISIONS in section 2 and the retention value confirmed
