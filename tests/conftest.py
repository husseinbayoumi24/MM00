"""Test setup. The SAME tests run against both editions:
   production:  MOTABAA_TEST_DATABASE_URL=postgresql://... pytest   (the schema is re-created from database/*.sql)
   demo:        pytest                                              (a throw-away SQLite file)
WARNING (production): the test database is wiped. Use a database that exists only for tests."""
import contextlib
import os
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
import _safety  # noqa: E402
import edition  # noqa: E402

# The application's REAL database URL(s), captured before the tests override the environment (safety check 2).
_REAL_URLS = tuple(u for u in (os.environ.get("MOTABAA_DATABASE_URL"), os.environ.get("DATABASE_URL")) if u)

if edition.IS_DEMO:
    os.environ["MOTABAA_DEMO_DB"] = os.path.join(tempfile.mkdtemp(prefix="motabaa_test_"), "tests_demo.db")
    for v in ("MOTABAA_DATABASE_URL", "DATABASE_URL"):
        os.environ.pop(v, None)
else:
    url = os.environ.get("MOTABAA_TEST_DATABASE_URL")
    if not url:
        pytest.exit("Set MOTABAA_TEST_DATABASE_URL to a DISPOSABLE PostgreSQL database (it is wiped).", 2)
    try:
        _TARGET = _safety.check_url(url, _REAL_URLS)          # checks 1 + 2 (name pattern, not the real database)
    except _safety.UnsafeTestDatabase as exc:
        pytest.exit(f"SAFETY STOP: {exc}", 2)
    os.environ["MOTABAA_DATABASE_URL"] = url

os.environ.setdefault("MOTABAA_BCRYPT_ROUNDS", "10")      # fast tests
import config  # noqa: E402
import db      # noqa: E402
import dbdriver  # noqa: E402

# --- compatibility shim for the older tests (phase 1.2: rotating attendance code) ---------------------------------
# The application no longer lets a doctor TYPE a code, so the old tests that said "set the code to 4821, then mark present with
# 4821" are kept readable with this TEST-ONLY helper: set_attendance_code() opens the real rotating code, and mark_present()
# swaps a remembered alias ("4821") for the code that is really valid at that moment. Nothing here exists in the application.
# tests/test_rotating_code.py tests the real behaviour without any alias.
_ALIASES = {}


def _legacy_set_attendance_code(lecture_id, code, minutes, doctor_id):
    code = db.clean_digits(code).strip().upper()
    if not code:
        return "bad_code"
    res = db.open_attendance_code(lecture_id, minutes, doctor_id)
    if res == "ok":
        _ALIASES[(lecture_id, code)] = db._row("SELECT code_secret AS s FROM lectures WHERE lecture_id = ?", (lecture_id,))["s"]
    return res


_real_mark_present = db.mark_present


def _mark_present_with_aliases(student_code, lecture_id, code="", *args, **kw):
    key = (lecture_id, db.clean_digits(code).strip().upper())
    if key in _ALIASES:
        row = db._row("SELECT code_secret AS s FROM lectures WHERE lecture_id = ?", (lecture_id,))
        if row and row["s"] == _ALIASES[key]:                    # the alias still belongs to the CURRENT secret
            code = db._current_code(lecture_id) or code
    return _real_mark_present(student_code, lecture_id, code, *args, **kw)


db.set_attendance_code = _legacy_set_attendance_code
db.mark_present = _mark_present_with_aliases


TABLES = ["archive_files", "qr_challenges", "attendance_requests", "doctor_pins", "export_job_attempts", "export_jobs", "notifications", "course_enrollments", "attendance_attempts", "attendance", "alerts", "chat_messages", "assignments", "schedule", "course_settings",
          "lectures", "courses", "halls", "private_planner", "complaints", "password_resets", "activation_codes",
          "login_attempts", "audit_log", "users", "university_roster", "faculties", "settings"]


@pytest.fixture(scope="session", autouse=True)
def _database():
    if not edition.IS_DEMO:
        import psycopg
        with psycopg.connect(os.environ["MOTABAA_DATABASE_URL"], autocommit=True) as c:
            # check 3: the LIVE database must be the one in the URL and must be empty or carry our marker table
            live = c.execute("SELECT current_database()").fetchone()[0]
            tables = [r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname='public'").fetchall()]
            marker = c.execute("SELECT 1 FROM information_schema.tables WHERE table_schema=%s AND table_name=%s",
                               (_safety.MARKER_SCHEMA, _safety.MARKER_TABLE)).fetchone() is not None
            try:
                need_marker = _safety.check_live(live, _TARGET["dbname"], tables, marker)
            except _safety.UnsafeTestDatabase as exc:
                pytest.exit(f"SAFETY STOP: {exc}", 2)
            if need_marker:
                c.execute(f"CREATE SCHEMA IF NOT EXISTS {_safety.MARKER_SCHEMA}")
                c.execute(f"CREATE TABLE {_safety.MARKER_SCHEMA}.{_safety.MARKER_TABLE}(created_at timestamptz DEFAULT now())")
            # drop only what this role owns (works for a normal, non-superuser owner of the test database)
            for (name,) in c.execute("SELECT tablename FROM pg_tables WHERE schemaname='public' "
                                     "AND tableowner = current_user").fetchall():
                c.execute(f'DROP TABLE IF EXISTS "{name}" CASCADE')
            c.execute("DROP VIEW IF EXISTS v_attendance_matrix CASCADE")
            c.execute("DROP EXTENSION IF EXISTS citext CASCADE")
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import migrate
        assert migrate.main() == 0
    db.init_db()
    yield


@pytest.fixture(autouse=True)
def clean():
    with db.get_conn() as c:
        if edition.IS_DEMO:                                   # the audit trail is append-only; the test reset is the "retention job"
            c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('audit_purge', '1')")
        # production: no setting needed any more - the test connection is the table OWNER, the only role the audit trigger lets delete
        # course_enrollments keeps history (a trigger refuses DELETE); the test reset is the one place that lifts it, then restores it
        if edition.IS_DEMO:
            trg = [r[0] for r in c.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND tbl_name='course_enrollments'").fetchall()]
            for name in [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='course_enrollments'").fetchall()]:
                c.execute(f"DROP TRIGGER {name}")
        else:
            c.execute("ALTER TABLE course_enrollments DISABLE TRIGGER trg_course_enrollments_guard")
            # since Phase 1.1 even the OWNER cannot DELETE audit rows; the test reset (a DDL right the owner has) lifts the trigger for its own wipe
            c.execute("ALTER TABLE audit_log DISABLE TRIGGER trg_audit_log_guard")
        for tname in TABLES:
            c.execute(f"DELETE FROM {tname}")
        if edition.IS_DEMO:
            for sql in trg:
                c.execute(sql)
            c.execute("DELETE FROM sqlite_sequence")
        else:
            c.execute("ALTER TABLE course_enrollments ENABLE TRIGGER trg_course_enrollments_guard")
            c.execute("ALTER TABLE audit_log ENABLE TRIGGER trg_audit_log_guard")
    db._CACHE.clear()
    db.clear_scope()
    db._local.actor = db._SYSTEM            # tests act as a trusted script by default; authorization tests set their own actor
    config.REQUIRE_EMAIL_VERIFY = False
    yield
    db.clear_scope()
    db.clear_actor()


@contextlib.contextmanager
def connected_as(url):
    """Run the application's db layer through ANOTHER database role (PostgreSQL only) and switch back afterwards."""
    import dbdriver
    prev = os.environ["MOTABAA_DATABASE_URL"]
    dbdriver.close()
    os.environ["MOTABAA_DATABASE_URL"] = url
    try:
        yield
    finally:
        dbdriver.close()
        os.environ["MOTABAA_DATABASE_URL"] = prev


PW = "Str0ng!Pass1"


def roster_df(rows):
    import pandas as pd
    return pd.DataFrame(rows, columns=["student_code", "full_name", "faculty_email", "academic_year",
                                       "department", "study_type", "section_no"])


class World:
    """Two faculties; faculty A has 2 doctors, 1 course (taught by dr1), 4 students in 2 sections, 1 hall."""

    def __init__(self):
        st, self.fa = db.add_faculty("كلية أ", "Faculty A", 4, "@a.edu", 30.0, 31.0, 50)
        st, self.fb = db.add_faculty("كلية ب", "Faculty B", 5, "@b.edu", 29.0, 30.0, 50)
        y1 = config.year_names(4)[0]
        self.y1 = y1
        db.set_scope(self.fa)
        assert db.create_staff("dr1@a.edu", "Dr One", PW, "doctor", must_change=False) == "ok"
        assert db.create_staff("dr2@a.edu", "Dr Two", PW, "doctor", must_change=False) == "ok"
        docs = {d["email"]: d["id"] for d in db.list_doctors()}
        self.dr1, self.dr2 = docs["dr1@a.edu"], docs["dr2@a.edu"]
        db.import_roster_report(roster_df([
            ["1001", "Ali", "ali@a.edu", y1, "Accounting", "Regular", 1],
            ["1002", "Mona", "mona@a.edu", y1, "Accounting", "Regular", 1],
            ["1003", "Omar", "omar@a.edu", y1, "Accounting", "Affiliated", 2],
            ["1004", "Sara", "sara@a.edu", y1, "Business", "Regular", 2]]))
        assert db.create_course("Accounting 1", self.dr1, "Dr One", y1, "First", 14)
        self.course = db.list_courses()[0]["course_id"]
        db.add_hall("Hall 1", "Amphitheater", 100, 30.0, 31.0, 40)
        self.hall = db.list_halls()[0]["hall_id"]
        db.clear_scope()
