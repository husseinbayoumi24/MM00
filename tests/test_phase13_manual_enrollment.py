"""Phase 1.3: exceptional manual attendance (doctor PIN), registered courses, archive queue hooks. Runs on SQLite and PostgreSQL."""
import pytest

import config
import db
from conftest import World, PW


@pytest.fixture
def w():
    db._audit_seen.clear()
    return World()


def _as(user_id, faculty):
    db.set_scope(faculty)
    db._local.actor = user_id


def _sys(faculty):
    db.set_scope(faculty)
    db._local.actor = db._SYSTEM


def _lecture(w, number=1):
    _sys(w.fa)
    lid, _ = db.upsert_session(w.course, "Lecture", "", number, "topic", w.dr1)
    return lid


def _pin(w, pin="483920"):
    _as(w.dr1, w.fa)
    assert db.set_doctor_pin(PW, pin) == "ok"


def _att(lid, code):
    return db._row("SELECT status, method, note, decided_by_user_id FROM attendance WHERE lecture_id = ? AND student_code = ?", (lid, code))


def _jobs():
    return db._rows("SELECT status, course_id FROM export_jobs WHERE job_type = ?", (db.ARCHIVE_JOB,))


def test_pin_rules_and_password_check(w):
    _as(w.dr1, w.fa)
    assert db.has_doctor_pin() is False
    assert db.set_doctor_pin("wrong", "483920") == "bad_password"
    assert db.set_doctor_pin(PW, "12345") == "bad_format"
    assert db.set_doctor_pin(PW, "111111") == "weak"
    assert db.set_doctor_pin(PW, "123456") == "weak"
    assert db.set_doctor_pin(PW, "483920") == "ok" and db.has_doctor_pin() is True
    stored = db._row("SELECT pin_hash FROM doctor_pins")["pin_hash"]
    assert "483920" not in stored and stored.startswith("$2")          # only a bcrypt hash is stored


def test_only_the_student_himself_can_request(w):
    lid = _lecture(w)
    _as(w.dr1, w.fa)
    with pytest.raises(db.PermissionDenied):
        db.request_manual_attendance("1001", lid, "عطل في الموقع")


def test_request_validation(w):
    lid = _lecture(w)
    _sys(w.fa)
    assert db.request_manual_attendance("1001", lid, " ") == "bad_reason"
    assert db.request_manual_attendance("9999", lid, "سبب كافي") == "not_enrolled"
    assert db.request_manual_attendance("1001", 99999, "سبب كافي") == "no_lecture"
    assert db.request_manual_attendance("1001", lid, "سبب كافي") == "ok"
    assert db.request_manual_attendance("1001", lid, "سبب كافي") == "pending"          # one open request per student and lecture
    assert _att(lid, "1001") is None                                                    # a request alone gives NOTHING


def test_rate_limit_per_day(w):
    _sys(w.fa)
    ids = [_lecture(w, n) for n in (1, 2, 3, 4)]
    _sys(w.fa)
    out = [db.request_manual_attendance("1001", i, "سبب كافي") for i in ids]
    assert out == ["ok", "ok", "ok", "too_many"]


def test_approve_requires_the_right_pin_and_creates_present(w):
    lid = _lecture(w)
    _pin(w)
    _sys(w.fa)
    assert db.request_manual_attendance("1001", lid, "الموبايل فصل") == "ok"
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    _as(w.dr1, w.fa)
    assert [r["student_code"] for r in db.pending_manual_requests()] == ["1001"]
    assert db.approve_manual_request(rid, "000000") == "bad_pin"
    assert _att(lid, "1001") is None
    assert db._row("SELECT state FROM attendance_requests")["state"] == "Pending"
    assert db.approve_manual_request(rid, "483920") == "ok"
    a = _att(lid, "1001")
    assert a["status"] == "Present" and a["method"] == "manual" and a["decided_by_user_id"] == w.dr1
    assert db._row("SELECT state FROM attendance_requests")["state"] == "Approved"
    assert db.approve_manual_request(rid, "483920") == "not_pending"                   # second approval is a no-op
    assert [j["course_id"] for j in _jobs()] == [w.course]                              # Excel refresh queued exactly once


def test_pin_lockout_after_five_failures(w):
    lid = _lecture(w)
    _pin(w)
    _sys(w.fa)
    db.request_manual_attendance("1001", lid, "الموبايل فصل")
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    _as(w.dr1, w.fa)
    assert [db.approve_manual_request(rid, "000000") for _ in range(5)] == ["bad_pin"] * 5
    assert db.approve_manual_request(rid, "483920") == "locked"                        # even the right PIN is refused while locked
    assert _att(lid, "1001") is None


def test_no_pin_set(w):
    lid = _lecture(w)
    _sys(w.fa)
    db.request_manual_attendance("1001", lid, "الموبايل فصل")
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    _as(w.dr1, w.fa)
    assert db.approve_manual_request(rid, "483920") == "no_pin"


def test_other_doctor_cannot_decide(w):
    lid = _lecture(w)
    _pin(w)
    _sys(w.fa)
    db.request_manual_attendance("1001", lid, "الموبايل فصل")
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    _as(w.dr2, w.fa)
    assert db.approve_manual_request(rid, "483920") == "forbidden"
    assert db.reject_manual_request(rid) == "forbidden"
    assert _att(lid, "1001") is None


def test_reject_gives_nothing_and_student_can_ask_again_later(w):
    lid = _lecture(w)
    _sys(w.fa)
    db.request_manual_attendance("1001", lid, "الموبايل فصل")
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    _as(w.dr1, w.fa)
    assert db.reject_manual_request(rid, "مش كنت موجود") == "ok"
    assert _att(lid, "1001") is None and db.reject_manual_request(rid) == "not_pending"
    _sys(w.fa)
    assert [r["state"] for r in db.my_manual_requests("1001")] == ["Rejected"]


def test_student_can_cancel_own_pending_request(w):
    lid = _lecture(w)
    _sys(w.fa)
    db.request_manual_attendance("1001", lid, "الموبايل فصل")
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    assert db.cancel_manual_request("1001", rid) == "ok" and db.cancel_manual_request("1001", rid) == "no_request"


def test_approval_on_a_closed_lecture_turns_absent_into_present(w):
    lid = _lecture(w)
    _pin(w)
    db.close_lecture(lid, w.dr1)
    assert _att(lid, "1001")["status"] == "Absent"
    _sys(w.fa)
    assert db.request_manual_attendance("1001", lid, "كنت في القاعة") == "ok"
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    _as(w.dr1, w.fa)
    assert db.approve_manual_request(rid, "483920") == "ok"
    assert _att(lid, "1001")["status"] == "Present" and _att(lid, "1001")["method"] == "manual"


def test_left_early_is_never_changed(w):
    lid = _lecture(w)
    _pin(w)
    assert db.cancel_attendance(lid, "1001", "dr", w.dr1) == "ok"
    _sys(w.fa)
    assert db.request_manual_attendance("1001", lid, "كنت في القاعة") == "cancelled"
    # even if a request existed from before the doctor sent him out, approval must refuse
    with db.get_conn() as c:
        c.execute("INSERT INTO attendance_requests(student_code, lecture_id, reason) VALUES ('1001', ?, 'old request')", (lid,))
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    _as(w.dr1, w.fa)
    assert db.approve_manual_request(rid, "483920") == "left_early"
    a = _att(lid, "1001")
    assert a["status"] == "Absent" and a["note"] == "left_early"


def test_cancelled_lecture_refuses_requests(w):
    lid = _lecture(w)
    _as(w.dr1, w.fa)
    assert db.cancel_lecture(lid, "ظرف طارئ") == "ok"
    _sys(w.fa)
    assert db.request_manual_attendance("1001", lid, "كنت في القاعة") == "lecture_cancelled"


def test_already_present_is_reported(w):
    lid = _lecture(w)
    with db.get_conn() as c:
        c.execute("INSERT INTO attendance(student_code, lecture_id, status) VALUES ('1001', ?, 'Present')", (lid,))
    _sys(w.fa)
    assert db.request_manual_attendance("1001", lid, "كنت في القاعة") == "already"


def test_pin_reset_by_faculty_admin_removes_the_pin(w):
    _pin(w)
    _sys(w.fa)
    assert db.reset_doctor_pin(w.dr1) == "ok"
    _as(w.dr1, w.fa)
    assert db.has_doctor_pin() is False


# ------------------------------------------------------------------------------------------ registered courses
def test_enrollment_rules(w):
    _sys(w.fa)
    assert db.enroll_student("1001", w.course) == "ok"
    assert db.enroll_student("1001", w.course) == "already"                 # no duplicate active registration
    assert db.enroll_student("9999", w.course) == "no_student"
    assert db.enroll_course_from_roster(w.course) == 3                      # the other three roster students
    assert db.enroll_course_from_roster(w.course) == 0
    assert len(db.list_enrollments(w.course)) == 4
    eid = db.list_enrollments(w.course, "1001")[0]["enrollment_id"]
    assert db.cancel_enrollment(eid, "") == "bad_reason"
    assert db.cancel_enrollment(eid, "انسحب من المادة") == "ok"
    assert db.cancel_enrollment(eid, "انسحب من المادة") == "not_active"
    assert db.list_enrollments(w.course, "1001") == []
    assert db.list_enrollments(w.course, "1001", status="Cancelled")[0]["cancel_reason"] == "انسحب من المادة"
    assert db.enroll_student("1001", w.course) == "ok"                      # re-registration after cancel: history kept
    assert len(db.list_enrollments(w.course, "1001", status=None)) == 2


def test_enrollment_is_isolated_between_faculties(w):
    _sys(w.fb)
    assert db.enroll_student("1001", w.course) == "no_course"
    assert db.enroll_course_from_roster(w.course) == -1
    _sys(w.fa)
    db.enroll_student("1001", w.course)
    eid = db.list_enrollments(w.course)[0]["enrollment_id"]
    _sys(w.fb)
    assert db.cancel_enrollment(eid, "هجوم من كلية تانية") == "no_enrollment"


def test_enrollment_does_not_change_who_may_register_attendance(w):
    """Decision D1: the registered-courses screen is management only; attendance eligibility is still faculty + year (+ section)."""
    lid = _lecture(w)
    _sys(w.fa)
    assert db.list_enrollments(w.course) == []
    with db.get_conn() as c:
        assert set(db._lecture_audience(c, lid)) == {"1001", "1002", "1003", "1004"}


# ------------------------------------------------------------------------------------------ archive queue hooks
def test_close_queues_one_archive_job_and_double_close_does_not_duplicate(w):
    lid = _lecture(w)
    db.close_lecture(lid, w.dr1)
    db.close_lecture(lid, w.dr1)
    jobs = _jobs()
    assert len(jobs) == 1 and jobs[0]["status"] == "Pending"


def test_course_with_attendance_cannot_be_deleted(w):
    lid = _lecture(w)
    db.close_lecture(lid, w.dr1)
    with pytest.raises(Exception):
        with db.get_conn() as c:
            c.execute("DELETE FROM courses WHERE course_id = ?", (w.course,))
    assert db._row("SELECT COUNT(*) AS n FROM courses WHERE course_id = ?", (w.course,))["n"] == 1


def test_disabled_account_cannot_log_in_or_keep_a_session(w):
    _sys(w.fa)
    assert db.authenticate("dr1@a.edu", PW) is not None
    with db.get_conn() as c:
        c.execute("UPDATE users SET disabled_at = ? WHERE id = ?", (db._ts(config.now()), w.dr1))
    assert db.authenticate("dr1@a.edu", PW) is None                  # refused exactly like a wrong password
    assert db.session_user(w.dr1) is None                            # an open session ends on the next rerun
    db._local.actor = w.dr1
    assert db.current_actor() is None                                # and nothing privileged works for it
    _sys(w.fa)
    with db.get_conn() as c:
        c.execute("UPDATE users SET disabled_at = NULL WHERE id = ?", (w.dr1,))
    assert db.authenticate("dr1@a.edu", PW) is not None


# ------------------------------------------------------------------------------------------ Phase G: edit / archive
def test_update_course_audits_old_and_new_values(w):
    _sys(w.fa)
    assert db.update_course(w.course, "Accounting 2", w.dr2, w.y1, "Second", 10) == "ok"
    c = db._row("SELECT course_name, doctor_id, planned_lectures, semester FROM courses WHERE course_id = ?", (w.course,))
    assert (c["course_name"], c["doctor_id"], c["planned_lectures"], c["semester"]) == ("Accounting 2", w.dr2, 10, "Second")
    last = [r for r in db.list_audit() if r["action"] == "update_course"][0]["target"]
    assert "course_name: Accounting 1 -> Accounting 2" in last and "planned_lectures: 14 -> 10" in last
    assert db.update_course(w.course, "", w.dr2, w.y1, "Second", 10) == "bad_input"
    assert db.update_course(w.course, "x", 99999, w.y1, "Second", 10) == "bad_doctor"
    _sys(w.fb)
    assert db.update_course(w.course, "hack", None, w.y1, "First", 10) == "no_course"


def test_archive_course_hides_it_but_keeps_history(w):
    lid = _lecture(w)
    db.close_lecture(lid, w.dr1)
    _sys(w.fa)
    assert db.archive_course(w.course) == "ok" and db.archive_course(w.course) == "unchanged"
    assert db.list_courses() == []
    assert db._row("SELECT COUNT(*) AS n FROM attendance WHERE lecture_id = ?", (lid,))["n"] == 4
    assert db.enroll_student("1001", w.course) == "no_course"
    assert db.archive_course(w.course, False) == "ok" and len(db.list_courses()) == 1
    _sys(w.fb)
    assert db.archive_course(w.course) == "not_found"


def test_archive_hall(w):
    _sys(w.fa)
    assert db.archive_hall(w.hall) == "ok" and db.list_halls() == [] and db.archive_hall(w.hall, False) == "ok"


def test_disable_user_rules(w):
    _sys(w.fa)
    db.create_staff("fa1@a.edu", "FA One", PW, "faculty_admin", must_change=False)
    fa1 = db._row("SELECT id FROM users WHERE email = 'fa1@a.edu'")["id"]
    _as(fa1, w.fa)
    assert db.set_user_disabled(fa1) == "forbidden"                       # not yourself
    assert db.set_user_disabled(w.dr1) == "ok" and db.set_user_disabled(w.dr1) == "unchanged"
    assert db.authenticate("dr1@a.edu", PW) is None
    assert db.set_user_disabled(w.dr1, False) == "ok" and db.authenticate("dr1@a.edu", PW) is not None
    _as(fa1, w.fa)
    assert db.set_user_disabled(99999) == "no_user"
    db.create_staff("fb1@b.edu", "FB doc", PW, "doctor", must_change=False) if False else None


def test_update_student_and_slot_and_hall_audited(w):
    _sys(w.fa)
    assert db.update_student("1001", "Ali Hassan", w.y1, "Business", "Regular", 2) == "ok"
    r = db.get_student("1001")
    assert r["full_name"] == "Ali Hassan" and r["section_no"] == 2 and r["department"] == "Business"
    last = [x for x in db.list_audit() if x["action"] == "update_student"][0]["target"]
    assert "full_name: Ali -> Ali Hassan" in last and "section_no: 1 -> 2" in last
    assert db.update_student("1001", "", w.y1, "", "", 1) == "bad_input"
    assert db.update_student("0000", "x", w.y1, "", "", 1) == "not_found"
    assert db.add_slot(w.course, w.hall, "Lecture", "", 1, "09:00", "10:00") == "ok"
    sid = db.list_schedule()[0]["slot_id"]
    assert db.update_slot(sid, w.hall, "Lecture", "", 1, "09:00", "10:00") == "ok"           # itself is not a clash
    assert db.update_slot(sid, w.hall, "Lecture", "", 2, "11:00", "12:30") == "ok"
    assert db.update_slot(sid, w.hall, "Lecture", "", 2, "12:00", "11:00") == "time_invalid"
    assert db.update_slot(99999, w.hall, "Lecture", "", 2, "11:00", "12:00") == "not_found"
    assert "day_of_week: 1 -> 2" in [x for x in db.list_audit() if x["action"] == "update_slot"][0]["target"]
    db.add_hall("Hall 2", "Section Room", 30, 30.0, 31.0, 30)
    h2 = [h for h in db.list_halls() if h["name"] == "Hall 2"][0]["hall_id"]
    assert db.add_slot(w.course, h2, "Lecture", "", 3, "09:00", "10:00") == "ok"
    sid2 = [s for s in db.list_schedule() if s["day_of_week"] == 3][0]["slot_id"]
    assert db.update_slot(sid2, h2, "Lecture", "", 2, "12:00", "13:00") == "doctor_conflict"   # same doctor overlaps slot 1
    assert db.update_hall(w.hall, "Hall One", "Amphitheater", 120, 30.0, 31.0, 40) == "ok"
    assert "name: Hall 1 -> Hall One" in [x for x in db.list_audit() if x["action"] == "update_hall"][0]["target"]
    _sys(w.fb)
    assert db.update_student("1001", "hack", w.y1, "", "", 1) == "not_found"
    assert db.update_slot(sid, w.hall, "Lecture", "", 2, "11:00", "12:00") == "not_found"
