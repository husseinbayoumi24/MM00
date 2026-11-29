# MOTABAA phase 1.3: status (honest)

Base: phase1_2 (rotating 30 s code). The doctor-code way is still the primary way. Production DB: never touched (tests ran only on temporary local databases).

## Built and tested (backend)
| Item | State | Evidence |
|---|---|---|
| Migration 007 (+ rollback 007_down.sql, DEMO v7) | VERIFIED WORKING | up/down/up ladder test on PostgreSQL 16 and SQLite |
| Attendance evidence: method, accuracy_m, distance_m (numbers only, no coordinates) | VERIFIED WORKING | tests |
| Cancel lecture (already existed) + faculty admin page "Cancel lectures" | backend VERIFIED, page NOT TESTED | |
| Registered courses (enroll, bulk from roster, cancel with history, faculty isolation) | backend VERIFIED, page NOT TESTED | tests/test_phase13_manual_enrollment.py |
| Exceptional manual attendance + doctor PIN (bcrypt, 5 tries lock, rate limit, left_early never changed, double approval no-op) | backend VERIFIED, pages NOT TESTED | same file |
| QR fallback (per-student single-use challenge, 30 s token, same GPS rules, camera photo decoded on the server) | backend VERIFIED incl. real image round trip, pages and real camera NOT TESTED | tests/test_phase13_qr.py |
| Excel archive: outbox, worker, Attendance.xlsx / Absence.xlsx, idempotent rebuild, retries, formula-injection escape, download permission + IDOR | backend VERIFIED, page NOT TESTED | tests/test_phase13_archive.py |
| Course with attendance cannot be deleted (DB trigger) | VERIFIED WORKING | test |
| Disabled accounts (users.disabled_at) refused at login/session/actor | backend VERIFIED, NO screen yet | test |

Test totals: DEMO (SQLite) 278 passed, 36 skipped. PRODUCTION on a local PostgreSQL 16 (fake citext, empty mowner role): 312 passed, 2 skipped. test_ui.py: the same 12 failures as the original zip (Streamlit 1.65 here vs 1.67 pinned); new pages were only compiled, never rendered.

## Fixed on the way (real bugs)
- notifications.read_at could be earlier than created_at by one second (check constraint violation): fixed.
- enrollment cancel had the same rounding problem: fixed. Archive claim tolerates the database clock rounding.

## NOT DONE yet
- Phase G: edit/archive screens for courses, halls, staff, students, timetable slots; audit with old/new values. Only the database columns (archived_at, disabled_at) exist.
- Phase G UI redesign (RTL/dark/mobile polish), docker-compose worker service + shared volume, user guides, device checklist update, anomaly flags (step 4), time window + headcount (step 2).
- Phase H full regression on real devices, HTTPS camera test.

## New dependencies (requirements.txt): qrcode==8.2, opencv-python-headless==5.1.0.95 (tested here only on Linux / Python 3.10).
Run the Excel worker: DEMO starts it automatically as a thread. Production: python scripts/export_worker.py (set MOTABAA_ARCHIVE_DIR to a volume outside the code folder).
Rollback of the schema: database/rollback/007_down.sql (destroys the data of the new tables).

## Update (Phase G chunk)
| Item | Status |
|---|---|
| update_course with old/new values in audit; archive/restore course and hall; disable/enable user (not self, not admin, faculty isolation); archived items hidden from lists; enrolling in archived course refused | VERIFIED WORKING (4 new tests, SQLite + PostgreSQL 16) |
| Screen "Edit & archive" (courses, halls, staff) | NOT TESTED (compiles only, never rendered) |
| docker-compose: worker service + shared `archive` volume (YAML parses) | NOT TESTED (no Docker here; folder permission inside container unchecked) |
| User guides (Arabic) + device checklist additions | WRITTEN, content not field-tested |
| Edit screens for students, timetable slots, hall rename/create-edit | NOT DONE |
| UI redesign (RTL/dark/mobile polish) | NOT DONE |
| Step 2 (time window + headcount), step 4 (anomaly flags) | NOT DONE |
| ~100 m location bucket + 30-day retention (D2) | NOT DONE |
Tests: SQLite 282 passed / 36 skipped; PostgreSQL 16 316 passed / 2 skipped; test_ui.py still has the same 12 failures from Streamlit 1.65 vs pinned 1.67.
