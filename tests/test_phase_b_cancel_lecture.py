"""Phase B: cancel a lecture (required reason, no absences, code off, ONE notification per student, roles, idempotency)."""
import json

import pytest

import config
import db
from conftest import World

HERE = (30.0, 31.0, 10)


@pytest.fixture
def w():
    db._audit_seen.clear()
    return World()


def _lecture(w, kind="Lecture", group="", number=1):
    db.set_scope(w.fa)
    lid, _ = db.upsert_session(w.course, kind, group, number, "topic", w.dr1)
    assert db.set_attendance_code(lid, "4821", 10, w.dr1) == "ok"
    return lid


def _as(user_id, faculty):
    db.set_scope(faculty)
    db._local.actor = user_id


def _state(lid):
    return db._row("SELECT lifecycle_state, attendance_closed, attendance_code, cancel_reason, cancelled_by_user_id "
                   "FROM lectures WHERE lecture_id = ?", (lid,))


def _n_att(lid):
    return db._row("SELECT COUNT(*) AS n FROM attendance WHERE lecture_id = ?", (lid,))["n"]


def test_reason_is_required_and_nothing_changes_without_it(w):
    lid = _lecture(w)
    _as(w.dr1, w.fa)
    for bad in ("", "   ", "ab", None):
        assert db.cancel_lecture(lid, bad) == "bad_reason"
    assert _state(lid)["lifecycle_state"] is None and _state(lid)["attendance_closed"] == 0
    assert db.unread_notification_count("1001") == 0


def test_cancel_closes_code_creates_no_absence_and_keeps_history(w):
    lid = _lecture(w)
    assert db.mark_present("1001", lid, "4821", *HERE) == "ok"       # one student is already present
    _as(w.dr1, w.fa)
    assert db.cancel_lecture(lid, "  ظرف   طارئ ") == "ok"
    s = _state(lid)
    assert s["lifecycle_state"] == "Cancelled" and s["attendance_closed"] == 1 and s["attendance_code"] is None
    assert s["cancel_reason"] == "ظرف طارئ" and s["cancelled_by_user_id"] == w.dr1
    assert _n_att(lid) == 1                                            # no Absent rows were created, history kept
    assert db._row("SELECT 1 AS x FROM lectures WHERE lecture_id = ?", (lid,)) is not None


def test_nobody_can_register_after_cancel_and_close_makes_no_absence(w):
    lid = _lecture(w)
    _as(w.dr1, w.fa)
    assert db.cancel_lecture(lid, "Doctor is ill") == "ok"
    db._local.actor = db._SYSTEM
    assert db.mark_present("1002", lid, "4821", *HERE) == "lecture_cancelled"
    assert db.close_lecture(lid, w.dr1) == 0 and _n_att(lid) == 0
    assert db.cancel_attendance(lid, "1002", "dr1", w.dr1) == "forbidden" and _n_att(lid) == 0
    assert "lecture_cancelled" in db.ATTENDANCE_RESULTS


def test_cancelled_lecture_is_not_counted_in_attendance_stats(w):
    l1 = _lecture(w, number=1)
    db.mark_present("1001", l1, "4821", *HERE)
    db.close_lecture(l1, w.dr1)
    l2 = _lecture(w, number=2)
    _as(w.dr1, w.fa)
    assert db.cancel_lecture(l2, "holiday") == "ok"
    db._local.actor = db._SYSTEM
    row = db.student_attendance_summary("1002", w.y1)[0]
    assert row["total"] == 1 and row["present"] == 0                   # only the closed, non-cancelled lecture counts
    assert db.early_warning(threshold=101, min_lectures=1)["total"].max() == 1


def test_each_targeted_student_gets_exactly_one_notification_with_the_details(w):
    lid = _lecture(w)
    _as(w.dr1, w.fa)
    assert db.cancel_lecture(lid, "ظرف طارئ") == "ok"
    for code in ("1001", "1002", "1003", "1004"):
        items = db.list_notifications(code)
        assert len(items) == 1 and items[0]["event_type"] == "lecture_cancelled" and items[0]["read_at"] is None
        d = items[0]["data"]
        assert d["course"] == "Accounting 1" and d["number"] == 1 and d["reason"] == "ظرف طارئ"
        assert d["doctor"] == "Dr One" and d["cancelled_at"] and d["date"]
    assert db.unread_notification_count("1001") == 1
    db.mark_notifications_read("1001")
    assert db.unread_notification_count("1001") == 0 and db.unread_notification_count("1002") == 1


def test_section_cancel_notifies_only_that_group(w):
    sid = _lecture(w, "Section", "1")
    _as(w.dr1, w.fa)
    assert db.cancel_lecture(sid, "room unavailable") == "ok"
    assert {c for c in ("1001", "1002", "1003", "1004") if db.list_notifications(c)} == {"1001", "1002"}


def test_retry_is_idempotent_no_duplicate_notifications(w):
    lid = _lecture(w)
    _as(w.dr1, w.fa)
    assert db.cancel_lecture(lid, "first") == "ok"
    assert db.cancel_lecture(lid, "second") == "already"
    assert len(db.list_notifications("1001")) == 1
    assert _state(lid)["cancel_reason"] == "first"
    n = db._row("SELECT COUNT(*) AS n FROM audit_log WHERE action = 'cancel_lecture'", ())["n"]
    assert n == 1


def test_a_closed_lecture_cannot_be_cancelled(w):
    lid = _lecture(w)
    db.close_lecture(lid, w.dr1)
    _as(w.dr1, w.fa)
    assert db.cancel_lecture(lid, "too late") == "closed"
    assert _state(lid)["lifecycle_state"] is None and db.list_notifications("1001") == []


def test_only_the_course_doctor_or_a_faculty_manager_can_cancel(w):
    lid = _lecture(w)
    _as(w.dr2, w.fa)                                   # another doctor of the same faculty
    assert db.cancel_lecture(lid, "not mine") == "forbidden"
    db.set_scope(w.fa)
    db._local.actor = db._SYSTEM
    assert db.create_staff("fa@a.edu", "Fac Admin", "Str0ng!Pass1", "faculty_admin", must_change=False) == "ok"
    admin = db._row("SELECT id FROM users WHERE email = 'fa@a.edu'", ())["id"]
    _as(admin, w.fa)
    assert db.cancel_lecture(lid, "faculty decision") == "ok"


def test_a_student_or_an_unknown_actor_cannot_cancel(w):
    lid = _lecture(w)
    db.set_scope(w.fa)
    db._local.actor = None
    with pytest.raises(db.PermissionDenied):
        db.cancel_lecture(lid, "hack")
    db._local.actor = 987654
    with pytest.raises(db.PermissionDenied):
        db.cancel_lecture(lid, "hack")
    assert _state(lid)["lifecycle_state"] is None


def test_other_faculty_cannot_see_or_cancel_it(w):
    lid = _lecture(w)
    db.set_scope(w.fb)
    db._local.actor = db._SYSTEM
    assert db.cancel_lecture(lid, "cross faculty") == "no_lecture"
    assert _state(lid)["lifecycle_state"] is None


def test_notifications_are_private_per_student_code(w):
    lid = _lecture(w)
    _as(w.dr1, w.fa)
    db.cancel_lecture(lid, "x y z")
    assert db.list_notifications("9999") == []
    assert all(n["data"]["reason"] == "x y z" for n in db.list_notifications("1001"))


def test_cancellation_is_audited(w):
    lid = _lecture(w)
    _as(w.dr1, w.fa)
    db.cancel_lecture(lid, "audit me")
    db.set_scope(None)
    db._local.actor = db._SYSTEM
    rows = [r for r in db.list_audit(100) if r["action"] == "cancel_lecture"]
    assert len(rows) == 1 and rows[0]["target"] == f"session {lid}" and rows[0]["actor"] == f"doctor#{w.dr1}"
    assert "audit me" not in json.dumps(rows)          # the free-text reason is not copied into the audit trail


# ---- real Streamlit UI (headless) ------------------------------------------------------------------------------
def test_ui_doctor_cancels_and_student_sees_notification_and_state(w):
    import os
    from streamlit.testing.v1 import AppTest
    from conftest import PW, ROOT
    app_py = os.path.join(ROOT, "app.py")
    db.set_scope(w.fa)
    lid = _lecture(w)
    db.activate_student("1001", "ali@a.edu", PW, "ali.home@gmail.com")
    db._local.actor = db._SYSTEM
    doctor = db.authenticate("dr1@a.edu", PW)
    student = db.authenticate("1001", PW)
    db.clear_scope()

    def run(user, page):
        at = AppTest.from_file(app_py, default_timeout=60)
        at.session_state["user"], at.session_state["last_seen"] = user, config.now()
        at.session_state["lang"], at.session_state["page"] = "ar", page
        return at.run()

    at = run(doctor, "attendance_control")
    assert not at.exception
    reason = [x for x in at.text_area if x.key == f"cx_reason_{lid}"][0]
    reason.set_value("ظرف طارئ").run()
    [c for c in at.checkbox if c.key == f"cx_sure_{lid}"][0].check().run()
    [b for b in at.button if b.key == f"cx_btn_{lid}"][0].click().run()
    assert not at.exception
    assert _state(lid)["lifecycle_state"] == "Cancelled"

    at = run(student, "home")
    assert not at.exception
    assert any("ظرف طارئ" in m.value and "Accounting 1" in m.value for m in at.markdown)
    at = run(student, "attendance")
    assert not at.exception and any("اتلغت" in x.value for x in at.warning)
