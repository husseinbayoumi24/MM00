"""Sprint 5 + Phase 1: upgrade / rollback of the schema WITH DATA. A populated database at the previous schema version is upgraded; every
attendance row (Present, Absent, left_early) must survive unchanged, the new protection must switch on, the application must
refuse to start on an OLDER or NEWER database, and the rollback script must restore the previous behaviour without data loss.
Runs on PostgreSQL (production) and on SQLite (demo ladder)."""
import os
import sys

import pytest

import db
import dbdriver
import edition
from conftest import ROOT, World

GOOD = (30.0, 31.0, 10)


def _seed(w):
    db.set_scope(w.fa)
    lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    assert db.set_attendance_code(lid, "4821", 10, w.dr1) == "ok"
    assert db.mark_present("1001", lid, "4821", *GOOD) == "ok"                 # Present
    assert db.mark_present("1002", lid, "4821", *GOOD) == "ok"
    db.cancel_attendance(lid, "1002", "test", w.dr1)                            # left_early
    db.close_lecture(lid, w.dr1)                                                # Absent for everyone else
    return lid


def _snapshot():
    with db.get_conn() as c:
        att = [tuple(r.values()) if hasattr(r, "values") else tuple(r) for r in
               c.execute("SELECT student_code, lecture_id, status, COALESCE(note,'') AS note FROM attendance ORDER BY student_code, lecture_id").fetchall()]
        counts = {t: c.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"] for t in ("users", "courses", "lectures", "university_roster")}
    return att, counts


def _audit_rows():
    with db.get_conn() as c:
        return [tuple(r.values()) if hasattr(r, "values") else tuple(r) for r in
                c.execute("SELECT actor, action, target FROM audit_log WHERE action = 'probe' OR actor = 'seed' ORDER BY actor, action, target").fetchall()]


def _audit_is_protected():
    with db.get_conn() as c:
        c.execute("INSERT INTO audit_log(actor, action, target) VALUES ('t','probe','x')")
    stmts = ["UPDATE audit_log SET action='tampered' WHERE action='probe'", "DELETE FROM audit_log WHERE action='probe'"]
    for sql in stmts:                       # since Phase 1.1 neither works on PostgreSQL even for the owner (retention = audit_purge only)
        try:
            with db.get_conn() as c:
                c.execute(sql)
        except Exception:
            continue
        return False
    return True


# ------------------------------------------------------------------------------------------------------------- PostgreSQL
@pytest.mark.skipif(edition.IS_DEMO, reason="PostgreSQL production edition only")
def test_postgres_upgrade_and_rollback_with_data():
    """Populated database -> down to v1 (every rollback script, newest first) -> up to v4 again. No attendance / audit row changes."""
    import psycopg
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import migrate
    w = World()
    lid = _seed(w)
    with db.get_conn() as c:
        c.execute("INSERT INTO audit_log(actor, action, target) VALUES ('seed','probe','x')")
        c.execute("UPDATE lectures SET lifecycle_state = NULL WHERE lecture_id = ?", (lid,))
    before = _snapshot()
    audit_before = _audit_rows()
    statuses = {(a[0], a[2], a[3]) for a in before[0]}
    assert ("1001", "Present", "") in statuses and ("1002", "Absent", "left_early") in statuses
    url = os.environ["MOTABAA_DATABASE_URL"]

    def admin(sql=None, file=None):
        with psycopg.connect(url, autocommit=True) as c:
            if file:
                c.execute(open(os.path.join(ROOT, "database", "rollback", file), encoding="utf-8").read())
            if sql:
                c.execute(sql)

    def version():
        with psycopg.connect(url) as c:
            return c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]

    try:
        assert version() == 7
        admin(file="007_down.sql")                                              # -> v6 (drops the phase 1.3 tables/columns)
        assert version() == 6
        admin(file="006_down.sql")                                              # -> v5 (drops lectures.code_secret)
        assert version() == 5
        admin(file="005_down.sql")                                              # -> v4 (Phase 1 audit functions)
        assert version() == 4
        admin(file="004_down.sql")                                              # -> v3
        assert version() == 3
        admin(file="003_down.sql")                                              # -> v2 (GUC-based audit protection again)
        admin(file="002_down.sql")                                              # -> v1 (with data)
        assert version() == 1
        with pytest.raises(RuntimeError, match="OLDER"):
            dbdriver.prepare()
        assert migrate.main() == 0                                              # -> upgrade v1 -> v7 on a populated database
        assert version() == 7
        dbdriver.prepare()                                                      # now accepted
        assert _snapshot() == before                                            # not a single attendance / user / lecture row changed
        assert _audit_rows() == audit_before                                    # not a single audit row changed or went missing
        assert _audit_is_protected()
        with db.get_conn() as c:                                                # historical lecture was NOT given an invented state
            r = c.execute("SELECT lifecycle_state, scheduled_start, cancelled_at FROM lectures WHERE lecture_id = ?", (lid,)).fetchone()
            assert (r["lifecycle_state"], r["scheduled_start"], r["cancelled_at"]) == (None, None, None)
            assert c.execute("SELECT effective_state, is_legacy FROM v_lecture_state WHERE lecture_id = ?", (lid,)).fetchone()["effective_state"] == "Closed"
        admin(sql="INSERT INTO schema_version(version, description) VALUES (8, 'future')")
        with pytest.raises(RuntimeError, match="NEWER"):
            dbdriver.prepare()
        admin(sql="DELETE FROM schema_version WHERE version = 8")
        admin(file="007_down.sql")
        admin(file="006_down.sql")
        admin(file="005_down.sql")
        admin(file="004_down.sql")                                              # rollback 7, 6, 5 and 4 only: attendance untouched
        assert _snapshot() == before and version() == 3
        assert migrate.main() == 0 and _snapshot() == before and version() == 7     # forward again is clean
        assert migrate.main() == 0                                              # and idempotent
    finally:
        with psycopg.connect(url, autocommit=True) as c:
            c.execute("DELETE FROM schema_version WHERE version = 8")
        assert migrate.main() == 0                                              # always leave the test database at the latest version


@pytest.mark.skipif(edition.IS_DEMO, reason="PostgreSQL production edition only")
def test_postgres_fresh_install_and_the_base_file_cannot_be_run_by_hand():
    """B. Bootstrap: an empty database is installed ONLY through migrate.py and ends at the latest version; the base file alone is refused."""
    import psycopg
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import migrate
    url = os.environ["MOTABAA_DATABASE_URL"]
    base = open(os.path.join(ROOT, "database", "motabaa_postgres.sql"), encoding="utf-8").read()
    assert dbdriver.SCHEMA_VERSION == 7
    try:
        with psycopg.connect(url, autocommit=True) as c:                         # an EMPTY database
            c.execute("DROP OWNED BY CURRENT_USER CASCADE")
        # the old manual path (psql -f motabaa_postgres.sql) now fails loudly instead of leaving a v1 database behind
        with psycopg.connect(url, autocommit=True) as c:
            with pytest.raises(psycopg.errors.RaiseException, match="Do not run motabaa_postgres.sql by hand"):
                c.execute(base)
        with psycopg.connect(url) as c:
            assert c.execute("SELECT to_regclass('public.users')").fetchone()[0] is None      # nothing was created
        assert migrate.main() == 0
        with psycopg.connect(url) as c:
            assert c.execute("SELECT array_agg(version ORDER BY version) FROM schema_version").fetchone()[0] == [1, 2, 3, 4, 5, 6, 7]
            for t in ("course_enrollments", "notifications", "export_jobs", "export_job_attempts"):
                assert c.execute("SELECT to_regclass(%s)", (f"public.{t}",)).fetchone()[0] is not None
        dbdriver.prepare()
    finally:
        assert migrate.main() == 0
        with psycopg.connect(url, autocommit=True) as c:                         # DROP OWNED removed the "disposable database" marker: put it back
            c.execute("CREATE SCHEMA IF NOT EXISTS motabaa_test_guard")
            c.execute("CREATE TABLE IF NOT EXISTS motabaa_test_guard.marker(created_at timestamptz DEFAULT now())")


@pytest.mark.skipif(edition.IS_DEMO, reason="PostgreSQL production edition only")
def test_migrate_refuses_to_run_as_the_application_role():
    app_url = os.environ.get("MOTABAA_TEST_APP_URL", "")
    if not app_url:
        pytest.skip("MOTABAA_TEST_APP_URL not set")
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import migrate
    os.environ["MOTABAA_MIGRATE_URL"] = app_url
    try:
        assert migrate.main() == 2
    finally:
        os.environ.pop("MOTABAA_MIGRATE_URL", None)


# ------------------------------------------------------------------------------------------------------------------ SQLite
@pytest.mark.skipif(not edition.IS_DEMO, reason="SQLite demo edition only")
def test_demo_upgrade_ladder_with_data():
    """A populated demo database at schema v2 is upgraded to v4: same data, no invented lifecycle state, views rebuilt."""
    w = World()
    lid = _seed(w)
    before = _snapshot()
    conn = dbdriver._connect()
    try:
        # build a real v2 database: remove everything migrations 3-4 add, then forget the versions
        conn.executescript("""
            DROP VIEW IF EXISTS v_lecture_state; DROP VIEW IF EXISTS v_attendance_matrix;
            DROP TRIGGER IF EXISTS trg_courses_keep_attendance;
            DROP TABLE archive_files; DROP TABLE qr_challenges; DROP TABLE attendance_requests; DROP TABLE doctor_pins;
            ALTER TABLE courses DROP COLUMN archived_at; ALTER TABLE halls DROP COLUMN archived_at; ALTER TABLE users DROP COLUMN disabled_at;
            ALTER TABLE attendance DROP COLUMN method; ALTER TABLE attendance DROP COLUMN accuracy_m; ALTER TABLE attendance DROP COLUMN distance_m;
            ALTER TABLE attendance DROP COLUMN decided_by_user_id; ALTER TABLE attendance DROP COLUMN decided_at; ALTER TABLE attendance DROP COLUMN area_cell; ALTER TABLE lectures DROP COLUMN headcount;
            DROP TABLE export_job_attempts; DROP TABLE export_jobs; DROP TABLE notifications; DROP TABLE course_enrollments;
            DROP INDEX IF EXISTS idx_lectures_lifecycle;
            ALTER TABLE lectures DROP COLUMN code_secret; ALTER TABLE lectures DROP COLUMN cancelled_by_user_id; ALTER TABLE lectures DROP COLUMN cancel_reason;
            ALTER TABLE lectures DROP COLUMN cancelled_at; ALTER TABLE lectures DROP COLUMN scheduled_end;
            ALTER TABLE lectures DROP COLUMN scheduled_start; ALTER TABLE lectures DROP COLUMN lifecycle_state;
            DELETE FROM schema_version WHERE version > 2;
            UPDATE lectures SET attendance_code = 'OLD1', code_expires_at = '2999-01-01 00:00:00';""")
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 2
        audit_before = [tuple(r) for r in conn.execute("SELECT id, actor, action, target FROM audit_log ORDER BY id").fetchall()]
        assert dbdriver._upgrade(conn) == dbdriver.SCHEMA_VERSION == 7
        assert dbdriver._upgrade(conn) == 7                                     # idempotent
        conn.executescript(dbdriver.VIEWS)
        assert [tuple(r) for r in conn.execute("SELECT id, actor, action, target FROM audit_log ORDER BY id").fetchall()] == audit_before
        r = conn.execute("SELECT lifecycle_state, scheduled_start, cancelled_at FROM lectures WHERE lecture_id = ?", (lid,)).fetchone()
        assert tuple(r) == (None, None, None)
        assert conn.execute("SELECT effective_state FROM v_lecture_state WHERE lecture_id = ?", (lid,)).fetchone()[0] == "Closed"
        assert _snapshot() == before and _audit_is_protected()
        # migration 6: the old plain-text static code is wiped and the new secret column exists (empty)
        assert [tuple(r) for r in conn.execute("SELECT attendance_code, code_expires_at, code_secret FROM lectures").fetchall()] == [(None, None, None)] * conn.execute("SELECT COUNT(*) FROM lectures").fetchone()[0]
        conn.execute("INSERT INTO schema_version(version, description) VALUES (99, 'future')")
        conn.commit()
        with pytest.raises(RuntimeError, match="only knows"):
            dbdriver._upgrade(conn)
        conn.execute("DELETE FROM schema_version WHERE version = 99")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.skipif(not edition.IS_DEMO, reason="SQLite demo edition only")
def test_demo_fresh_database_is_at_the_latest_version_with_views():
    with db.get_conn() as c:
        assert c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == dbdriver.SCHEMA_VERSION == 7
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()}
    assert {"course_enrollments", "notifications", "export_jobs", "export_job_attempts", "v_lecture_state", "v_attendance_matrix"} <= names
