"""Phase 1 / C: authorization is derived from the VERIFIED actor (re-read from the database), never from a role string the caller passes.
Negative tests: every role tries operations of another role, another faculty, a forged claim, and 'no actor at all'.
Runs on both editions (the same db.py)."""
import re

import pytest

import db
from conftest import PW, ROOT, World


@pytest.fixture
def w():
    return World()


def _become(email):
    u = db.authenticate(email, PW)
    assert u, email
    db.set_actor(u)
    return u


def _setup(w):
    """one system admin, one college admin per faculty, a dean, doctors and a student of faculty A (all created as a trusted script)."""
    assert db.create_staff("sys@x.edu", "Sys", PW, "admin", must_change=False) == "ok"
    db.set_scope(w.fa)
    assert db.create_staff("fa@a.edu", "FA", PW, "faculty_admin", must_change=False) == "ok"
    assert db.create_staff("dean@a.edu", "Dean", PW, "dean", must_change=False) == "ok"
    db.set_scope(w.fb)
    assert db.create_staff("fb@b.edu", "FB", PW, "faculty_admin", must_change=False) == "ok"
    db.clear_scope()


ADMIN_ONLY_CALLS = {
    "add_faculty": lambda w: db.add_faculty("كلية ج", "Faculty C"),
    "update_faculty": lambda w: db.update_faculty(w.fa, "x", "x", 4, "", None, None, 50, "", True),
    "set_university": lambda w: db.set_university("a", "b"),
}
STAFF_ADMIN_CALLS = {                       # admin or faculty_admin only (own faculty)
    "add_hall": lambda w: db.add_hall("H9", "Amphitheater", 10),
    "update_hall": lambda w: db.update_hall(w.hall, "H1", "Amphitheater", 10, None, None, 30),
    "create_course": lambda w: db.create_course("X", w.dr1, "Dr One", w.y1, "First", 14),
    "import_roster_report": lambda w: db.import_roster_report(
        __import__("conftest").roster_df([["9001", "Z", "z@a.edu", w.y1, "Accounting", "Regular", 1]])),
    "set_complaint_status": lambda w: db.set_complaint_status(1, "Resolved", "ok"),
    "list_complaints": lambda w: db.list_complaints(),
    "list_audit": lambda w: db.list_audit(),
    "delete_slot": lambda w: db.delete_slot(1),
    "add_slot": lambda w: db.add_slot(w.course, w.hall, "Lecture", "", 1, "09:00", "10:00"),
}


def test_no_actor_means_everything_privileged_is_refused(w):
    _setup(w)
    db.clear_actor()
    db.set_scope(w.fa)
    for name, call in {**ADMIN_ONLY_CALLS, **STAFF_ADMIN_CALLS}.items():
        with pytest.raises(db.PermissionDenied):
            call(w)
    assert db.create_staff("n@a.edu", "N", PW, "doctor") == "forbidden"
    assert db.create_staff("n@a.edu", "N", PW, "doctor", actor_role="admin") == "forbidden"   # a claim without an actor grants nothing
    assert db.reset_user_password(1, "x") is None                                              # the old default was 'admin'
    assert db.reset_user_password(1, "x", "admin") is None
    assert db.reset_student_password("1001", "x", "admin") is None


@pytest.mark.parametrize("who", ["dr1@a.edu", "dean@a.edu"])
def test_doctor_and_dean_cannot_do_admin_operations(w, who):
    _setup(w)
    db.set_scope(w.fa)
    _become(who)
    for name, call in {**ADMIN_ONLY_CALLS, **STAFF_ADMIN_CALLS}.items():
        with pytest.raises(db.PermissionDenied):
            call(w)
    assert db.create_staff("n@a.edu", "N", PW, "doctor", actor_role="faculty_admin") == "forbidden"   # forged claim
    assert db.reset_user_password(w.dr2, "x", "admin") is None


def test_student_cannot_do_admin_operations(w):
    _setup(w)
    db.set_scope(w.fa)
    with db.system_context():
        code = "1001"
        with db.get_conn() as c:
            c.execute("INSERT INTO users(email, password_hash, role, full_name, student_code, faculty_id) VALUES (?,?,?,?,?,?)",
                      ("ali@a.edu", db.hash_password(PW), "student", "Ali", code, w.fa))
    _become("ali@a.edu")
    for call in list(ADMIN_ONLY_CALLS.values()) + list(STAFF_ADMIN_CALLS.values()):
        with pytest.raises(db.PermissionDenied):
            call(w)
    assert db.create_staff("n@a.edu", "N", PW, "doctor", actor_role="admin") == "forbidden"


def test_college_admin_is_limited_to_admin_calls_inside_its_own_faculty(w):
    _setup(w)
    _become("fa@a.edu")
    db.set_scope(w.fa)
    assert db.add_hall("H9", "Amphitheater", 10) == "ok"                       # own faculty: allowed
    for name, call in ADMIN_ONLY_CALLS.items():                                  # system-admin-only: denied
        with pytest.raises(db.PermissionDenied):
            call(w)
    db.set_scope(w.fb)                                                           # another faculty selected: denied everywhere
    for call in STAFF_ADMIN_CALLS.values():
        with pytest.raises(db.PermissionDenied):
            call(w)
    assert db.create_staff("x@b.edu", "X", PW, "doctor", actor_role="faculty_admin") == "forbidden"
    db.set_scope(w.fa)
    assert db.create_staff("x2@a.edu", "X2", PW, "doctor", faculty_id=w.fb) == "forbidden"   # cannot target another faculty by argument either
    assert db.create_staff("x3@a.edu", "X3", PW, "doctor") == "ok"
    other = db.session_user  # noqa: F841
    db.set_scope(w.fb)
    with db.system_context():
        fb_user = db.authenticate("fb@b.edu", PW)
    _become("fa@a.edu")
    assert db.reset_user_password(fb_user["id"], "fa", "faculty_admin") is None         # another faculty's account / another college admin
    db.set_scope(w.fa)
    assert db.reset_user_password(w.dr1, "fa", "faculty_admin")                         # own doctor: fine


def test_system_admin_can_work_in_any_faculty(w):
    _setup(w)
    _become("sys@x.edu")
    for f in (w.fa, w.fb):
        db.set_scope(f)
        assert db.add_hall(f"HX{f}", "Amphitheater", 10) == "ok"
    assert db.add_faculty("كلية ج", "Faculty C")[0] == "ok"


def test_actor_role_claim_can_only_agree_with_the_verified_role(w):
    _setup(w)
    db.set_scope(w.fa)
    _become("fa@a.edu")
    assert db.create_staff("d9@a.edu", "D9", PW, "doctor", actor_role="admin") == "forbidden"          # claims more than it is
    assert db.create_staff("d9@a.edu", "D9", PW, "doctor", actor_role="faculty_admin") == "ok"


def test_role_is_reread_from_the_database_a_demoted_or_removed_actor_loses_access(w):
    _setup(w)
    db.set_scope(w.fa)
    u = _become("fa@a.edu")
    assert db.add_hall("H7", "Amphitheater", 10) == "ok"
    with db.system_context():
        with db.get_conn() as c:
            c.execute("UPDATE users SET role = 'doctor' WHERE id = ?", (u["id"],))       # demoted behind the session's back
    with pytest.raises(db.PermissionDenied):
        db.add_hall("H8", "Amphitheater", 10)                                            # the stale in-memory session is worthless
    with db.system_context():
        with db.get_conn() as c:
            c.execute("UPDATE users SET role = 'faculty_admin' WHERE id = ?", (u["id"],))
        f = db.get_faculty(w.fa)
        db.update_faculty(w.fa, f["name_ar"], f["name_en"], 4, "@a.edu", 30.0, 31.0, 50, "", False)   # faculty disabled
    with pytest.raises(db.PermissionDenied):
        db.add_hall("H8", "Amphitheater", 10)


def test_a_nonexistent_actor_id_is_refused(w):
    _setup(w)
    db.set_scope(w.fa)
    db.set_actor({"id": 987654})
    with pytest.raises(db.PermissionDenied):
        db.add_hall("H7", "Amphitheater", 10)


def test_system_context_is_scoped_and_restores_the_previous_actor(w):
    _setup(w)
    _become("fa@a.edu")
    before = db.current_actor()
    with db.system_context():
        assert db.current_actor()["role"] == "system"
    assert db.current_actor() == before
    db.clear_actor()
    with db.system_context():
        pass
    assert db.current_actor() is None


def test_the_web_application_never_uses_the_trusted_system_context_or_a_default_admin():
    app = open(f"{ROOT}/app.py", encoding="utf-8").read()
    assert "system_context" not in app and "_SYSTEM" not in app
    src = open(f"{ROOT}/db.py", encoding="utf-8").read()
    assert not re.search(r'actor_role\s*=\s*"admin"\s*\)', src)                 # no implicit admin default in any signature
    assert "def reset_user_password(user_id, actor, actor_role=None)" in src
    assert "actor_role=None" in src


def test_app_sets_the_actor_on_every_rerun_and_in_fragments():
    app = open(f"{ROOT}/app.py", encoding="utf-8").read()
    main = app[app.index("def main():"):]
    assert main.index("db.clear_actor()") < main.index("db.set_actor(user)")
    frag = "def live_attendees("                                 # (attendance_flow is a protected function: left byte-identical, it needs no privileged call)
    assert "db.set_actor(user)" in app[app.index(frag):app.index(frag) + 600]
