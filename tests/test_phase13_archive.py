"""Phase 1.3: Excel archive (outbox -> worker -> Attendance.xlsx / Absence.xlsx), idempotency, retries, downloads and isolation."""
import os

import pytest
from openpyxl import load_workbook

import archive
import config
import db
from conftest import World, PW


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ARCHIVE_DIR", str(tmp_path / "archive"))
    db._audit_seen.clear()
    return World()


def _sys(f):
    db.set_scope(f)
    db._local.actor = db._SYSTEM


def _as(uid, f):
    db.set_scope(f)
    db._local.actor = uid


def _close_with(w, present=("1001",), number=1):
    _sys(w.fa)
    lid, _ = db.upsert_session(w.course, "Lecture", "", number, "t", w.dr1)
    with db.get_conn() as c:
        for code in present:
            c.execute("INSERT INTO attendance(student_code, lecture_id, status, method) VALUES (?, ?, 'Present', 'code')", (code, lid))
    db.close_lecture(lid, w.dr1)
    return lid


def _sheet(path, name=None):
    wb = load_workbook(path)
    ws = wb[name] if name else wb.worksheets[0]
    return [[c for c in r] for r in ws.iter_rows(values_only=True)]


def _files(w):
    _sys(w.fa)
    return {r["kind"]: r for r in db._rows("SELECT archive_id, kind, rel_path, row_count FROM archive_files WHERE course_id = ?", (w.course,))}


def _path(rel):
    return os.path.join(config.ARCHIVE_DIR, rel)


def test_files_are_built_from_the_database_and_live_outside_the_code_folder(w):
    _close_with(w, present=("1001", "1002"))
    assert archive.process_pending() == 1
    f = _files(w)
    code_dir = os.path.dirname(os.path.abspath(archive.__file__))
    assert not os.path.abspath(config.ARCHIVE_DIR).startswith(code_dir)
    att, ab = _sheet(_path(f["Attendance"]["rel_path"])), _sheet(_path(f["Absence"]["rel_path"]))
    assert att[0] == archive.HEADERS and {r[0] for r in att[1:]} == {"1001", "1002"} and all(r[11] == "Present" and r[12] == "code" for r in att[1:])
    assert {r[0] for r in ab[1:]} == {"1003", "1004"} and all(r[11] == "Absent" for r in ab[1:])
    assert att[1][5] == "Accounting 1" and att[1][6] == "Dr One" and att[1][9] == "Lecture"
    lec = _sheet(_path(f["Attendance"]["rel_path"]), "Lectures")
    assert lec[1][4] == "Closed" and lec[1][5] == 2 and lec[1][6] == 2


def test_refresh_is_idempotent_and_rebuilds_lost_files(w):
    _close_with(w)
    archive.process_pending()
    f = _files(w)
    before = _sheet(_path(f["Attendance"]["rel_path"]))
    os.unlink(_path(f["Attendance"]["rel_path"]))
    _sys(w.fa)
    assert db.request_archive_refresh(w.course) == "ok" and db.request_archive_refresh(w.course) == "ok"
    assert len(db._rows("SELECT 1 FROM export_jobs WHERE status = 'Pending'")) == 1          # queued once
    assert archive.process_pending() == 1
    assert _sheet(_path(f["Attendance"]["rel_path"])) == before                                # same content, no duplicated rows
    archive.build_course(w.course)
    assert _sheet(_path(f["Attendance"]["rel_path"])) == before


def test_double_close_makes_no_duplicates(w):
    lid = _close_with(w)
    db.close_lecture(lid, w.dr1)
    archive.process_pending()
    archive.process_pending()
    f = _files(w)
    assert len(_sheet(_path(f["Attendance"]["rel_path"]))) == 2 and len(_sheet(_path(f["Absence"]["rel_path"]))) == 4


def test_left_early_and_cancelled_lectures(w):
    _sys(w.fa)
    lid = _close_with(w, present=("1001",), number=1)
    _as(w.dr1, w.fa)
    lid2, _ = db.upsert_session(w.course, "Lecture", "", 2, "t", w.dr1)
    assert db.cancel_lecture(lid2, "ظرف طارئ") == "ok"
    _sys(w.fa)
    with db.get_conn() as c:
        c.execute("UPDATE attendance SET status = 'Absent', note = 'left_early' WHERE student_code = '1001' AND lecture_id = ?", (lid,))
    with db.get_conn() as c:
        db._enqueue_archive(c, w.course)
    archive.process_pending()
    f = _files(w)
    ab = _sheet(_path(f["Absence"]["rel_path"]))
    assert [r[11] for r in ab[1:] if r[0] == "1001"] == ["Left Early"]
    assert all(r[8] == 1 for r in ab[1:])                                  # nothing from the cancelled lecture 2
    lec = {r[0]: r for r in _sheet(_path(f["Attendance"]["rel_path"]), "Lectures")[1:]}
    assert lec[2][4] == "Cancelled" and lec[1][7] == 1


def test_manual_method_is_recorded_and_moves_student_between_files(w):
    lid = _close_with(w, present=())
    _as(w.dr1, w.fa)
    assert db.set_doctor_pin(PW, "483920") == "ok"
    _sys(w.fa)
    db.request_manual_attendance("1001", lid, "كنت في القاعة")
    rid = db._row("SELECT request_id AS r FROM attendance_requests")["r"]
    archive.process_pending()
    f = _files(w)
    assert "1001" in {r[0] for r in _sheet(_path(f["Absence"]["rel_path"]))[1:]}
    _as(w.dr1, w.fa)
    assert db.approve_manual_request(rid, "483920") == "ok"
    assert archive.process_pending() == 1
    att = _sheet(_path(f["Attendance"]["rel_path"]))
    ab = _sheet(_path(f["Absence"]["rel_path"]))
    assert [r[12] for r in att[1:] if r[0] == "1001"] == ["manual"]
    assert "1001" not in {r[0] for r in ab[1:]}


def test_formula_injection_is_neutralised(w):
    _sys(w.fa)
    with db.get_conn() as c:
        c.execute("UPDATE university_roster SET full_name = '=HYPERLINK(\"http://x\")' WHERE student_code = '1001'")
    _close_with(w, present=("1001",))
    archive.process_pending()
    att = _sheet(_path(_files(w)["Attendance"]["rel_path"]))
    assert att[1][1].startswith("'=")


def test_failure_is_retried_with_backoff_and_never_undoes_attendance(w, monkeypatch):
    lid = _close_with(w)
    def boom(course_id):
        raise OSError("disk full")
    monkeypatch.setattr(archive, "build_course", boom)
    assert archive.process_pending() == 0
    _sys(w.fa)
    j = db._row("SELECT status, attempts, last_error FROM export_jobs")
    assert j["status"] == "Pending" and j["attempts"] == 1 and "disk full" in j["last_error"]
    assert db._row("SELECT COUNT(*) AS n FROM attendance WHERE lecture_id = ?", (lid,))["n"] == 4        # attendance is untouched
    assert archive.process_pending() == 0                                                                 # back-off: not due yet
    with db.get_conn() as c:
        c.execute("UPDATE export_jobs SET available_at = '2000-01-01 00:00:00'")
    monkeypatch.undo()
    monkeypatch.setattr(config, "ARCHIVE_DIR", config.ARCHIVE_DIR)
    assert archive.process_pending() == 1
    assert db._row("SELECT status FROM export_jobs")["status"] == "Done"
    assert [r["outcome"] for r in db._rows("SELECT outcome FROM export_job_attempts ORDER BY attempt_no")] == ["Failed", "Succeeded"]


def test_job_fails_for_good_after_max_attempts(w, monkeypatch):
    _close_with(w)
    monkeypatch.setattr(archive, "build_course", lambda cid: (_ for _ in ()).throw(RuntimeError("x")))
    for _ in range(5):
        archive.process_pending()
        with db.get_conn() as c:
            c.execute("UPDATE export_jobs SET available_at = '2000-01-01 00:00:00' WHERE status = 'Pending'")
    assert db._row("SELECT status, attempts FROM export_jobs") == {"status": "Failed", "attempts": 5}


def test_download_permissions_and_idor(w):
    _close_with(w)
    archive.process_pending()
    f = _files(w)
    aid = f["Attendance"]["archive_id"]
    _as(w.dr1, w.fa)
    name, data = archive.read_file(aid)
    assert name.endswith("_Attendance.xlsx") and data[:2] == b"PK"
    assert [r["kind"] for r in archive.list_files()] == ["Absence", "Attendance"]
    _as(w.dr2, w.fa)                                                      # another doctor of the same faculty
    assert archive.read_file(aid) is None and archive.list_files() == []
    _sys(w.fb)                                                            # another faculty
    assert archive.read_file(aid) is None                                 # a different faculty scope never sees it
    db.create_staff("fa@b.edu", "B Admin", PW, "faculty_admin", must_change=False)
    uid = db._row("SELECT id FROM users WHERE email = 'fa@b.edu'")["id"]
    _as(uid, w.fb)
    assert archive.read_file(aid) is None                                 # IDOR: another college's file id
    assert archive.read_file("1 OR 1=1") is None and archive.read_file(99999) is None


def test_path_is_confined_to_the_archive_folder(w):
    with pytest.raises(PermissionError):
        archive._abs("../../etc/passwd")
    assert ".." not in archive.rel_dir({"faculty_id": 1, "academic_year": "../x", "semester": "a/b", "course_id": 3, "course_name": "../../etc"})


def test_large_course_builds(w):
    _sys(w.fa)
    lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    with db.get_conn() as c:
        for i in range(2000):
            c.execute("INSERT INTO university_roster(student_code, full_name, faculty_email, academic_year, department, study_type, section_no, faculty_id) "
                      "VALUES (?, ?, ?, ?, 'D', 'Regular', 1, ?)", (f"9{i:05d}", f"Student {i}", f"s{i}@a.edu", w.y1, w.fa))
    db.close_lecture(lid, w.dr1)
    assert archive.process_pending() == 1
    assert len(_sheet(_path(_files(w)["Absence"]["rel_path"]))) == 2005
