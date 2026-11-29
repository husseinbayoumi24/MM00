"""Phase 1.1 (PostgreSQL production only): audit_log rows can be deleted ONLY by audit_purge() inside a session opened as
motabaa_retention. The schema OWNER can no longer delete directly (migration 005 fixes migration 003).
Needs MOTABAA_TEST_DATABASE_URL (owner), MOTABAA_TEST_APP_URL, MOTABAA_TEST_RETENTION_URL (see test_phase1_audit_pg.py); skipped otherwise."""
import os
import sys

import psycopg
import pytest

import dbdriver
import edition
from conftest import ROOT
from test_phase1_audit_pg import APP_URL, OWNER_URL, RET_URL, _apply_roles, _run

pytestmark = [pytest.mark.skipif(edition.IS_DEMO, reason="PostgreSQL production edition only"),
              pytest.mark.skipif(not (APP_URL and RET_URL), reason="MOTABAA_TEST_APP_URL / MOTABAA_TEST_RETENTION_URL not set")]

REFUSED = (psycopg.errors.IntegrityError, psycopg.errors.InsufficientPrivilege)


def n(where):
    return _run(OWNER_URL, f"SELECT COUNT(*) FROM audit_log WHERE {where}")[0][0]


@pytest.fixture
def rows():
    """An old row (400 days), a recent row, and the application/retention roles with their grants."""
    _apply_roles()
    _run(OWNER_URL, "ALTER TABLE audit_log DISABLE TRIGGER trg_audit_log_guard")      # test setup only (DDL right of the owner) ...
    _run(OWNER_URL, "DELETE FROM audit_log WHERE actor IN ('p11-old','p11-new','retention-job')")
    _run(OWNER_URL, "ALTER TABLE audit_log ENABLE TRIGGER trg_audit_log_guard")       # ... guard is back before any assertion
    _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target, timestamp) VALUES ('p11-old','x','t', LOCALTIMESTAMP(0) - interval '400 days')")
    _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target) VALUES ('p11-new','x','t')")
    assert _run(OWNER_URL, "SELECT tgenabled FROM pg_trigger WHERE tgname = 'trg_audit_log_guard'")[0][0] == "O"
    yield


# ---------------------------------------------------------------------------------------- direct DELETE: refused for everybody
@pytest.mark.parametrize("who,url", [("owner", OWNER_URL), ("motabaa_app", APP_URL), ("motabaa_retention", RET_URL)])
@pytest.mark.parametrize("stmt", ["DELETE FROM audit_log", "DELETE FROM audit_log WHERE actor = 'p11-old'",
                                  "DELETE FROM audit_log WHERE timestamp < LOCALTIMESTAMP - interval '30 days'"])
def test_direct_delete_is_refused_for_every_role(rows, who, url, stmt):
    before = (n("actor='p11-old'"), n("actor='p11-new'"))
    with pytest.raises(REFUSED):
        _run(url, stmt)
    assert (n("actor='p11-old'"), n("actor='p11-new'")) == before == (1, 1)             # nothing was deleted


def test_owner_cannot_delete_even_with_set_role_or_its_own_definer_function(rows):
    with psycopg.connect(OWNER_URL, autocommit=True) as c:
        c.execute("CREATE OR REPLACE FUNCTION p11_evil() RETURNS bigint LANGUAGE sql SECURITY DEFINER AS "
                  "'WITH d AS (DELETE FROM audit_log RETURNING 1) SELECT COUNT(*) FROM d'")
        try:
            with pytest.raises(psycopg.errors.IntegrityError):          # current_user = owner (definer) but session_user = owner, not retention
                c.execute("SELECT p11_evil()")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):   # the real function called by the owner's own session
                c.execute("SELECT audit_purge(365)")
        finally:
            c.execute("DROP FUNCTION IF EXISTS p11_evil()")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):           # SET ROLE does not help: the owner is not a member of the retention role
        _run(OWNER_URL, "SET ROLE motabaa_retention")
    assert n("actor IN ('p11-old','p11-new')") == 2


def test_owner_calling_audit_purge_gets_a_clear_error_and_deletes_nothing(rows):
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="motabaa_retention"):
        _run(OWNER_URL, "SELECT audit_purge(365)")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):            # the app role may not even execute it
        _run(APP_URL, "SELECT audit_purge(365)")
    assert n("actor='p11-old'") == 1


# ---------------------------------------------------------------------------------------- the retention path
def test_audit_purge_from_retention_deletes_only_what_is_due(rows):
    assert _run(RET_URL, "SELECT audit_purge(365)")[0][0] == 1          # only the 400-day-old row
    assert n("actor='p11-old'") == 0 and n("actor='p11-new'") == 1      # the recent row stays
    assert n("actor='retention-job' AND action='audit_purged' AND target LIKE '1 rows older than 365 days'") >= 1   # the purge is audited
    assert _run(RET_URL, "SELECT audit_purge(365)")[0][0] == 0          # nothing left to purge, nothing else touched
    assert n("actor='p11-new'") == 1


@pytest.mark.parametrize("arg", ["0", "NULL", "-5"])
def test_audit_purge_with_zero_null_or_negative_deletes_nothing(rows, arg):
    total = n("TRUE")
    assert _run(RET_URL, f"SELECT audit_purge({arg})")[0][0] == 0
    assert n("TRUE") == total and n("actor='p11-old'") == 1


def test_retention_role_has_no_direct_access_to_the_audit_table(rows):
    for stmt in ("SELECT * FROM audit_log", "INSERT INTO audit_log(actor, action) VALUES ('r','x')",
                 "UPDATE audit_log SET action='x'", "TRUNCATE audit_log"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _run(RET_URL, stmt)
    assert _run(RET_URL, "SELECT has_table_privilege(current_user, 'public.audit_log', 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')")[0][0] is False


# ---------------------------------------------------------------------------------------- UPDATE stays impossible
@pytest.mark.parametrize("who,url", [("owner", OWNER_URL), ("motabaa_app", APP_URL), ("motabaa_retention", RET_URL)])
def test_no_role_can_modify_an_audit_record(rows, who, url):
    with pytest.raises(REFUSED):
        _run(url, "UPDATE audit_log SET action = 'tampered' WHERE actor = 'p11-new'")
    assert n("actor='p11-new' AND action='x'") == 1


def test_the_app_can_still_append_and_read(rows):
    _run(APP_URL, "INSERT INTO audit_log(actor, action, target) VALUES ('p11-app','probe','x')")
    assert _run(APP_URL, "SELECT COUNT(*) FROM audit_log WHERE actor='p11-app'")[0][0] == 1


def test_the_guard_uses_session_user_not_a_setting(rows):
    src = _run(OWNER_URL, "SELECT prosrc FROM pg_proc WHERE proname = 'audit_log_guard'")[0][0]
    assert "session_user" in src and "current_user" in src and "current_setting" not in src and "motabaa.audit_purge" not in src
    purge = _run(OWNER_URL, "SELECT prosrc, prosecdef FROM pg_proc WHERE proname = 'audit_purge'")[0]
    assert purge[1] is True and "session_user" in purge[0]
    with psycopg.connect(APP_URL) as c:                                   # the old GUC switch is still dead
        c.execute("SET LOCAL motabaa.audit_purge = 'on'")
        with pytest.raises(REFUSED):
            c.execute("DELETE FROM audit_log")


# ---------------------------------------------------------------------------------------- the migration itself
def test_migration_005_closes_the_owner_hole_on_an_existing_v4_database():
    """Reproduce the Phase 1 database (005_down), show the owner CAN delete there, then apply the migration and show it cannot."""
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import migrate
    _apply_roles()
    down = open(os.path.join(ROOT, "database", "rollback", "005_down.sql"), encoding="utf-8").read()
    down6 = open(os.path.join(ROOT, "database", "rollback", "006_down.sql"), encoding="utf-8").read()
    down7 = open(os.path.join(ROOT, "database", "rollback", "007_down.sql"), encoding="utf-8").read()
    try:
        _run(OWNER_URL, down7)
        _run(OWNER_URL, down6)                                                              # v6 -> v5 first (rotating code column)
        _run(OWNER_URL, down)
        assert _run(OWNER_URL, "SELECT MAX(version) FROM schema_version")[0][0] == 4
        _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target) VALUES ('p11-hole','x','t')")
        _run(OWNER_URL, "DELETE FROM audit_log WHERE actor='p11-hole'")                  # the Phase 1 hole: the owner deleted an audit row
        assert n("actor='p11-hole'") == 0
        _run(OWNER_URL, "INSERT INTO audit_log(actor, action, target) VALUES ('p11-hole2','x','t')")
        assert migrate.main() == 0                                                          # upgrade v4 -> v6 on the populated database
        assert _run(OWNER_URL, "SELECT MAX(version) FROM schema_version")[0][0] == 7
        assert n("actor='p11-hole2'") == 1                                                  # existing audit rows untouched
        with pytest.raises(psycopg.errors.IntegrityError):
            _run(OWNER_URL, "DELETE FROM audit_log WHERE actor='p11-hole2'")
        assert migrate.main() == 0                                                          # idempotent
    finally:
        assert migrate.main() == 0
        dbdriver.close()
