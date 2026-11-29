"""dbdriver.py — SQLite connection layer (DEMO edition).

The DEMO edition uses a local SQLite file and can NEVER touch PostgreSQL: it refuses to start when a
PostgreSQL connection string is present in the environment. db.py talks to the database only through:
    acquire()  /  IntegrityError  /  prepare()   (the same three names the PostgreSQL driver offers).
"""
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager

import config

log = logging.getLogger("motabaa.db")

NAME = "sqlite"
SCHEMA_VERSION = 7
IntegrityError = sqlite3.IntegrityError

if sqlite3.sqlite_version_info < (3, 35):          # RETURNING / ON CONFLICT are used throughout
    raise RuntimeError(f"SQLite 3.35+ is required (found {sqlite3.sqlite_version}).")

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.abspath(config.env("DEMO_DB", os.path.join(HERE, "demo_data", "motabaa_demo.db")))
_tl = threading.local()


def _guard():
    """Fail safe: a demo must never be pointed at a real (PostgreSQL) database or at a non-demo file."""
    for name in ("MOTABAA_DATABASE_URL", "DATABASE_URL", "PGHOST", "PGDATABASE"):
        if os.getenv(name):
            raise RuntimeError(f"Refusing to start the DEMO: environment variable {name} is set. "
                               "The demo edition uses its own SQLite file and never touches PostgreSQL.")
    if not DB_PATH.endswith(".db") or os.path.basename(DB_PATH) in ("motabaa.db", "motabaa_faculty.db"):
        raise RuntimeError("The demo database file must be named *_demo.db (never a production file name).")


def _connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    for p in ("PRAGMA foreign_keys = ON", "PRAGMA synchronous = NORMAL", "PRAGMA temp_store = MEMORY"):
        conn.execute(p)
    return conn


def _py(v):
    """numpy scalars (from pandas rows) -> plain Python values."""
    return v.item() if type(v).__module__ == "numpy" and hasattr(v, "item") else v


class Conn:
    """Same tiny interface as the PostgreSQL driver's wrapper: execute() / executemany()."""
    __slots__ = ("raw",)

    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        return self.raw.execute(sql, tuple(_py(p) for p in params))

    def executemany(self, sql, seq):
        return self.raw.executemany(sql, [tuple(_py(p) for p in row) for row in seq])


@contextmanager
def acquire():
    """One transaction on this thread's connection (commit on success, rollback on any error)."""
    raw = getattr(_tl, "conn", None)
    if raw is None:
        raw = _tl.conn = _connect()
    try:
        yield Conn(raw)
        raw.commit()
    except BaseException:
        raw.rollback()
        raise


SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY, description TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS faculties (
    faculty_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name_ar      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name_en      TEXT NOT NULL DEFAULT '',
    years_count  INTEGER NOT NULL DEFAULT 4 CHECK (years_count BETWEEN 1 AND 7),
    email_domain TEXT NOT NULL DEFAULT '',
    latitude     REAL CHECK (latitude  BETWEEN -90  AND 90),
    longitude    REAL CHECK (longitude BETWEEN -180 AND 180),
    radius_m     INTEGER NOT NULL DEFAULT 50 CHECK (radius_m BETWEEN 1 AND 5000),
    notes        TEXT NOT NULL DEFAULT '',
    is_active    INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    CHECK ((latitude IS NULL) = (longitude IS NULL)));
CREATE TABLE IF NOT EXISTS university_roster (
    student_code  TEXT PRIMARY KEY,
    faculty_id    INTEGER NOT NULL REFERENCES faculties(faculty_id) ON DELETE RESTRICT,
    full_name     TEXT NOT NULL,
    faculty_email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    academic_year TEXT NOT NULL,
    department    TEXT NOT NULL,
    study_type    TEXT NOT NULL DEFAULT 'Regular' CHECK (study_type IN ('Regular','Affiliated')),
    section_no    INTEGER NOT NULL DEFAULT 1 CHECK (section_no >= 1));
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    student_code  TEXT UNIQUE REFERENCES university_roster(student_code) ON DELETE RESTRICT,
    email         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('student','doctor','dean','faculty_admin','admin')),
    full_name     TEXT,
    must_change_password INTEGER NOT NULL DEFAULT 0 CHECK (must_change_password IN (0,1)),
    session_epoch INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    staff_code    TEXT,
    title         TEXT,
    specialization TEXT,
    phone         TEXT,
    recovery_email TEXT COLLATE NOCASE,
    faculty_id    INTEGER REFERENCES faculties(faculty_id) ON DELETE RESTRICT,
    CHECK ((role = 'student') = (student_code IS NOT NULL)),
    CHECK ((role = 'admin')   = (faculty_id IS NULL)));
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_staff_code ON users(staff_code) WHERE staff_code IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_recovery   ON users(recovery_email) WHERE recovery_email IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_users_faculty ON users(faculty_id, role);
CREATE TABLE IF NOT EXISTS courses (
    course_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    faculty_id    INTEGER NOT NULL REFERENCES faculties(faculty_id) ON DELETE RESTRICT,
    course_name   TEXT NOT NULL,
    doctor_name   TEXT NOT NULL,
    doctor_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    academic_year TEXT NOT NULL,
    semester      TEXT NOT NULL,
    planned_lectures INTEGER NOT NULL DEFAULT 14 CHECK (planned_lectures > 0));
CREATE INDEX IF NOT EXISTS idx_courses_doctor   ON courses(doctor_id);
CREATE INDEX IF NOT EXISTS idx_courses_fac_year ON courses(faculty_id, academic_year);
CREATE TABLE IF NOT EXISTS lectures (
    lecture_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id         INTEGER NOT NULL REFERENCES courses(course_id) ON DELETE CASCADE,
    kind              TEXT NOT NULL DEFAULT 'Lecture' CHECK (kind IN ('Lecture','Section')),
    group_label       TEXT NOT NULL DEFAULT '',
    lecture_number    INTEGER NOT NULL CHECK (lecture_number > 0),
    topic_covered     TEXT NOT NULL,
    date_created      TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    attendance_closed INTEGER NOT NULL DEFAULT 0 CHECK (attendance_closed IN (0,1)),
    attendance_code   TEXT,
    code_expires_at   TEXT,
    UNIQUE (course_id, kind, group_label, lecture_number));
CREATE INDEX IF NOT EXISTS idx_lectures_closed ON lectures(course_id, attendance_closed, kind);
CREATE TABLE IF NOT EXISTS attendance (
    attendance_id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_code  TEXT NOT NULL REFERENCES university_roster(student_code) ON DELETE RESTRICT,
    lecture_id    INTEGER NOT NULL REFERENCES lectures(lecture_id) ON DELETE CASCADE,
    status        TEXT NOT NULL CHECK (status IN ('Present','Absent')),
    timestamp     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    note          TEXT NOT NULL DEFAULT '',
    UNIQUE (student_code, lecture_id));
CREATE INDEX IF NOT EXISTS idx_att_lecture ON attendance(lecture_id);
CREATE TABLE IF NOT EXISTS attendance_attempts (
    student_code TEXT NOT NULL REFERENCES university_roster(student_code) ON DELETE CASCADE,
    lecture_id   INTEGER NOT NULL REFERENCES lectures(lecture_id) ON DELETE CASCADE,
    fails        INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    PRIMARY KEY (student_code, lecture_id));
CREATE TABLE IF NOT EXISTS private_planner (
    task_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    student_code  TEXT NOT NULL REFERENCES university_roster(student_code) ON DELETE CASCADE,
    task_title    TEXT NOT NULL,
    is_completed  INTEGER NOT NULL DEFAULT 0 CHECK (is_completed IN (0,1)),
    date_created  TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE INDEX IF NOT EXISTS idx_planner_student ON private_planner(student_code);
CREATE TABLE IF NOT EXISTS complaints (
    complaint_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    student_code  TEXT REFERENCES university_roster(student_code) ON DELETE SET NULL,
    type          TEXT NOT NULL,
    content       TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'Pending' CHECK (status IN ('Pending','Under Review','Resolved')),
    timestamp     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    kind          TEXT NOT NULL DEFAULT 'Complaint' CHECK (kind IN ('Complaint','Suggestion')),
    response      TEXT NOT NULL DEFAULT '',
    faculty_id    INTEGER REFERENCES faculties(faculty_id) ON DELETE RESTRICT);
CREATE INDEX IF NOT EXISTS idx_complaints_fac  ON complaints(faculty_id, status);
CREATE INDEX IF NOT EXISTS idx_complaints_stat ON complaints(status);
CREATE TABLE IF NOT EXISTS chat_messages (
    message_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_code   TEXT NOT NULL,
    receiver_code TEXT NOT NULL,
    course_id     INTEGER NOT NULL REFERENCES courses(course_id) ON DELETE CASCADE,
    message_text  TEXT NOT NULL,
    timestamp     TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE INDEX IF NOT EXISTS idx_chat_lookup ON chat_messages(course_id, sender_code, receiver_code);
CREATE TABLE IF NOT EXISTS alerts (
    alert_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id  INTEGER NOT NULL REFERENCES courses(course_id) ON DELETE CASCADE,
    lecture_id INTEGER NOT NULL REFERENCES lectures(lecture_id) ON DELETE CASCADE,
    alert_type TEXT NOT NULL DEFAULT 'quiz',
    priority   TEXT NOT NULL DEFAULT 'high',
    timestamp  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (lecture_id, alert_type));
CREATE INDEX IF NOT EXISTS idx_alerts_course ON alerts(course_id);
CREATE TABLE IF NOT EXISTS course_settings (
    course_id INTEGER PRIMARY KEY REFERENCES courses(course_id) ON DELETE CASCADE,
    chat_open INTEGER NOT NULL DEFAULT 1 CHECK (chat_open IN (0,1)));
CREATE TABLE IF NOT EXISTS assignments (
    assignment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id     INTEGER NOT NULL REFERENCES courses(course_id) ON DELETE CASCADE,
    doctor_id     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    kind          TEXT NOT NULL CHECK (kind IN ('Quiz','Project')),
    title         TEXT NOT NULL,
    description   TEXT NOT NULL DEFAULT '',
    link          TEXT NOT NULL DEFAULT '',
    due_at        TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE INDEX IF NOT EXISTS idx_assign_course ON assignments(course_id, due_at);
CREATE TABLE IF NOT EXISTS halls (
    hall_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    faculty_id INTEGER NOT NULL REFERENCES faculties(faculty_id) ON DELETE RESTRICT,
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'Amphitheater' CHECK (kind IN ('Amphitheater','Section Room')),
    capacity   INTEGER NOT NULL DEFAULT 0 CHECK (capacity >= 0),
    latitude   REAL CHECK (latitude  BETWEEN -90  AND 90),
    longitude  REAL CHECK (longitude BETWEEN -180 AND 180),
    radius_m   INTEGER NOT NULL DEFAULT 30 CHECK (radius_m BETWEEN 1 AND 5000),
    UNIQUE (faculty_id, name),
    CHECK ((latitude IS NULL) = (longitude IS NULL)));
CREATE INDEX IF NOT EXISTS idx_halls_faculty ON halls(faculty_id);
CREATE TABLE IF NOT EXISTS schedule (
    slot_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id    INTEGER NOT NULL REFERENCES courses(course_id) ON DELETE CASCADE,
    hall_id      INTEGER NOT NULL REFERENCES halls(hall_id) ON DELETE RESTRICT,
    session_type TEXT NOT NULL CHECK (session_type IN ('Lecture','Section')),
    group_label  TEXT NOT NULL DEFAULT '',
    day_of_week  INTEGER NOT NULL CHECK (day_of_week BETWEEN 0 AND 6),
    start_time   TEXT NOT NULL CHECK (length(start_time) = 5),
    end_time     TEXT NOT NULL CHECK (length(end_time) = 5),
    CHECK (start_time < end_time));
CREATE INDEX IF NOT EXISTS idx_schedule_hall   ON schedule(hall_id, day_of_week);
CREATE INDEX IF NOT EXISTS idx_schedule_course ON schedule(course_id);
CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    target     TEXT NOT NULL DEFAULT '',
    timestamp  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    faculty_id INTEGER);
CREATE INDEX IF NOT EXISTS idx_audit_fac ON audit_log(faculty_id, id);
CREATE TABLE IF NOT EXISTS password_resets (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    code_hash  TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    used       INTEGER NOT NULL DEFAULT 0 CHECK (used IN (0,1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE INDEX IF NOT EXISTS idx_resets_user ON password_resets(user_id, created_at);
CREATE TABLE IF NOT EXISTS activation_codes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    student_code TEXT NOT NULL REFERENCES university_roster(student_code) ON DELETE CASCADE,
    code_hash    TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    used         INTEGER NOT NULL DEFAULT 0 CHECK (used IN (0,1)),
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE INDEX IF NOT EXISTS idx_activation_student ON activation_codes(student_code, created_at);
CREATE TABLE IF NOT EXISTS login_attempts (
    key          TEXT PRIMARY KEY,
    fails        INTEGER NOT NULL DEFAULT 0,
    locks        INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    updated_at   TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_roster_year_dept ON university_roster(academic_year, department);
CREATE INDEX IF NOT EXISTS idx_roster_section   ON university_roster(academic_year, section_no);
CREATE INDEX IF NOT EXISTS idx_roster_fac_year  ON university_roster(faculty_id, academic_year);
INSERT OR IGNORE INTO schema_version(version, description) VALUES (1, 'initial demo schema');
"""

# Views hold no data. They are (re)created AFTER the upgrade ladder on every start, so a changed definition always reaches old
# demo databases and a view can reference columns added by a migration.
VIEWS = """
DROP VIEW IF EXISTS v_attendance_matrix;
CREATE VIEW v_attendance_matrix AS
SELECT r.student_code, r.full_name, r.department, r.academic_year, r.study_type, c.faculty_id,
       c.course_id, c.course_name, l.kind, l.group_label,
       l.lecture_id, l.lecture_number,
       SUBSTR(CAST(l.date_created AS TEXT), 1, 10) AS lecture_date,
       COALESCE(a.status, 'Absent')                AS status
FROM courses c
JOIN university_roster r ON r.academic_year = c.academic_year AND r.faculty_id = c.faculty_id
JOIN lectures l          ON l.course_id = c.course_id AND l.attendance_closed = 1
                        AND l.lifecycle_state IS NOT 'Cancelled'
                        AND (l.kind = 'Lecture' OR l.group_label = CAST(r.section_no AS TEXT))
LEFT JOIN attendance a   ON a.lecture_id = l.lecture_id AND a.student_code = r.student_code;
DROP VIEW IF EXISTS v_lecture_state;
CREATE VIEW v_lecture_state AS
SELECT lecture_id, course_id, kind, group_label, lecture_number, scheduled_start, scheduled_end,
       COALESCE(lifecycle_state, CASE WHEN attendance_closed = 1 THEN 'Closed' ELSE 'Open' END) AS effective_state,
       (lifecycle_state IS NULL) AS is_legacy
FROM lectures;
"""


DEMO_MIGRATIONS = {
    2: ("audit_log append-only + course doctor must belong to the course faculty", """
BEGIN;
-- audit trail: no edits, deletes only by the retention job (db.purge_audit sets settings.audit_purge for its transaction)
CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_update BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only: rows cannot be modified'); END;
CREATE TRIGGER IF NOT EXISTS trg_audit_log_no_delete BEFORE DELETE ON audit_log
WHEN NOT EXISTS (SELECT 1 FROM settings WHERE key = 'audit_purge' AND value = '1')
BEGIN SELECT RAISE(ABORT, 'audit_log rows can only be removed by the retention job'); END;
-- PostgreSQL enforces this with a composite foreign key (doctor_id, faculty_id) -> users(id, faculty_id); SQLite cannot SET NULL
-- on ONE column of a composite key, so the same rule is enforced with triggers (same observable behaviour: IntegrityError).
CREATE TRIGGER IF NOT EXISTS trg_courses_doctor_same_faculty_ins BEFORE INSERT ON courses
WHEN NEW.doctor_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM users WHERE id = NEW.doctor_id AND faculty_id = NEW.faculty_id)
BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed: the doctor must belong to the course faculty'); END;
CREATE TRIGGER IF NOT EXISTS trg_courses_doctor_same_faculty_upd BEFORE UPDATE OF doctor_id, faculty_id ON courses
WHEN NEW.doctor_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM users WHERE id = NEW.doctor_id AND faculty_id = NEW.faculty_id)
BEGIN SELECT RAISE(ABORT, 'FOREIGN KEY constraint failed: the doctor must belong to the course faculty'); END;
INSERT INTO schema_version(version, description) VALUES (2, 'audit_log append-only + course doctor faculty guard');
COMMIT;
"""),
    3: ("audit_log protection by privileges (PostgreSQL-only measure; no structural change in SQLite)", """
BEGIN;
-- In PRODUCTION migration 003 removes the application role's UPDATE/DELETE on audit_log and moves retention to a separate role.
-- SQLite has no roles and the demo has a single local user, so there is nothing structural to change; the version number stays in
-- lock-step with the PostgreSQL schema (the schema contract compares both engines at the same version).
INSERT INTO schema_version(version, description) VALUES (3, 'audit_log protected by privileges (PostgreSQL); demo: no structural change');
COMMIT;
"""),
    4: ("foundation: course_enrollments, lecture lifecycle, notifications, export outbox", """
BEGIN;
CREATE TABLE course_enrollments (
    enrollment_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    student_code         TEXT NOT NULL REFERENCES university_roster(student_code) ON DELETE RESTRICT,
    course_id            INTEGER NOT NULL REFERENCES courses(course_id) ON DELETE RESTRICT,
    status               TEXT NOT NULL DEFAULT 'Active' CHECK (status IN ('Active','Cancelled','Completed')),
    started_at           TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    ended_at             TEXT,
    enrolled_by_user_id  INTEGER REFERENCES users(id) ON DELETE SET NULL,
    cancelled_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    cancel_reason        TEXT NOT NULL DEFAULT '',
    CHECK ((status = 'Active') = (ended_at IS NULL)),
    CHECK (ended_at IS NULL OR ended_at >= started_at),
    CHECK (status = 'Cancelled' OR (cancelled_by_user_id IS NULL AND cancel_reason = '')));
CREATE UNIQUE INDEX uq_enrollment_active ON course_enrollments(student_code, course_id) WHERE status = 'Active';
CREATE INDEX idx_enroll_course  ON course_enrollments(course_id, status);
CREATE INDEX idx_enroll_student ON course_enrollments(student_code, status);
CREATE TRIGGER trg_course_enrollments_no_delete BEFORE DELETE ON course_enrollments
BEGIN SELECT RAISE(ABORT, 'course_enrollments keeps history: cancel the enrollment instead of deleting it'); END;
CREATE TRIGGER trg_course_enrollments_immutable BEFORE UPDATE ON course_enrollments
WHEN NEW.student_code <> OLD.student_code OR NEW.course_id <> OLD.course_id OR NEW.started_at <> OLD.started_at
BEGIN SELECT RAISE(ABORT, 'course_enrollments: student, course and start time of an enrollment cannot be changed'); END;
CREATE TRIGGER trg_course_enrollments_same_faculty BEFORE INSERT ON course_enrollments
WHEN (SELECT faculty_id FROM university_roster WHERE student_code = NEW.student_code) IS NOT (SELECT faculty_id FROM courses WHERE course_id = NEW.course_id)
BEGIN SELECT RAISE(ABORT, 'course_enrollments: the student and the course must belong to the same faculty'); END;

-- lecture lifecycle: NULL lifecycle_state = legacy lecture, state derived from attendance_closed (never rewritten)
ALTER TABLE lectures ADD COLUMN lifecycle_state TEXT
    CHECK (lifecycle_state IS NULL OR lifecycle_state IN ('Scheduled','Open','Closed','Cancelled'))
    CHECK (lifecycle_state IS NULL OR ((lifecycle_state IN ('Scheduled','Open')) = (attendance_closed = 0)));
ALTER TABLE lectures ADD COLUMN scheduled_start TEXT;
ALTER TABLE lectures ADD COLUMN scheduled_end TEXT CHECK (scheduled_end IS NULL OR scheduled_start IS NULL OR scheduled_end > scheduled_start);
ALTER TABLE lectures ADD COLUMN cancelled_at TEXT CHECK (cancelled_at IS NULL OR lifecycle_state = 'Cancelled');
ALTER TABLE lectures ADD COLUMN cancel_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE lectures ADD COLUMN cancelled_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
CREATE INDEX idx_lectures_lifecycle ON lectures(lifecycle_state, scheduled_start) WHERE lifecycle_state IS NOT NULL;

CREATE TABLE notifications (
    notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_code    TEXT NOT NULL REFERENCES university_roster(student_code) ON DELETE CASCADE,
    event_type      TEXT NOT NULL,
    event_ref       TEXT NOT NULL DEFAULT '',
    dedupe_key      TEXT NOT NULL,
    payload         TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    read_at         TEXT,
    UNIQUE (student_code, dedupe_key),
    CHECK (read_at IS NULL OR read_at >= created_at));
CREATE INDEX idx_notifications_student ON notifications(student_code, read_at, notification_id);

CREATE TABLE export_jobs (
    job_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    job_type     TEXT NOT NULL,
    faculty_id   INTEGER REFERENCES faculties(faculty_id) ON DELETE RESTRICT,
    course_id    INTEGER REFERENCES courses(course_id) ON DELETE CASCADE,
    dedupe_key   TEXT NOT NULL,
    payload      TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'Pending' CHECK (status IN ('Pending','Running','Done','Failed')),
    attempts     INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts >= 1),
    last_error   TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    available_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    locked_at    TEXT,
    locked_by    TEXT NOT NULL DEFAULT '',
    finished_at  TEXT);
CREATE UNIQUE INDEX uq_export_jobs_open ON export_jobs(job_type, dedupe_key) WHERE status IN ('Pending','Running');
CREATE INDEX idx_export_jobs_queue ON export_jobs(status, available_at, job_id);
CREATE TABLE export_job_attempts (
    attempt_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES export_jobs(job_id) ON DELETE CASCADE,
    attempt_no  INTEGER NOT NULL CHECK (attempt_no >= 1),
    started_at  TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    finished_at TEXT,
    outcome     TEXT NOT NULL DEFAULT 'Started' CHECK (outcome IN ('Started','Succeeded','Failed')),
    error       TEXT NOT NULL DEFAULT '',
    UNIQUE (job_id, attempt_no));
INSERT INTO schema_version(version, description) VALUES (4, 'foundation: course_enrollments, lecture lifecycle, notifications, export outbox');
COMMIT;
"""),
    5: ("audit retention check (PostgreSQL-only measure; no structural change in SQLite)", """
BEGIN;
-- In PRODUCTION migration 005 makes audit_log DELETE depend on the original session user (motabaa_retention). SQLite has no roles,
-- so nothing changes here; the version number stays in lock-step with PostgreSQL.
INSERT INTO schema_version(version, description) VALUES (5, 'audit retention session check (PostgreSQL); demo: no structural change');
COMMIT;
"""),
    6: ("rotating attendance code: lectures.code_secret; old static codes are wiped", """
BEGIN;
ALTER TABLE lectures ADD COLUMN code_secret TEXT;
-- the old plain-text, doctor-chosen codes must stop working: clear them and any window that belonged to them
UPDATE lectures SET attendance_code = NULL, code_expires_at = NULL;
INSERT INTO schema_version(version, description) VALUES (6, 'rotating attendance code: lectures.code_secret; old static codes wiped');
COMMIT;
"""),
    7: ("phase 1.3: attendance method/evidence, manual requests + doctor pin, qr challenges, archive index, soft delete", """
BEGIN;
ALTER TABLE attendance ADD COLUMN method TEXT NOT NULL DEFAULT 'code' CHECK (method IN ('code','qr','manual'));
ALTER TABLE attendance ADD COLUMN accuracy_m INTEGER CHECK (accuracy_m IS NULL OR accuracy_m >= 0);
ALTER TABLE attendance ADD COLUMN distance_m INTEGER CHECK (distance_m IS NULL OR distance_m >= 0);
ALTER TABLE attendance ADD COLUMN decided_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE attendance ADD COLUMN decided_at TEXT;
ALTER TABLE attendance ADD COLUMN area_cell TEXT CHECK (area_cell IS NULL OR length(area_cell) <= 24);
ALTER TABLE lectures ADD COLUMN headcount INTEGER CHECK (headcount IS NULL OR headcount BETWEEN 0 AND 5000);
CREATE TABLE doctor_pins (
    user_id      INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    pin_hash     TEXT NOT NULL,
    fails        INTEGER NOT NULL DEFAULT 0 CHECK (fails >= 0),
    locked_until TEXT,
    set_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')));
CREATE TABLE attendance_requests (
    request_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    student_code       TEXT NOT NULL REFERENCES university_roster(student_code) ON DELETE CASCADE,
    lecture_id         INTEGER NOT NULL REFERENCES lectures(lecture_id) ON DELETE CASCADE,
    reason             TEXT NOT NULL CHECK (length(reason) BETWEEN 3 AND 300),
    state              TEXT NOT NULL DEFAULT 'Pending' CHECK (state IN ('Pending','Approved','Rejected','Cancelled')),
    created_at         TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    decided_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    decided_at         TEXT,
    decision_note      TEXT NOT NULL DEFAULT '');
CREATE UNIQUE INDEX uq_att_request_open ON attendance_requests(student_code, lecture_id) WHERE state = 'Pending';
CREATE INDEX idx_att_request_lecture ON attendance_requests(lecture_id, state);
CREATE TABLE qr_challenges (
    challenge_id INTEGER PRIMARY KEY AUTOINCREMENT,
    lecture_id   INTEGER NOT NULL REFERENCES lectures(lecture_id) ON DELETE CASCADE,
    student_code TEXT NOT NULL REFERENCES university_roster(student_code) ON DELETE CASCADE,
    nonce_hash   TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    expires_at   TEXT NOT NULL,
    consumed_at  TEXT);
CREATE INDEX idx_qr_challenge_student ON qr_challenges(student_code, lecture_id, consumed_at);
CREATE TABLE archive_files (
    archive_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    course_id    INTEGER NOT NULL REFERENCES courses(course_id) ON DELETE CASCADE,
    kind         TEXT NOT NULL CHECK (kind IN ('Attendance','Absence')),
    rel_path     TEXT NOT NULL,
    generated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    row_count    INTEGER NOT NULL DEFAULT 0 CHECK (row_count >= 0),
    UNIQUE (course_id, kind));
ALTER TABLE courses ADD COLUMN archived_at TEXT;
ALTER TABLE halls   ADD COLUMN archived_at TEXT;
ALTER TABLE users   ADD COLUMN disabled_at TEXT;
CREATE TRIGGER trg_courses_keep_attendance BEFORE DELETE ON courses
WHEN EXISTS (SELECT 1 FROM lectures l JOIN attendance a ON a.lecture_id = l.lecture_id WHERE l.course_id = OLD.course_id)
BEGIN SELECT RAISE(ABORT, 'a course with attendance records cannot be deleted: archive it instead (courses.archived_at)'); END;
INSERT INTO schema_version(version, description) VALUES (7, 'phase 1.3: attendance method/evidence, manual requests + doctor pin, qr challenges, archive index, soft delete');
COMMIT;
"""),
}


def _upgrade(conn):
    """Bring a demo database to SCHEMA_VERSION (the base schema is version 1; DEMO_MIGRATIONS lists the later steps).
    Refuses a database that is NEWER than this code. Demo data is disposable, but we still never silently run with a
    structure the code does not expect."""
    have = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    if have is None:
        raise RuntimeError("The demo database has no schema version row: delete demo_data/motabaa_demo.db and start again.")
    if have > SCHEMA_VERSION:
        raise RuntimeError(f"The demo database is schema v{have} but this code only knows v{SCHEMA_VERSION}. "
                           "Use the matching code version, or delete demo_data/motabaa_demo.db to start fresh.")
    for v in range(have + 1, SCHEMA_VERSION + 1):
        desc, sql = DEMO_MIGRATIONS[v]
        log.info("Upgrading the demo database to schema v%s: %s", v, desc)
        conn.executescript(sql)
    return SCHEMA_VERSION


def prepare():
    """Create the demo database on first start (SQLite, WAL), mark it as a DEMO database, and upgrade it to this code's schema version."""
    _guard()
    conn = _connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")      # readers never block the writer; persists in the file
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('demo_edition', '1')")
        conn.commit()
        _upgrade(conn)
        conn.executescript(VIEWS)
        conn.commit()
    finally:
        conn.close()
    log.info("SQLite demo database ready: %s", DB_PATH)
