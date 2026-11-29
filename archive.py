"""Excel attendance archive (Phase 1.3, spec section 4).

* The DATABASE is the source of truth. The files are a derived copy: every refresh REBUILDS both workbooks of a course from the
  database, so a refresh can be repeated at any time (idempotent, no duplicated rows) and lost files can be regenerated.
* Two files per course: Attendance.xlsx (Present) and Absence.xlsx (Absent and 'Left Early'), under
      <ARCHIVE_DIR>/<faculty id>/<year>/<semester>/<course id>-<name>/      (ARCHIVE_DIR is outside the code folder)
  Path parts are built from database ids plus a sanitised name, never from anything a user types in a request.
* Refreshes are queued in the export_jobs outbox by the attendance code (same transaction as the change) and done by a worker:
  `python scripts/export_worker.py` (production) or the background thread started by the app (demo). A failed Excel build
  never undoes attendance: the job is retried with back-off and its error is stored.
* Downloads go through read_file(): server-side permission check + path confinement; nothing is served statically.
"""
import io
import os
import re
import socket
import tempfile
from datetime import timedelta

import config
import db

HEADERS = ["Student Code", "Student Name", "Faculty", "Academic Year", "Section", "Course", "Doctor", "Semester",
           "Lecture No", "Session Type", "Lecture Date", "Status", "Attendance Method", "Recorded At"]
LEC_HEADERS = ["Lecture No", "Session Type", "Group", "Date", "State", "Present", "Absent", "Left Early"]
_RISKY = ("=", "+", "-", "@", "\t", "\r")
BACKOFF_MIN = (1, 5, 15, 60, 180)
STALE_RUNNING_MIN = 10


def _safe_cell(v):
    """Spreadsheet-formula injection: text that starts with = + - @ must not run as a formula."""
    return "'" + v if isinstance(v, str) and v.startswith(_RISKY) else v


def _slug(text, limit=40):
    s = re.sub(r"[^\w\-]+", "_", str(text or ""), flags=re.UNICODE).strip("_")
    return (s or "x")[:limit]


def rel_dir(course):
    return os.path.join(str(course["faculty_id"]), _slug(course["academic_year"]), _slug(course["semester"]),
                        f"{course['course_id']}-{_slug(course['course_name'])}")


def _abs(rel_path):
    """Absolute path of an archive-relative path; refuses anything that would leave ARCHIVE_DIR."""
    base = os.path.realpath(config.ARCHIVE_DIR)
    full = os.path.realpath(os.path.join(base, rel_path))
    if os.path.commonpath([base, full]) != base:
        raise PermissionError("path outside the archive")
    return full


def _label(status, note):
    if status == "Present":
        return "Present"
    return "Left Early" if note == "left_early" else "Absent"


def course_rows(course_id):
    """(course, present_rows, absent_rows, lecture_rows) straight from the database."""
    course = db._row("""SELECT c.*, COALESCE(f.name_en, f.name_ar) AS faculty_name FROM courses c
                        JOIN faculties f ON f.faculty_id = c.faculty_id WHERE c.course_id = ?""", (course_id,))
    if course is None:
        return None, [], [], []
    rows = db._rows(
        """SELECT m.student_code, m.full_name, m.academic_year, r.section_no, m.kind, m.group_label, m.lecture_number, m.lecture_date,
                  m.status, a.note, a.method, a.timestamp AS recorded_at
           FROM v_attendance_matrix m
           JOIN university_roster r ON r.student_code = m.student_code
           LEFT JOIN attendance a ON a.lecture_id = m.lecture_id AND a.student_code = m.student_code
           WHERE m.course_id = ?
           ORDER BY m.kind, m.group_label, m.lecture_number, m.student_code""", (course_id,))
    present, absent = [], []
    for r in rows:
        status = _label(r["status"], r["note"])
        line = [r["student_code"], r["full_name"], course["faculty_name"], r["academic_year"], r["section_no"], course["course_name"],
                course["doctor_name"], course["semester"], r["lecture_number"], r["kind"], r["lecture_date"], status,
                (r["method"] or "code") if status == "Present" else "", str(r["recorded_at"] or "")]
        (present if status == "Present" else absent).append(line)
    lectures = []
    for l in db._rows("""SELECT l.lecture_id, l.lecture_number, l.kind, l.group_label, SUBSTR(CAST(l.date_created AS TEXT), 1, 10) AS d,
                                l.attendance_closed, l.lifecycle_state FROM lectures l WHERE l.course_id = ?
                         ORDER BY l.kind, l.group_label, l.lecture_number""", (course_id,)):
        state = "Cancelled" if l["lifecycle_state"] == "Cancelled" else "Closed" if l["attendance_closed"] else "Open"
        cnt = {"Present": 0, "Absent": 0, "Left Early": 0}
        if state == "Closed":
            for rr in rows:
                if rr["kind"] == l["kind"] and rr["group_label"] == l["group_label"] and rr["lecture_number"] == l["lecture_number"]:
                    cnt[_label(rr["status"], rr["note"])] += 1
        lectures.append([l["lecture_number"], l["kind"], l["group_label"], l["d"], state, cnt["Present"], cnt["Absent"], cnt["Left Early"]])
    return course, present, absent, lectures


def _workbook(sheet_title, lines, lectures):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    ws.append(HEADERS)
    for line in lines:
        ws.append([_safe_cell(v) for v in line])
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for col, width in zip("ABCDEFGHIJKLMN", (14, 26, 22, 16, 9, 26, 22, 12, 11, 12, 13, 12, 18, 20)):
        ws.column_dimensions[col].width = width
    ls = wb.create_sheet("Lectures")
    ls.append(LEC_HEADERS)
    for line in lectures:
        ls.append([_safe_cell(v) for v in line])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _write_atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)                       # readers see the old file or the new file, never half a file
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def build_course(course_id):
    """Rebuild Attendance.xlsx and Absence.xlsx of ONE course and record them in archive_files. Returns {'Attendance': n, 'Absence': n}."""
    course, present, absent, lectures = course_rows(course_id)
    if course is None:
        return {}
    base = rel_dir(course)
    out = {}
    for kind, fname, lines in (("Attendance", "Attendance.xlsx", present), ("Absence", "Absence.xlsx", absent)):
        rel = os.path.join(base, fname)
        _write_atomic(_abs(rel), _workbook(kind, lines, lectures))
        with db.get_conn() as c:
            c.execute("""INSERT INTO archive_files(course_id, kind, rel_path, generated_at, row_count) VALUES (?, ?, ?, ?, ?)
                         ON CONFLICT(course_id, kind) DO UPDATE SET rel_path = excluded.rel_path,
                              generated_at = excluded.generated_at, row_count = excluded.row_count""",
                      (course_id, kind, rel, db._ts(config.now()), len(lines)))
        out[kind] = len(lines)
    return out


# ------------------------------------------------------------------------------------------------------------- the worker
def _claim(c, worker, now):
    c.execute("""UPDATE export_jobs SET status = 'Pending', locked_at = NULL, locked_by = ''
                 WHERE job_type = ? AND status = 'Running' AND locked_at < ?""",
              (db.ARCHIVE_JOB, db._ts(now - timedelta(minutes=STALE_RUNNING_MIN))))        # a worker that died: release its job
    return c.execute(
        """UPDATE export_jobs SET status = 'Running', attempts = attempts + 1, locked_at = ?, locked_by = ?
           WHERE job_id = (SELECT job_id FROM export_jobs WHERE job_type = ? AND status = 'Pending' AND available_at <= ?
                           ORDER BY job_id LIMIT 1) AND status = 'Pending'
           RETURNING job_id, course_id, attempts, max_attempts""",
        (db._ts(now), worker, db.ARCHIVE_JOB, db._ts(now + timedelta(seconds=2)))).fetchone()   # +2 s: the database rounds its own clock


def process_pending(limit=20, worker=None):
    """Run queued refresh jobs (trusted worker context). Returns the number of jobs finished successfully."""
    worker = worker or f"{socket.gethostname()}:{os.getpid()}"
    done = 0
    with db.system_context():
        for _ in range(int(limit)):
            now = config.now()
            with db.get_conn() as c:
                job = _claim(c, worker, now)
                if job is None:
                    return done
                job = dict(job)
                c.execute("INSERT INTO export_job_attempts(job_id, attempt_no, started_at) VALUES (?, ?, ?)",
                          (job["job_id"], job["attempts"], db._ts(now)))
            try:
                build_course(job["course_id"])
                err = ""
            except Exception as exc:                 # noqa: BLE001  - any failure is stored and retried
                err = f"{type(exc).__name__}: {exc}"[:500]
            end = config.now()
            with db.get_conn() as c:
                if not err:
                    c.execute("UPDATE export_jobs SET status = 'Done', finished_at = ?, last_error = '', locked_at = NULL, locked_by = '' "
                              "WHERE job_id = ?", (db._ts(end), job["job_id"]))
                    c.execute("UPDATE export_job_attempts SET finished_at = ?, outcome = 'Succeeded' WHERE job_id = ? AND attempt_no = ?",
                              (db._ts(end), job["job_id"], job["attempts"]))
                    done += 1
                else:
                    final = job["attempts"] >= job["max_attempts"]
                    wait = BACKOFF_MIN[min(job["attempts"] - 1, len(BACKOFF_MIN) - 1)]
                    c.execute("UPDATE export_jobs SET status = ?, last_error = ?, locked_at = NULL, locked_by = '', available_at = ?, "
                              "finished_at = ? WHERE job_id = ?",
                              ("Failed" if final else "Pending", err, db._ts(end + timedelta(minutes=wait)),
                               db._ts(end) if final else None, job["job_id"]))
                    c.execute("UPDATE export_job_attempts SET finished_at = ?, outcome = 'Failed', error = ? WHERE job_id = ? AND attempt_no = ?",
                              (db._ts(end), err, job["job_id"], job["attempts"]))
    return done


def rebuild_all():
    """Queue a refresh for EVERY course (after a restore, or when the archive folder was lost)."""
    with db.system_context(), db.get_conn() as c:
        ids = [r["course_id"] for r in c.execute("SELECT course_id FROM courses").fetchall()]
        for cid in ids:
            db._enqueue_archive(c, cid)
    return len(ids)


# ------------------------------------------------------------------------------------------------------------- downloads
def list_files():
    """The archive files the CURRENT user may see (doctor: own courses; faculty admin / dean: own faculty; admin: the selected faculty)."""
    a = db._require("doctor", "faculty_admin", "dean", "admin")
    rows = db._rows(
        """SELECT f.archive_id, f.kind, f.generated_at, f.row_count, c.course_id, c.course_name, c.academic_year, c.semester, c.doctor_name
           FROM archive_files f JOIN courses c ON c.course_id = f.course_id
           WHERE c.faculty_id = ? AND (? <> 'doctor' OR c.doctor_id = ?)
           ORDER BY c.academic_year, c.semester, c.course_name, f.kind""", (db.scope(), a["role"], a["id"]))
    return rows


def read_file(archive_id):
    """(filename, bytes) or None. The permission check is repeated here on every download (never trust the id from the page)."""
    a = db._require("doctor", "faculty_admin", "dean", "admin")
    try:
        archive_id = int(archive_id)
    except (TypeError, ValueError):
        return None
    f = db._row("""SELECT f.rel_path, f.kind, c.course_id, c.course_name, c.faculty_id, c.doctor_id
                   FROM archive_files f JOIN courses c ON c.course_id = f.course_id WHERE f.archive_id = ?""", (archive_id,))
    if f is None or f["faculty_id"] != db.scope() or (a["role"] == "doctor" and f["doctor_id"] != a["id"]):
        db.log_action(f"{a['role']}#{a['id']}", "archive_download_denied", f"archive:{archive_id}")
        return None
    try:
        with open(_abs(f["rel_path"]), "rb") as fh:
            data = fh.read()
    except (OSError, PermissionError):
        return None
    db.log_action(f"{a['role']}#{a['id']}", "archive_download", f"archive:{archive_id}")
    return f"{_slug(f['course_name'])}_{f['kind']}.xlsx", data


_last_maint = 0.0


def maintenance(every_s=3600):
    """Hourly housekeeping (decision D2): erase location evidence older than 30 days. Safe to call often."""
    global _last_maint
    import time as _t
    if _t.time() - _last_maint < every_s:
        return 0
    _last_maint = _t.time()
    with db.system_context():
        return db.purge_location_evidence()


def start_background_worker(interval_s=20):
    """Demo / single-process use: a daemon thread that runs the queue. Production uses scripts/export_worker.py instead."""
    import threading
    import time as _t

    def loop():
        while True:
            try:
                process_pending()
                maintenance()
            except Exception:                       # noqa: BLE001
                db.log.exception("archive worker pass failed")
            _t.sleep(interval_s)
    t = threading.Thread(target=loop, name="motabaa-archive-worker", daemon=True)
    t.start()
    return t
