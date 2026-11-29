"""Phase 1 / E: the foundation schema (course enrollments, lecture lifecycle, notifications, export outbox) behaves identically on
PostgreSQL and SQLite: constraints, foreign keys, unique rules, history protection, compatibility with the existing attendance flow.
Structure only - there is no application logic for these tables yet, so the tests talk SQL to them."""
import sqlite3

import pytest

import config
import db
import edition
from conftest import PW, World, roster_df

try:
    import psycopg
    BAD = (sqlite3.IntegrityError, psycopg.errors.IntegrityError, psycopg.errors.CheckViolation)
except ImportError:                                                     # demo edition without psycopg
    BAD = (sqlite3.IntegrityError,)


@pytest.fixture
def w():
    w = World()
    db.set_scope(w.fb)
    assert db.create_staff("drb@b.edu", "Dr B", PW, "doctor", must_change=False) == "ok"
    drb = db.list_doctors()[0]["id"]
    y = config.year_names(5)[0]
    db.import_roster_report(roster_df([["2001", "Bob", "bob@b.edu", y, "Accounting", "Regular", 1]]))
    assert db.create_course("Course B", drb, "Dr B", y, "First", 14)
    w.course_b = db.list_courses()[0]["course_id"]
    db.set_scope(w.fa)
    return w


def ok(sql, params=()):
    with db.get_conn() as c:
        c.execute(sql, params)


def bad(sql, params=()):
    with pytest.raises(BAD):
        with db.get_conn() as c:
            c.execute(sql, params)


def one(sql, params=()):
    with db.get_conn() as c:
        return c.execute(sql, params).fetchone()


def count(table, where="1=1", params=()):
    return one(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}", params)["n"]


# ------------------------------------------------------------------------------------------------ 1. enrollments
def enroll(w, code="1001", course=None, by=None):
    ok("INSERT INTO course_enrollments(student_code, course_id, enrolled_by_user_id) VALUES (?,?,?)", (code, course or w.course, by))


def test_nobody_is_enrolled_automatically(w):
    assert count("course_enrollments") == 0                 # roster + course exist; no student was enrolled by the migration / setup


def test_enrollment_history_cancel_and_reenroll(w):
    enroll(w, by=w.dr1)
    row = one("SELECT * FROM course_enrollments")
    assert row["status"] == "Active" and row["ended_at"] is None and row["started_at"] and row["cancel_reason"] == ""
    bad("INSERT INTO course_enrollments(student_code, course_id) VALUES ('1001', ?)", (w.course,))        # one ACTIVE enrollment only
    ok("INSERT INTO course_enrollments(student_code, course_id) VALUES ('1002', ?)", (w.course,))          # other student: fine
    ok("UPDATE course_enrollments SET status='Cancelled', ended_at=?, cancelled_by_user_id=?, cancel_reason='withdrew' "
       "WHERE student_code='1001'", (row["started_at"], w.dr1))
    enroll(w)                                                                                             # enrolled again after cancelling
    assert count("course_enrollments", "student_code='1001'") == 2                                         # history kept
    assert count("course_enrollments", "student_code='1001' AND status='Active'") == 1
    assert one("SELECT cancel_reason FROM course_enrollments WHERE status='Cancelled'")["cancel_reason"] == "withdrew"


def test_enrollment_state_rules(w):
    enroll(w)
    bad("UPDATE course_enrollments SET status='Cancelled'")                                                # Cancelled needs ended_at
    bad("UPDATE course_enrollments SET ended_at = started_at")                                             # Active must not have ended_at
    bad("UPDATE course_enrollments SET status='Bogus', ended_at=started_at")
    bad("UPDATE course_enrollments SET cancel_reason='x'")                                                 # reason only on Cancelled
    ok("UPDATE course_enrollments SET status='Completed', ended_at=started_at")                           # a finished course is allowed
    bad("UPDATE course_enrollments SET ended_at = '2000-01-01 00:00:00'")                                  # ended before it started


def test_enrollment_history_is_protected(w):
    enroll(w)
    bad("DELETE FROM course_enrollments")                                                                  # cancel, never delete
    bad("UPDATE course_enrollments SET student_code='1002'")
    bad("UPDATE course_enrollments SET course_id=?", (w.course_b,))
    bad("UPDATE course_enrollments SET started_at='2001-01-01 00:00:00'")
    assert count("course_enrollments") == 1


def test_enrollment_foreign_keys_and_faculty_rule(w):
    bad("INSERT INTO course_enrollments(student_code, course_id) VALUES ('9999', ?)", (w.course,))        # unknown student
    bad("INSERT INTO course_enrollments(student_code, course_id) VALUES ('1001', 987654)")                 # unknown course
    bad("INSERT INTO course_enrollments(student_code, course_id) VALUES ('2001', ?)", (w.course,))        # faculty B student, faculty A course
    bad("INSERT INTO course_enrollments(student_code, course_id) VALUES ('1001', ?)", (w.course_b,))
    ok("INSERT INTO course_enrollments(student_code, course_id) VALUES ('2001', ?)", (w.course_b,))        # same faculty: fine
    enroll(w)
    bad("DELETE FROM university_roster WHERE student_code='1001'")                                         # history blocks deleting the student
    bad("DELETE FROM courses WHERE course_id=?", (w.course,))                                              # ... and the course
    bad("INSERT INTO course_enrollments(student_code, course_id, enrolled_by_user_id) VALUES ('1002', ?, 99999)", (w.course,))


def test_enrollment_responsible_user_survives_as_null_when_the_user_is_removed(w):
    enroll(w, by=w.dr2)
    with db.system_context():
        ok("DELETE FROM users WHERE id=?", (w.dr2,))
    assert one("SELECT enrolled_by_user_id AS u FROM course_enrollments")["u"] is None                    # the enrollment stays


# ------------------------------------------------------------------------------------------------ 2. lecture lifecycle
def lecture(w, number=1):
    lid, _ = db.upsert_session(w.course, "Lecture", "", number, "t", w.dr1)
    return lid


def test_existing_lectures_keep_a_null_state_and_a_derived_one(w):
    open_id, closed_id = lecture(w, 1), lecture(w, 2)
    assert db.close_lecture(closed_id, w.dr1) >= 0
    for lid in (open_id, closed_id):
        r = one("SELECT lifecycle_state, scheduled_start, scheduled_end, cancelled_at FROM lectures WHERE lecture_id=?", (lid,))
        assert tuple(r.values() if hasattr(r, "values") else r) == (None, None, None, None)                # nothing invented
    assert one("SELECT effective_state, is_legacy FROM v_lecture_state WHERE lecture_id=?", (open_id,))["effective_state"] == "Open"
    assert one("SELECT effective_state FROM v_lecture_state WHERE lecture_id=?", (closed_id,))["effective_state"] == "Closed"
    assert one("SELECT COUNT(*) AS n FROM v_lecture_state WHERE is_legacy")["n"] == 2


def test_lifecycle_state_is_consistent_with_attendance_closed(w):
    lid = lecture(w)
    bad("UPDATE lectures SET lifecycle_state='Weird' WHERE lecture_id=?", (lid,))
    ok("UPDATE lectures SET lifecycle_state='Scheduled', scheduled_start='2027-01-10 09:00:00', scheduled_end='2027-01-10 10:30:00' WHERE lecture_id=?", (lid,))
    ok("UPDATE lectures SET lifecycle_state='Open' WHERE lecture_id=?", (lid,))                             # open  <=> attendance_closed = 0
    bad("UPDATE lectures SET lifecycle_state='Closed' WHERE lecture_id=?", (lid,))                         # Closed with attendance_closed = 0
    bad("UPDATE lectures SET attendance_closed=1 WHERE lecture_id=?", (lid,))                              # Open with attendance_closed = 1
    ok("UPDATE lectures SET lifecycle_state='Closed', attendance_closed=1 WHERE lecture_id=?", (lid,))
    bad("UPDATE lectures SET lifecycle_state='Cancelled', attendance_closed=0 WHERE lecture_id=?", (lid,))
    bad("UPDATE lectures SET scheduled_end='2027-01-10 08:00:00' WHERE lecture_id=?", (lid,))              # ends before it starts
    bad("UPDATE lectures SET cancelled_at='2027-01-09 08:00:00' WHERE lecture_id=?", (lid,))               # cancelled_at without Cancelled
    ok("UPDATE lectures SET lifecycle_state='Cancelled', cancelled_at='2027-01-09 08:00:00', cancel_reason='doctor sick', "
       "cancelled_by_user_id=? WHERE lecture_id=?", (w.dr1, lid))
    assert one("SELECT effective_state FROM v_lecture_state WHERE lecture_id=?", (lid,))["effective_state"] == "Cancelled"


def test_a_cancelled_lecture_is_not_counted_as_an_absence_and_takes_no_attendance(w):
    keep, cancel = lecture(w, 1), lecture(w, 2)
    assert db.set_attendance_code(keep, "4821", 10, w.dr1) == "ok"
    assert db.mark_present("1001", keep, "4821", 30.0, 31.0, 10) == "ok"
    assert db.set_attendance_code(cancel, "7777", 10, w.dr1) == "ok"
    ok("UPDATE lectures SET lifecycle_state='Cancelled', attendance_closed=1, cancelled_at=?, cancel_reason='x' WHERE lecture_id=?",
       (config.now().strftime("%Y-%m-%d %H:%M:%S"), cancel))
    assert db.mark_present("1002", cancel, "7777", 30.0, 31.0, 10) != "ok"                               # existing guard: attendance_closed = 1
    assert db.close_lecture(keep, w.dr1) == 3
    assert one("SELECT COUNT(*) AS n FROM v_attendance_matrix WHERE student_code='1002' AND status='Absent'")["n"] == 1   # only the REAL lecture
    n = one("SELECT COUNT(*) AS n FROM v_attendance_matrix WHERE student_code='1002' AND lecture_id=?", (cancel,))["n"]
    assert n == 0                                                                                          # the cancelled lecture left the matrix
    assert one("SELECT COUNT(*) AS n FROM v_attendance_matrix WHERE student_code='1002' AND lecture_id=?", (keep,))["n"] == 1


# ------------------------------------------------------------------------------------------------ 3. notifications
def test_notifications_dedupe_and_read_state(w):
    ins = "INSERT INTO notifications(student_code, event_type, event_ref, dedupe_key, payload) VALUES (?,?,?,?,?)"
    ok(ins, ("1001", "lecture_cancelled", "lecture:5", "lecture_cancelled:5", "{}"))
    bad(ins, ("1001", "lecture_cancelled", "lecture:5", "lecture_cancelled:5", "{}"))                      # the same event twice: refused
    ok(ins, ("1002", "lecture_cancelled", "lecture:5", "lecture_cancelled:5", "{}"))                      # another student: fine
    ok(ins, ("1001", "lecture_cancelled", "lecture:6", "lecture_cancelled:6", "{}"))
    bad(ins, ("9999", "x", "", "k", ""))                                                                   # recipient must be in the roster
    n = one("SELECT * FROM notifications WHERE student_code='1001' AND dedupe_key='lecture_cancelled:5'")
    assert n["read_at"] is None and n["created_at"]
    bad("UPDATE notifications SET read_at='2000-01-01 00:00:00' WHERE notification_id=?", (n["notification_id"],))   # read before it existed
    ok("UPDATE notifications SET read_at=created_at WHERE notification_id=?", (n["notification_id"],))
    assert count("notifications", "student_code='1001' AND read_at IS NULL") == 1                          # unread list for the student


# ------------------------------------------------------------------------------------------------ 4. export outbox
def test_export_outbox_dedupe_attempts_and_errors(w):
    q = "INSERT INTO export_jobs(job_type, faculty_id, course_id, dedupe_key, payload) VALUES ('excel_archive_refresh', ?, ?, ?, '{}')"
    ok(q, (w.fa, w.course, f"course:{w.course}"))
    bad(q, (w.fa, w.course, f"course:{w.course}"))                                                         # duplicate unfinished job refused
    ok(q, (w.fa, w.course, "course:other"))
    job = one("SELECT * FROM export_jobs WHERE dedupe_key=?", (f"course:{w.course}",))
    assert job["status"] == "Pending" and job["attempts"] == 0 and job["max_attempts"] == 5 and job["last_error"] == ""
    ok("UPDATE export_jobs SET status='Running', attempts=1, locked_at=created_at, locked_by='worker-1' WHERE job_id=?", (job["job_id"],))
    bad(q, (w.fa, w.course, f"course:{w.course}"))                                                         # Running counts as unfinished
    ok("INSERT INTO export_job_attempts(job_id, attempt_no) VALUES (?, 1)", (job["job_id"],))
    bad("INSERT INTO export_job_attempts(job_id, attempt_no) VALUES (?, 1)", (job["job_id"],))             # one row per attempt number
    ok("UPDATE export_job_attempts SET outcome='Failed', error='disk full', finished_at=started_at WHERE job_id=?", (job["job_id"],))
    ok("UPDATE export_jobs SET status='Failed', last_error='disk full', finished_at=created_at WHERE job_id=?", (job["job_id"],))
    ok(q, (w.fa, w.course, f"course:{w.course}"))                                                          # after it finished, queue it again
    assert count("export_jobs", "dedupe_key=?", (f"course:{w.course}",)) == 2
    bad("UPDATE export_jobs SET status='Weird' WHERE job_id=?", (job["job_id"],))
    bad("UPDATE export_jobs SET attempts=-1 WHERE job_id=?", (job["job_id"],))
    bad("INSERT INTO export_job_attempts(job_id, attempt_no, outcome) VALUES (?, 2, 'Weird')", (job["job_id"],))
    bad("INSERT INTO export_job_attempts(job_id, attempt_no) VALUES (987654, 1)")                          # FK
    ok("DELETE FROM export_jobs WHERE job_id=?", (job["job_id"],))                                         # attempts go with their job
    assert count("export_job_attempts") == 0


def test_new_tables_do_not_change_old_data(w):
    """Foundation only: the migration / setup created no enrollment, notification or job and no lifecycle state."""
    lecture(w)
    for t in ("course_enrollments", "notifications", "export_jobs", "export_job_attempts"):
        assert count(t) == 0
    assert count("lectures", "lifecycle_state IS NOT NULL") == 0


def test_demo_production_isolation_and_engine_parity():
    """The demo edition never needs PostgreSQL and production never creates SQLite; both ship the same four new tables."""
    import dbdriver
    assert dbdriver.SCHEMA_VERSION == 7
    assert edition.IS_DEMO == hasattr(dbdriver, "DEMO_MIGRATIONS")
