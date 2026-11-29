"""Phase 1 / A + D (PostgreSQL production only): least privilege for the application role and protection of audit_log BY PRIVILEGES.

Needs, besides MOTABAA_TEST_DATABASE_URL (the schema OWNER), two extra roles that exist in the test cluster (created once with
database/roles_create.sql by an administrator) and their URLs:
    MOTABAA_TEST_APP_URL        postgresql://motabaa_app:...@host/motabaa_test
    MOTABAA_TEST_RETENTION_URL  postgresql://motabaa_retention:...@host/motabaa_test
Without them these tests are SKIPPED (and reported as skipped - never as passed)."""
import os
import sys

import psycopg
import pytest

import config
import db
import dbdriver
import edition
from conftest import PW, ROOT, World

APP_URL = os.environ.get("MOTABAA_TEST_APP_URL", "")
RET_URL = os.environ.get("MOTABAA_TEST_RETENTION_URL", "")
OWNER_URL = os.environ.get("MOTABAA_TEST_DATABASE_URL", "")

pytestmark = [pytest.mark.skipif(edition.IS_DEMO, reason="PostgreSQL production edition only"),
              pytest.mark.skipif(not (APP_URL and RET_URL), reason="MOTABAA_TEST_APP_URL / MOTABAA_TEST_RETENTION_URL not set")]


def _apply_roles():
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import apply_roles
    old = os.environ.get("MOTABAA_MIGRATE_URL")
    os.environ["MOTABAA_MIGRATE_URL"] = OWNER_URL
    try:
        assert apply_roles.main() == 0
    finally:
        os.environ.pop("MOTABAA_MIGRATE_URL", None) if old is None else os.environ.__setitem__("MOTABAA_MIGRATE_URL", old)


@pytest.fixture
def roles():
    _apply_roles()
    yield


def _run(url, sql, params=()):
    with psycopg.connect(url, autocommit=True) as c:
        cur = c.execute(sql, params)
        return cur.fetchall() if cur.description else None


def _denied(url, sql, params=()):
    with pytest.raises((psycopg.errors.InsufficientPrivilege, psycopg.errors.IntegrityError)) as e:
        _run(url, sql, params)
    return e.value


@pytest.fixture
def as_app(roles):
    """Switch the application's connection pool to the least-privilege role; always switch back to the owner afterwards."""
    dbdriver.close()
    os.environ["MOTABAA_DATABASE_URL"] = APP_URL
    try:
        yield
    finally:
        dbdriver.close()
        os.environ["MOTABAA_DATABASE_URL"] = OWNER_URL


# ----------------------------------------------------------------------------------------------- A. least privilege
def test_app_role_has_no_dangerous_privileges(roles):
    me = _run(APP_URL, "SELECT current_user, (SELECT rolsuper FROM pg_roles WHERE rolname=current_user), "
                       "(SELECT rolcreaterole OR rolcreatedb FROM pg_roles WHERE rolname=current_user)")[0]
    assert me == ("motabaa_app", False, False)
    assert _run(APP_URL, "SELECT COUNT(*) FROM pg_tables WHERE schemaname='public' AND tableowner=current_user")[0][0] == 0   # owns nothing
    for stmt in ("DROP TABLE users", "ALTER TABLE users ADD COLUMN x int", "TRUNCATE users", "CREATE TABLE evil(x int)",
                 "ALTER TABLE audit_log DISABLE TRIGGER trg_audit_log_guard", "DROP TRIGGER trg_audit_log_guard ON audit_log",
                 "CREATE TRIGGER t BEFORE INSERT ON users FOR EACH ROW EXECUTE FUNCTION audit_log_guard()",
                 "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'", "SET ROLE motabaa_retention", "SET ROLE mowner",
                 "CREATE ROLE evil"):
        _denied(APP_URL, stmt)
    _run(APP_URL, "GRANT ALL ON users TO PUBLIC")            # PostgreSQL only WARNS ("no privileges were granted") - check it changed nothing
    assert _run(RET_URL, "SELECT has_table_privilege(current_user, 'public.users', 'SELECT')")[0][0] is False
    assert _run(APP_URL, "SELECT has_table_privilege(current_user,'public.users','INSERT'), "
                         "has_table_privilege(current_user,'public.users','DELETE')")[0] == (True, True)   # normal DML stays


def test_app_role_cannot_change_schema_version(roles):
    assert _run(APP_URL, "SELECT MAX(version) FROM schema_version")[0][0] == dbdriver.SCHEMA_VERSION         # can read
    for stmt in ("INSERT INTO schema_version(version, description) VALUES (99,'x')", "UPDATE schema_version SET version = 1",
                 "DELETE FROM schema_version"):
        _denied(APP_URL, stmt)


def test_startup_check_reports_the_privileges_of_the_connection(roles):
    dbdriver.close()
    os.environ["MOTABAA_DATABASE_URL"] = APP_URL
    try:
        assert dbdriver.role_problems() == []
        dbdriver.prepare()                                                           # clean start as motabaa_app
    finally:
        dbdriver.close()
        os.environ["MOTABAA_DATABASE_URL"] = OWNER_URL
    assert dbdriver.role_problems()                                                  # the owner connection is flagged
    os.environ["MOTABAA_REQUIRE_LEAST_PRIVILEGE"] = "1"
    try:
        with pytest.raises(RuntimeError, match="over-privileged"):
            dbdriver.prepare()                                                       # strict mode (docker-compose sets it) refuses the owner
    finally:
        os.environ.pop("MOTABAA_REQUIRE_LEAST_PRIVILEGE", None)


def test_application_still_works_end_to_end_as_motabaa_app():
    w = World()                                                                      # data created through the owner connection
    _apply_roles()
    with db.system_context():
        assert db.create_staff("fa@a.edu", "FA", PW, "faculty_admin", must_change=False, faculty_id=w.fa) == "ok"
        db.set_scope(w.fa)
        lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    dbdriver.close()
    os.environ["MOTABAA_DATABASE_URL"] = APP_URL
    try:
        dbdriver.prepare()
        db.clear_scope()
        # login + a college admin working through the real, verified-actor path
        fa = db.authenticate("fa@a.edu", PW)
        assert fa
        db.set_actor(fa)
        db.set_scope(w.fa)
        assert db.add_hall("H-app", "Amphitheater", 20) == "ok"
        assert db.create_staff("d7@a.edu", "D7", PW, "doctor", actor="fa@a.edu", actor_role="faculty_admin") == "ok"
        assert db.reset_user_password(w.dr2, "fa@a.edu", "faculty_admin")
        assert any(r["actor"] == "fa@a.edu" for r in db.list_audit())               # audit INSERT + SELECT work
        # the unchanged attendance cycle (doctor code + GPS) under the restricted role
        db.clear_actor()
        assert db.set_attendance_code(lid, "4821", 10, w.dr1) == "ok"
        assert db.mark_present("1001", lid, "4821", 30.0, 31.0, 10) == "ok"
        assert db.close_lecture(lid, w.dr1) == 3
        assert [r["student_code"] for r in db.lecture_attendees(lid, w.dr1)] == ["1001"]      # lists the present students
        db.housekeeping()                                                            # must not try to purge the audit trail
    finally:
        dbdriver.close()
        os.environ["MOTABAA_DATABASE_URL"] = OWNER_URL


# ----------------------------------------------------------------------------------------------- D. audit log
def test_app_role_can_only_insert_and_read_audit_rows(roles):
    _run(APP_URL, "INSERT INTO audit_log(actor, action, target) VALUES ('app','probe','x')")
    assert _run(APP_URL, "SELECT COUNT(*) FROM audit_log WHERE actor='app'")[0][0] >= 1
    for stmt in ("UPDATE audit_log SET action='tampered'", "DELETE FROM audit_log", "TRUNCATE audit_log",
                 "DELETE FROM audit_log WHERE actor='app'"):
        _denied(APP_URL, stmt)


def test_the_old_session_setting_is_no_longer_a_key(roles):
    """Migration 002 allowed DELETE after `SET LOCAL motabaa.audit_purge = 'on'`. That switch must do nothing now."""
    _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target) VALUES ('victim','x','t')")
    with psycopg.connect(APP_URL) as c:
        c.execute("SET LOCAL motabaa.audit_purge = 'on'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("DELETE FROM audit_log WHERE actor='victim'")
    with psycopg.connect(APP_URL) as c:
        c.execute("SET motabaa.audit_purge = 'on'")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            c.execute("DELETE FROM audit_log WHERE actor='victim'")
    assert _run(OWNER_URL, "SELECT COUNT(*) FROM audit_log WHERE actor='victim'")[0][0] == 1


def test_app_role_cannot_run_the_retention_function(roles):
    _denied(APP_URL, "SELECT audit_purge(1)")
    _denied(APP_URL, "SELECT audit_purge(0)")
    _denied(APP_URL, "SELECT public.audit_purge(1)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):                        # ... nor impersonate the retention role
        _run(APP_URL, "SET ROLE motabaa_retention")


def test_retention_role_can_only_purge_through_the_function(roles):
    _run(OWNER_URL, "DELETE FROM audit_log WHERE actor IN ('old-row','new-row')")
    _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target, timestamp) VALUES ('old-row','x','t', LOCALTIMESTAMP(0) - interval '400 days')")
    _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target) VALUES ('new-row','x','t')")
    for stmt in ("DELETE FROM audit_log", "UPDATE audit_log SET action='x'", "SELECT * FROM audit_log", "SELECT * FROM users",
                 "INSERT INTO audit_log(actor, action) VALUES ('r','x')"):
        _denied(RET_URL, stmt)
    assert _run(RET_URL, "SELECT audit_purge(0)")[0][0] == 0                         # 0 = keep everything
    assert _run(RET_URL, "SELECT audit_purge(NULL)")[0][0] == 0
    assert _run(OWNER_URL, "SELECT COUNT(*) FROM audit_log WHERE actor='old-row'")[0][0] == 1
    assert _run(RET_URL, "SELECT audit_purge(365)")[0][0] >= 1                       # the 400-day-old row goes
    remaining = {r[0] for r in _run(OWNER_URL, "SELECT actor FROM audit_log")}
    assert "old-row" not in remaining and "new-row" in remaining                    # the recent row stays
    assert "retention-job" in remaining                                              # the purge left its own trace


def test_audit_rows_cannot_be_modified_even_by_the_owner_or_through_the_function(roles):
    _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target) VALUES ('keep-me','x','t')")
    with pytest.raises(psycopg.errors.IntegrityError):
        _run(OWNER_URL, "UPDATE audit_log SET action='tampered' WHERE actor='keep-me'")                       # trigger: never editable
    assert _run(OWNER_URL, "SELECT COUNT(*) FROM audit_log WHERE actor='keep-me' AND action='x'")[0][0] == 1


def test_script_purge_audit_runs_as_retention_and_refuses_the_app_role(roles, monkeypatch, capsys):
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import purge_audit
    _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target, timestamp) VALUES ('old2','x','t', LOCALTIMESTAMP(0) - interval '500 days')")
    monkeypatch.setattr(sys, "argv", ["purge_audit.py", "--days", "365"])
    monkeypatch.setenv("MOTABAA_RETENTION_URL", RET_URL)
    assert purge_audit.main() == 0 and "as motabaa_retention" in capsys.readouterr().out
    monkeypatch.setenv("MOTABAA_RETENTION_URL", APP_URL)
    assert purge_audit.main() == 2                                                   # the app role is refused by the script
    monkeypatch.setenv("MOTABAA_RETENTION_URL", "")
    assert purge_audit.main() == 2


def test_application_code_has_no_postgres_purge_switch_left():
    src = open(f"{ROOT}/db.py", encoding="utf-8").read()
    assert "SET LOCAL motabaa.audit_purge" not in src
    assert "audit_purge" in src and "def housekeeping" in src
    hk = src[src.index("def housekeeping"):src.index("def _maybe_housekeeping")]
    assert "IS_DEMO" in hk                                                            # the running app never purges audit rows in production
