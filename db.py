"""db.py — data layer for Motabaa (identical in the PRODUCTION and DEMO editions).

The database engine is hidden behind dbdriver.py (production and demo use different engines).
Rules followed everywhere in this file:
  * ALL SQL uses ? placeholders (never string formatting of user input) -> no SQL injection. The few
    f-strings only join constant fragments defined in this file.
  * Portable SQL only (CASE instead of SUM(bool), RETURNING, ON CONFLICT, CAST) so ONE file serves both editions.
  * Faculty isolation is FAIL-CLOSED: a query that needs a faculty raises ScopeError when none was selected.
  * Every write that belongs to a doctor/student checks ownership here, not only in the UI.
  * This module does not import streamlit, so it can be tested on its own.
"""
import json
import math
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import timedelta

import bcrypt
import pandas as pd
from geopy.distance import geodesic

import config
import dbdriver
import edition

log = logging.getLogger("motabaa.db")
IntegrityError = dbdriver.IntegrityError
FMT = "%Y-%m-%d %H:%M:%S"
_EMAIL_ANY = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_RESERVED_CODE = re.compile(r"^(DR|DN|FA|AD)\d+$", re.IGNORECASE)   # chat/staff identities: never a student code


def _ts(dt=None) -> str:
    return (dt or config.now()).strftime(FMT)


# bcrypt is CPU-heavy but releases the GIL: allow at most one hash per CPU core at a time, so a login
# storm queues up instead of starving every other request.
_BCRYPT_SLOTS = threading.BoundedSemaphore(max(1, os.cpu_count() or 1))
_DUMMY_HASH = bcrypt.hashpw(b"dummy", bcrypt.gensalt(rounds=config.BCRYPT_ROUNDS))  # equalises login timing

# ----------------------------------------------------------------------------
# Connection + faculty scope
# ----------------------------------------------------------------------------
_local = threading.local()


class ScopeError(RuntimeError):
    """A faculty-owned query ran without a faculty selected (fail-closed isolation)."""


def set_scope(faculty_id):
    """Faculty all following queries of this thread are limited to. None = deliberately EVERY faculty
    (nothing in the application uses it; kept for scripts and tests)."""
    _local.fid = int(faculty_id) if faculty_id else None


def clear_scope():
    """Forget the faculty (app.py calls this at the start of EVERY rerun)."""
    if hasattr(_local, "fid"):
        del _local.fid


def scope():
    if not hasattr(_local, "fid"):
        raise ScopeError("no faculty selected for this request")
    return _local.fid


def _peek_scope():
    """The current faculty or None — never raises (audit log, optional context)."""
    return getattr(_local, "fid", None)


def _sc():
    """(fid, fid) — the two parameters of `(? IS NULL OR col = ?)`. Raises when no faculty was selected."""
    f = scope()
    return (f, f)


# ----------------------------------------------------------------------------
# Authenticated ACTOR (Phase 1). Authorisation no longer trusts a role string handed in by the caller.
#   * app.py calls set_actor(user) on EVERY rerun, right after it re-validated the session against the database
#     (and clear_actor() at the start of every rerun, like clear_scope()).
#   * The actor is stored as a user id only. Every guard RE-READS that user's CURRENT role and faculty from the database,
#     so a forged / stale role claim, a demoted account or a disabled faculty cannot be used.
#   * No actor at all  ->  everything privileged is REFUSED (there is no "admin by default" any more).
#   * Trusted scripts (scripts/create_admin.py) and the test-suite use the explicit system_context(); the web application never does.
# ----------------------------------------------------------------------------
class PermissionDenied(RuntimeError):
    """A privileged operation was attempted without the required (verified) role / faculty."""


_SYSTEM = "system"


def set_actor(user):
    """Remember WHO is acting (the authenticated session user, a dict with an 'id'). Only the id is kept."""
    _local.actor = int(user["id"]) if user and user.get("id") is not None else None


def clear_actor():
    if hasattr(_local, "actor"):
        del _local.actor


@contextmanager
def system_context():
    """Explicit trusted-script mode (maintenance scripts, tests). Never used by app.py (a test enforces it)."""
    prev = getattr(_local, "actor", None)
    _local.actor = _SYSTEM
    try:
        yield
    finally:
        _local.actor = prev


def current_actor():
    """The VERIFIED actor {'id', 'role', 'faculty_id'} read from the database now, {'role': 'system'} in system_context(), or None."""
    a = getattr(_local, "actor", None)
    if a == _SYSTEM:
        return {"id": None, "role": _SYSTEM, "faculty_id": None}
    if not isinstance(a, int):
        return None
    r = _row("SELECT u.id, u.role, u.faculty_id FROM users u LEFT JOIN faculties f ON f.faculty_id = u.faculty_id "
             "WHERE u.id = ? AND u.disabled_at IS NULL AND (u.role = 'admin' OR f.is_active = 1)", (a,))
    return dict(r) if r else None


def _verified_role(claimed=None):
    """Role of the verified actor, or None (= deny). `claimed` (an old-style actor_role argument) can only AGREE with the
    verified role, it can never grant anything."""
    a = current_actor()
    if a is None or (claimed is not None and claimed != a["role"] and a["role"] != _SYSTEM):
        return None
    return a["role"]


def _require(*roles):
    """Raise PermissionDenied unless the verified actor has one of `roles` (or is a trusted system context). A faculty-level actor
    (faculty_admin, dean, doctor, student) may only work inside ITS OWN faculty: the request scope must equal the actor's faculty."""
    a = current_actor()
    if a is None:
        raise PermissionDenied("no authenticated actor")
    if a["role"] == _SYSTEM:
        return a
    if a["role"] not in roles:
        raise PermissionDenied(f"role {a['role']!r} may not do this")
    if a["role"] != "admin" and _peek_scope() != a["faculty_id"]:
        raise PermissionDenied("the actor does not belong to the selected faculty")
    return a


_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")


def clean_digits(value) -> str:
    """Arabic-Indic / Persian digits -> 0-9, so codes typed on an Arabic keyboard work."""
    return str(value if value is not None else "").translate(_DIGITS)


@contextmanager
def get_conn():
    """This thread's transaction. Nested use is safe (only the outermost block commits / rolls back)."""
    conn = getattr(_local, "conn", None)
    if conn is not None:
        yield conn
        return
    with dbdriver.acquire() as conn:
        _local.conn = conn
        try:
            yield conn
        finally:
            _local.conn = None


_CACHE: dict = {}      # per PROCESS: with several processes a change shows up everywhere within the TTL (15-30 s)


def _cached(key, ttl, fn):
    """Tiny per-process cache for rarely-changing data (faculties, university name)."""
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _CACHE[key] = (time.monotonic(), val)
    return val


def _rows(sql, params=()):
    with get_conn() as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def _row(sql, params=()):
    with get_conn() as c:
        r = c.execute(sql, params).fetchone()
        return dict(r) if r else None


def _df(sql, params=()) -> pd.DataFrame:
    with get_conn() as c:
        cur = c.execute(sql, params)
        cols = [d[0] for d in cur.description]
        rows = [list(dict(r).values()) for r in cur.fetchall()]
    return pd.DataFrame(rows, columns=cols)


# SQL fragments shared by the analytics queries (constants, never user input).
def _present(col="status"):
    return f"SUM(CASE WHEN {col} = 'Present' THEN 1 ELSE 0 END)"


def _absent(col="status"):
    return f"SUM(CASE WHEN {col} = 'Absent' THEN 1 ELSE 0 END)"


def _rate(col="status"):
    return f"ROUND(100.0 * {_present(col)} / COUNT(*), 1)"


def init_db():
    """Start-up: check the schema (production) / create it (demo) and tidy old temporary rows."""
    dbdriver.prepare()
    housekeeping()


def has_admin() -> bool:
    return _row("SELECT 1 AS x FROM users WHERE role = 'admin' LIMIT 1") is not None


def housekeeping():
    """Delete expired temporary rows so the small tables never grow without limit."""
    now = config.now()
    day, week = _ts(now - timedelta(days=1)), _ts(now - timedelta(days=7))
    with get_conn() as c:
        c.execute("DELETE FROM login_attempts WHERE updated_at < ? AND (locked_until IS NULL OR locked_until < ?)",
                  (day, _ts(now)))
        c.execute("DELETE FROM attendance_attempts WHERE lecture_id IN "
                  "(SELECT lecture_id FROM lectures WHERE attendance_closed = 1)")
        c.execute("DELETE FROM password_resets WHERE created_at < ?", (week,))
        c.execute("DELETE FROM activation_codes WHERE created_at < ?", (week,))
    if edition.IS_DEMO:                                                # production: scripts/purge_audit.py (separate role)
        purge_audit(config.AUDIT_RETENTION_DAYS)                       # 0 (default) = keep the audit trail forever


def _maybe_housekeeping():
    if secrets.randbelow(300) == 0:
        try:
            housekeeping()
        except Exception:                                   # never break a request for housekeeping
            log.exception("housekeeping failed")


# ----------------------------------------------------------------------------
# Passwords & authentication
# ----------------------------------------------------------------------------
def hash_password(pw: str) -> str:
    with _BCRYPT_SLOTS:
        return bcrypt.hashpw(pw.encode("utf-8")[:72], bcrypt.gensalt(rounds=config.BCRYPT_ROUNDS)).decode()


def _check_password(pw: str, hashed: str) -> bool:
    try:
        with _BCRYPT_SLOTS:
            return bcrypt.checkpw(pw.encode("utf-8")[:72], hashed.encode())
    except ValueError:
        return False


_PREFIX = {"doctor": "DR", "dean": "DN", "faculty_admin": "FA", "admin": "AD"}      # one definition, used everywhere


def _user_dict(row):
    role = row["role"]
    code = row["student_code"] if role == "student" else f"{_PREFIX[role]}{row['id']}"
    return {
        "id": row["id"], "role": role, "email": row["email"], "code": code,
        "student_code": row["student_code"], "full_name": row["full_name"],
        "academic_year": row["academic_year"], "department": row["department"],
        "study_type": row["study_type"], "must_change": bool(row["must_change_password"]),
        "section_no": row["section_no"], "staff_code": row["staff_code"], "title": row["title"],
        "specialization": row["specialization"], "recovery_email": row["recovery_email"],
        "faculty_id": row["faculty_id"], "faculty_name_ar": row["faculty_name_ar"],
        "faculty_name_en": row["faculty_name_en"], "faculty_active": row["faculty_active"] != 0,
        "epoch": row["session_epoch"],
    }


_USER_SQL = """
SELECT u.id, u.email, u.role, u.student_code, u.password_hash, u.must_change_password, u.session_epoch, u.disabled_at,
       COALESCE(u.full_name, r.full_name) AS full_name,
       r.academic_year, r.department, r.study_type, r.section_no,
       u.staff_code, u.title, u.specialization, u.recovery_email,
       f.faculty_id, f.name_ar AS faculty_name_ar, f.name_en AS faculty_name_en, f.is_active AS faculty_active
FROM users u LEFT JOIN university_roster r ON r.student_code = u.student_code
             LEFT JOIN faculties f ON f.faculty_id = COALESCE(u.faculty_id, r.faculty_id)
"""


def login_key(identifier) -> str:
    """What the person typed in the login box, normalised: Arabic digits -> 0-9, trimmed, lower-case."""
    return clean_digits(identifier).strip().lower()[:200]


# ---- throttling (login, activation): per key, lock grows each time, old failures are forgotten -------------
def _is_locked(key: str) -> bool:
    r = _row("SELECT locked_until FROM login_attempts WHERE key = ?", (key,))
    return bool(r and r["locked_until"] and r["locked_until"] > _ts())


def _bump_fail(key: str, limit: int):
    """Count one failure for `key`; at `limit` failures lock it (10, 20, 40 ... minutes, max 2 h)."""
    now = config.now()
    with get_conn() as c:
        r = c.execute("SELECT fails, locks, locked_until, updated_at FROM login_attempts WHERE key = ?",
                      (key,)).fetchone()
        fails, locks = (r["fails"], r["locks"]) if r else (0, 0)
        if r and r["updated_at"] < _ts(now - timedelta(hours=1)) and not (r["locked_until"] and r["locked_until"] > _ts(now)):
            fails = 0                                     # an hour without failures: start counting again
        fails += 1
        lock = None
        if fails >= limit:
            locks += 1
            minutes = min(config.LOGIN_LOCK_MAX_MIN, config.LOGIN_LOCK_MIN * 2 ** (locks - 1))
            lock, fails = _ts(now + timedelta(minutes=minutes)), 0
        c.execute("""INSERT INTO login_attempts(key, fails, locks, locked_until, updated_at) VALUES (?,?,?,?,?)
                     ON CONFLICT(key) DO UPDATE SET fails = excluded.fails, locks = excluded.locks,
                                                    locked_until = excluded.locked_until,
                                                    updated_at = excluded.updated_at""",
                  (key, fails, locks, lock, _ts(now)))
    _maybe_housekeeping()


def login_locked(identifier: str, ip: str = "") -> bool:
    """Is this identifier (from this address, or from anywhere) temporarily locked?"""
    key = login_key(identifier)
    return bool(key) and (_is_locked(key) or (bool(ip) and _is_locked(f"{key}|{ip}")))


def _note_login_failure(key: str, ip: str):
    _bump_fail(key, config.LOGIN_MAX_FAILS_ANY_IP)       # distributed guessing against one account
    if ip:
        _bump_fail(f"{key}|{ip}", config.LOGIN_MAX_FAILS)    # one address guessing: locked much sooner


def _find_login_row(raw: str):
    """student code -> staff code -> e-mail: three exact lookups on unique indexes (never a table scan).
    Student codes keep their original case (they may be alphanumeric)."""
    raw = clean_digits(raw).strip()
    variants = list(dict.fromkeys((raw, raw.upper(), raw.lower())))
    for where, params in (("u.student_code IN (" + ",".join("?" * len(variants)) + ")", variants),
                          ("u.staff_code IN (?, ?)", [raw.upper(), raw]),
                          ("u.email = ?", [raw.lower()])):
        row = _row(_USER_SQL + f" WHERE {where} LIMIT 1", params)       # `where` is built from constants above
        if row is not None:
            return row
    return None


def authenticate(identifier: str, password: str, ip: str = ""):
    """Log in with the STUDENT CODE (students) or the STAFF CODE / e-mail (doctors, dean, admin).
    Returns the user dict, or None. A locked identifier is rejected WITHOUT running bcrypt (cheap), and the
    same work is done whether or not the account exists."""
    key = login_key(identifier)
    if not key or login_locked(identifier, ip):
        return None
    row = _find_login_row(identifier)
    if row is None:
        with _BCRYPT_SLOTS:
            bcrypt.checkpw(b"dummy", _DUMMY_HASH)
        _note_login_failure(key, ip)
        return None
    if _check_password(password, row["password_hash"]):
        if row.get("disabled_at"):                       # a disabled account is refused exactly like a wrong password
            _note_login_failure(key, ip)
            return None
        if ip:
            with get_conn() as c:
                c.execute("DELETE FROM login_attempts WHERE key = ?", (f"{key}|{ip}",))
        log_action(row["email"], "login", "", faculty_id=row["faculty_id"])
        return _user_dict(row)
    _note_login_failure(key, ip)
    return None


def session_user(user_id):
    """The CURRENT state of an account (None if it no longer exists): app.py compares it with the session on
    every rerun, so a password reset / role change / disabled faculty takes effect immediately (SEC-04)."""
    row = _row(_USER_SQL + " WHERE u.id = ?", (user_id,))
    return _user_dict(row) if row and not row.get("disabled_at") else None


def session_epoch(user_id) -> int:
    r = _row("SELECT session_epoch AS e FROM users WHERE id = ?", (user_id,))
    return r["e"] if r else -1


# ---- student activation ------------------------------------------------------------------------------------
def _code_hash(who, salt, code) -> str:
    """Salted PBKDF2 of a short e-mailed code (slows offline guessing if the table ever leaks)."""
    return hashlib.pbkdf2_hmac("sha256", f"{who}:{code}".encode(), salt.encode(), 60_000).hex()


def verify_roster(code: str, email: str):
    """First-time check. Returns (status, roster_row). The row carries the faculty's names.
    The UI shows ONE generic message for every status except ok (no account enumeration)."""
    code = clean_digits(code).strip()
    r = _row("""SELECT r.*, f.name_ar AS faculty_name_ar, f.name_en AS faculty_name_en, f.is_active AS faculty_active
                FROM university_roster r JOIN faculties f ON f.faculty_id = r.faculty_id
                WHERE r.student_code = ?""", (code,))
    if r is None:
        return "not_found", None
    if not r["faculty_active"]:
        return "faculty_inactive", None
    if r["faculty_email"].lower() != email.strip().lower():
        return "email_mismatch", None
    if _row("SELECT 1 AS x FROM users WHERE student_code = ?", (code,)):
        return "already_registered", None
    return "ok", r


def activation_locked(code: str, ip: str = "") -> bool:
    k = clean_digits(code).strip()
    return _is_locked(f"act:{k}") or (bool(ip) and _is_locked(f"actip:{ip}"))


def activation_failed(code: str, ip: str = ""):
    _bump_fail(f"act:{clean_digits(code).strip()}", 8)
    if ip:
        _bump_fail(f"actip:{ip}", 30)


def start_activation(code: str, email: str):
    """After verify_roster succeeded: create an e-mailed code for the student's UNIVERSITY mailbox.
    Returns (status, plain_code, to_email). status: ok | rate_limited | invalid"""
    status, row = verify_roster(code, email)
    if status != "ok":
        return "invalid", None, None
    sc = row["student_code"]
    with get_conn() as c:
        recent = c.execute("SELECT COUNT(*) AS n FROM activation_codes WHERE student_code = ? AND created_at > ?",
                           (sc, _ts(config.now() - timedelta(hours=1)))).fetchone()["n"]
        if recent >= RESET_MAX_PER_HOUR:
            return "rate_limited", None, None
        c.execute("UPDATE activation_codes SET used = 1 WHERE student_code = ? AND used = 0", (sc,))
        plain, salt = f"{secrets.randbelow(10 ** 6):06d}", secrets.token_hex(8)
        c.execute("INSERT INTO activation_codes(student_code, code_hash, expires_at) VALUES (?,?,?)",
                  (sc, f"{salt}${_code_hash(sc, salt, plain)}", _ts(config.now() + timedelta(minutes=RESET_TTL_MIN))))
    return "ok", plain, row["faculty_email"]


def _consume_activation_code(c, student_code, code) -> str:
    row = c.execute("SELECT * FROM activation_codes WHERE student_code = ? AND used = 0 ORDER BY id DESC LIMIT 1",
                    (student_code,)).fetchone()
    if row is None:
        return "no_code"
    if row["attempts"] >= RESET_MAX_ATTEMPTS:
        return "locked"
    if row["expires_at"] < _ts():
        return "expired"
    salt, digest = row["code_hash"].split("$", 1)
    if not hmac.compare_digest(_code_hash(student_code, salt, clean_digits(code).strip()), digest):
        c.execute("UPDATE activation_codes SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
        return "bad_code"
    c.execute("UPDATE activation_codes SET used = 1 WHERE id = ?", (row["id"],))
    return "ok"


def _email_in_use(email: str, exclude_user_id=None) -> bool:
    """Is this address already somebody's login e-mail or recovery e-mail?"""
    e = email.strip().lower()
    return _row("SELECT 1 AS x FROM users WHERE (email = ? OR recovery_email = ?) AND id != ? LIMIT 1",
                (e, e, exclude_user_id if exclude_user_id is not None else -1)) is not None


def activate_student(code: str, email: str, password: str, recovery_email: str = "", verify_code=None):
    """Create the student's account (re-verifies everything on the server side).
    verify_code = the e-mailed code (required when config.REQUIRE_EMAIL_VERIFY).
    Returns (status, user): ok | invalid | invalid_email | weak_password | email_taken | bad_code | expired | locked | no_code"""
    status, row = verify_roster(code, email)
    if status != "ok":
        return "invalid", None
    if config.password_problem(password):
        return "weak_password", None
    rec = (recovery_email or email).strip().lower()
    if not _EMAIL_ANY.match(rec):
        return "invalid_email", None
    if rec != email.strip().lower() and _email_in_use(rec):
        return "email_taken", None
    sc = row["student_code"]
    try:
        with get_conn() as c:
            if config.REQUIRE_EMAIL_VERIFY:
                res = _consume_activation_code(c, sc, verify_code or "")
                if res != "ok":
                    return res, None              # the attempt counter was updated above: commit it
            c.execute(
                "INSERT INTO users(student_code, email, password_hash, role, recovery_email, faculty_id) "
                "VALUES (?,?,?,'student',?,?)",
                (sc, email.strip().lower(), hash_password(password), rec, row["faculty_id"]))
    except IntegrityError:
        return "invalid", None
    log_action(email.strip().lower(), "activate_account", sc, faculty_id=row["faculty_id"])
    return "ok", authenticate(sc, password)


# ---- staff accounts ---------------------------------------------------------------------------------------
def create_staff(email, full_name, password, role, staff_code=None, title="", specialization="",
                 phone="", must_change=True, faculty_id=None, actor="", actor_role=None):
    """Create a doctor / dean / faculty admin / system admin account (password stored as a bcrypt hash).
    Doctors, deans and faculty admins belong to ONE faculty (the current scope unless faculty_id is given); an
    `admin` is the SYSTEM admin and belongs to none. (Only a system admin may create faculty admins: app.py.)
    A staff code (DR-004 ...) is generated when none is given; staff codes are unique across the system (they
    can be used to log in). Returns ok | exists | bad_role | forbidden | no_faculty | short | long | weak"""
    if role not in config.STAFF_ROLES:
        return "bad_role"
    # who may create what: decided from the VERIFIED actor (never from a role string passed by the caller; a missing actor = refuse)
    ar = _verified_role(actor_role)
    if ar is None or (ar != _SYSTEM and ar not in ("admin", "faculty_admin")) \
            or (role in ("admin", "faculty_admin") and ar not in ("admin", _SYSTEM)):
        return "forbidden"
    if ar == "faculty_admin":
        me = current_actor()
        if (faculty_id is not None and faculty_id != me["faculty_id"]) or _peek_scope() != me["faculty_id"]:
            return "forbidden"                     # a college admin can only create accounts in ITS OWN college
    problem = config.password_problem(password)
    if problem:
        return problem
    fid = None if role == "admin" else (faculty_id if faculty_id is not None else scope())
    if role != "admin" and (fid is None or get_faculty(fid) is None):
        return "no_faculty"
    email = email.strip().lower()
    staff_code = clean_digits(staff_code).strip().upper() or None
    try:
        with get_conn() as c:
            new_id = c.execute(
                """INSERT INTO users(email, password_hash, role, full_name, staff_code, title, specialization,
                                     phone, recovery_email, must_change_password, faculty_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?) RETURNING id""",
                (email, hash_password(password), role, full_name.strip(), staff_code,
                 title.strip(), specialization.strip(), phone.strip(), email, int(must_change), fid),
            ).fetchone()["id"]
            if not staff_code:
                c.execute("UPDATE users SET staff_code = ? WHERE id = ?", (f"{_PREFIX[role]}-{new_id:03d}", new_id))
    except IntegrityError:
        return "exists"
    if actor:
        log_action(actor, "create_account", f"{role}: {email}", faculty_id=fid)
    return "ok"


def list_staff():
    """Doctors, deans and faculty admins of the current faculty."""
    return _rows("""SELECT id, staff_code, full_name, title, specialization, email, phone, role, created_at, disabled_at
                    FROM users WHERE role IN ('doctor','dean','faculty_admin') AND (? IS NULL OR faculty_id = ?)
                    ORDER BY role, full_name""", _sc())


def list_system_admins():
    return _rows("""SELECT id, staff_code, full_name, email, created_at FROM users
                    WHERE role = 'admin' ORDER BY full_name""")


def import_staff(df, actor):
    """Create staff accounts from a normalised DataFrame (see importer.normalize_staff).
    Rows without a (valid) password get a generated temporary one. Returns a list of result dicts;
    the temp passwords are returned ONCE here and exist nowhere else in readable form."""
    _require("admin", "faculty_admin")
    results = []
    for r in df.to_dict("records"):
        if r["role"] not in ("doctor", "dean"):          # admins / unknown roles are never created by an import
            results.append({"email": r["email"], "full_name": r["full_name"], "role": r["role"],
                            "status": "role_not_allowed", "temp_password": ""})
            continue
        given = (r.get("password") or "").strip()
        use_given = bool(given) and config.password_problem(given) is None
        pw = given if use_given else secrets.token_urlsafe(9)
        status = create_staff(r["email"], r["full_name"], pw, r["role"], r.get("staff_code"),
                              r.get("title", ""), r.get("specialization", ""), r.get("phone", ""), must_change=True)
        results.append({"email": r["email"], "full_name": r["full_name"], "role": r["role"], "status": status,
                        "temp_password": pw if status == "ok" and not use_given else ""})
    log_action(actor, "import_staff", f"{sum(x['status'] == 'ok' for x in results)} created")
    return results


_UNSET = object()


def log_action(actor, action, target="", faculty_id=_UNSET):
    fid = _peek_scope() if faculty_id is _UNSET else faculty_id
    try:
        with get_conn() as c:
            c.execute("INSERT INTO audit_log(actor, action, target, faculty_id) VALUES (?,?,?,?)",
                      (str(actor)[:200], action, str(target)[:500], fid))
    except Exception:                                    # an audit failure must never block the user's action
        log.exception("audit log write failed")


def get_student(code):
    """A student of the CURRENT faculty by code (Arabic digits accepted)."""
    return _row("SELECT student_code, full_name, academic_year, department, study_type, section_no, faculty_id "
                "FROM university_roster WHERE student_code = ? AND (? IS NULL OR faculty_id = ?)",
                (clean_digits(code).strip(), *_sc()))


def max_section(year):
    return _row("SELECT COALESCE(MAX(section_no), 1) AS n FROM university_roster "
                "WHERE academic_year = ? AND (? IS NULL OR faculty_id = ?)", (year, *_sc()))["n"]


def list_doctors():
    return _rows("SELECT id, full_name, email FROM users WHERE role='doctor' AND (? IS NULL OR faculty_id = ?) "
                 "ORDER BY full_name", _sc())


# ----------------------------------------------------------------------------
# Roster
# ----------------------------------------------------------------------------
def import_roster_report(df: pd.DataFrame, actor="") -> dict:
    """Upsert roster rows INTO THE CURRENT FACULTY. Columns: student_code, full_name, faculty_email,
    academic_year, department, study_type (optional), section_no (optional).
    A code that already belongs to ANOTHER faculty, an e-mail already used by another student, or a code that
    looks like a staff identity (DR12 ...) is skipped (never overwritten).
    Returns {"saved": n, "skipped": [(student_code, reason), ...]}."""
    _require("admin", "faculty_admin")
    fid = scope()
    if fid is None or get_faculty(fid) is None:
        raise ValueError("no faculty selected")
    df = df.copy()
    if "study_type" not in df:
        df["study_type"] = "Regular"
    if "section_no" not in df:
        df["section_no"] = 1
    cols = ["student_code", "full_name", "faculty_email", "academic_year", "department", "study_type", "section_no"]
    skipped, data = [], []
    with get_conn() as c:
        foreign = {r["student_code"] for r in c.execute(
            "SELECT student_code FROM university_roster WHERE faculty_id != ?", (fid,)).fetchall()}
        owner = {r["faculty_email"].lower(): r["student_code"] for r in c.execute(
            "SELECT faculty_email, student_code FROM university_roster").fetchall()}
        for row in df[cols].itertuples(index=False):
            vals = [str(x).strip() for x in row[:6]]
            code, email = vals[0], vals[2].lower()
            if _RESERVED_CODE.match(code):
                skipped.append((code, "reserved_code"))
            elif code in foreign:
                skipped.append((code, "code_other_faculty"))
            elif owner.get(email, code) != code:
                skipped.append((code, "email_taken"))
            else:
                owner[email] = code
                data.append((*vals, int(row[6] or 1), fid))
        c.executemany(
            """INSERT INTO university_roster(student_code, full_name, faculty_email, academic_year, department,
                                             study_type, section_no, faculty_id)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(student_code) DO UPDATE SET
                 full_name=excluded.full_name, faculty_email=excluded.faculty_email,
                 academic_year=excluded.academic_year, department=excluded.department,
                 study_type=excluded.study_type, section_no=excluded.section_no
               WHERE university_roster.faculty_id = excluded.faculty_id""",
            data,
        )
    if actor:
        log_action(actor, "import_roster", f"{len(data)} saved, {len(skipped)} skipped")
    return {"saved": len(data), "skipped": skipped}


def import_roster(df: pd.DataFrame) -> int:
    return import_roster_report(df)["saved"]


# ----------------------------------------------------------------------------
# University + faculties (system admin)
# ----------------------------------------------------------------------------
def get_university() -> dict:
    """{'name_ar': ..., 'name_en': ...} — typed by the system admin (empty until he does)."""
    def load():
        rows = {r["key"]: r["value"] for r in _rows("SELECT key, value FROM settings WHERE key LIKE 'university_%'")}
        return {"name_ar": rows.get("university_name_ar", ""), "name_en": rows.get("university_name_en", "")}
    return _cached("university", 15, load)


def set_university(name_ar: str, name_en: str):
    _require("admin")
    with get_conn() as c:
        for k, v in (("university_name_ar", name_ar), ("university_name_en", name_en)):
            c.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                      (k, v.strip()[:200]))
    _CACHE.clear()


def list_faculties(active_only=False) -> list:
    rows = _cached("faculties", 15, lambda: _rows("SELECT * FROM faculties ORDER BY faculty_id"))
    return [dict(r) for r in rows if r["is_active"] or not active_only]


def get_faculty(fid):
    if fid is None:
        return None
    return next((f for f in list_faculties() if f["faculty_id"] == int(fid)), None)


def faculty_years(fid=None) -> list:
    """Year names of a faculty (default: the current scope) — 4 for commerce, 5 for pharmacy, 6 for medicine ..."""
    f = get_faculty(scope() if fid is None else fid)
    return config.year_names(f["years_count"] if f else config.DEFAULT_YEARS)


def faculty_point(fid=None):
    """Fallback GPS point of a faculty: {'lat','lon','radius'} or None (then the environment default, if any)."""
    f = get_faculty(scope() if fid is None else fid)
    if f and f["latitude"] is not None and f["longitude"] is not None:
        return {"lat": f["latitude"], "lon": f["longitude"], "radius": f["radius_m"]}
    if config.DEFAULT_COORDS:
        return {"lat": config.DEFAULT_COORDS[0], "lon": config.DEFAULT_COORDS[1], "radius": config.MAX_DISTANCE_M}
    return None


def _clean_domain(d: str) -> str:
    d = (d or "").strip().lower().lstrip("@")
    return f"@{d}" if d else ""


def add_faculty(name_ar, name_en="", years_count=4, email_domain="", latitude=None, longitude=None,
                radius_m=50, notes="", actor=""):
    """Returns (status, faculty_id): ok | exists | bad_name."""
    _require("admin")
    name_ar, name_en = (name_ar or "").strip(), (name_en or "").strip()
    if not (name_ar or name_en):
        return "bad_name", None
    try:
        with get_conn() as c:
            new_id = c.execute(
                """INSERT INTO faculties(name_ar, name_en, years_count, email_domain, latitude, longitude, radius_m, notes)
                   VALUES (?,?,?,?,?,?,?,?) RETURNING faculty_id""",
                (name_ar or name_en, name_en or name_ar, int(years_count), _clean_domain(email_domain),
                 latitude, longitude, int(radius_m), (notes or "").strip()[:500])).fetchone()["faculty_id"]
    except IntegrityError:
        return "exists", None
    _CACHE.clear()
    if actor:
        log_action(actor, "add_faculty", f"#{new_id} {name_ar or name_en}", faculty_id=new_id)
    return "ok", new_id


def update_faculty(fid, name_ar, name_en, years_count, email_domain, latitude, longitude, radius_m, notes,
                   is_active, actor=""):
    """Returns ok | bad_name | exists."""
    _require("admin")
    name_ar, name_en = (name_ar or "").strip(), (name_en or "").strip()
    if not (name_ar or name_en):
        return "bad_name"
    try:
        with get_conn() as c:
            c.execute(
                """UPDATE faculties SET name_ar=?, name_en=?, years_count=?, email_domain=?, latitude=?, longitude=?,
                          radius_m=?, notes=?, is_active=? WHERE faculty_id=?""",
                (name_ar or name_en, name_en or name_ar, int(years_count), _clean_domain(email_domain), latitude,
                 longitude, int(radius_m), (notes or "").strip()[:500], int(bool(is_active)), int(fid)))
            if not is_active:                       # a disabled faculty: its signed-in users are logged out at once
                c.execute("UPDATE users SET session_epoch = session_epoch + 1 WHERE faculty_id = ?", (int(fid),))
    except IntegrityError:
        return "exists"
    _CACHE.clear()
    if actor:
        log_action(actor, "update_faculty", f"#{fid}", faculty_id=int(fid))
    return "ok"


def faculty_overview() -> list:
    """One row per faculty with its main numbers — the system admin's dashboard."""
    return _rows(
        """SELECT f.faculty_id, f.name_ar, f.name_en, f.years_count, f.is_active,
                  (SELECT COUNT(*) FROM university_roster r WHERE r.faculty_id = f.faculty_id)            AS students,
                  (SELECT COUNT(*) FROM users u WHERE u.faculty_id = f.faculty_id AND u.role='student')   AS activated,
                  (SELECT COUNT(*) FROM users u WHERE u.faculty_id = f.faculty_id AND u.role='doctor')    AS doctors,
                  (SELECT COUNT(*) FROM courses c WHERE c.faculty_id = f.faculty_id)                      AS courses,
                  (SELECT COUNT(*) FROM complaints k WHERE k.faculty_id = f.faculty_id
                                                      AND k.status != 'Resolved')                         AS open_complaints
           FROM faculties f ORDER BY f.faculty_id""")


# ----------------------------------------------------------------------------
# Courses, lectures, syllabus, alerts
# ----------------------------------------------------------------------------
def create_course(name, doctor_id, doctor_name, year, semester, planned_lectures=14):
    """Create a course in the CURRENT faculty (the doctor must belong to it). Returns True when created."""
    _require("admin", "faculty_admin")
    fid = scope()
    if fid is None:
        return False
    with get_conn() as c:
        if doctor_id is not None and not c.execute(
                "SELECT 1 FROM users WHERE id = ? AND faculty_id = ? AND role = 'doctor'", (doctor_id, fid)).fetchone():
            return False
        cid = c.execute(
            """INSERT INTO courses(course_name, doctor_name, doctor_id, academic_year, semester, planned_lectures,
                                   faculty_id)
               VALUES (?,?,?,?,?,?,?) RETURNING course_id""",
            (name.strip(), doctor_name, doctor_id, year, semester, int(planned_lectures), fid),
        ).fetchone()["course_id"]
        c.execute("INSERT INTO course_settings(course_id, chat_open) VALUES (?, 1)", (cid,))
    return True


def list_courses(year=None, doctor_id=None):
    sql, where, params = "SELECT * FROM courses", ["(? IS NULL OR faculty_id = ?)", "archived_at IS NULL"], list(_sc())
    if year is not None:
        where.append("academic_year = ?"); params.append(year)
    if doctor_id is not None:
        where.append("doctor_id = ?"); params.append(doctor_id)
    return _rows(sql + " WHERE " + " AND ".join(where) + " ORDER BY course_name", tuple(params))


def _doctor_owns_course(c, course_id, doctor_id) -> bool:
    return doctor_id is not None and c.execute(
        "SELECT 1 FROM courses WHERE course_id = ? AND doctor_id = ? AND faculty_id = ?",
        (course_id, doctor_id, scope())).fetchone() is not None


def latest_session(course_id, kind="Lecture", group_label=""):
    return _row("SELECT * FROM lectures WHERE course_id = ? AND kind = ? AND group_label = ? "
                "ORDER BY lecture_number DESC LIMIT 1", (course_id, kind, str(group_label or "")))


def latest_lecture(course_id):
    return latest_session(course_id, "Lecture", "")


def list_sessions(course_id, kind="Lecture", group_label=""):
    """group_label None = every group (sections of all groups)."""
    g = None if group_label is None else str(group_label)
    return _rows(
        """SELECT l.lecture_id, l.kind, l.group_label, l.lecture_number, l.topic_covered, l.date_created,
                  l.attendance_closed, l.lifecycle_state, l.cancel_reason,
                  (SELECT COUNT(*) FROM attendance a
                    WHERE a.lecture_id = l.lecture_id AND a.status = 'Present') AS present_count
           FROM lectures l
           WHERE l.course_id = ? AND l.kind = ? AND (? IS NULL OR l.group_label = ?)
           ORDER BY l.group_label, l.lecture_number DESC""",
        (course_id, kind, g, g),
    )


def list_lectures(course_id):
    return list_sessions(course_id, "Lecture", "")


def upsert_session(course_id, kind, group_label, number, topic, doctor_id):
    """Create/update a lecture or a section session OF A COURSE THIS DOCTOR TEACHES. Lecture 4, 8, 12 ...
    auto-posts a quiz alert. Returns (lecture_id, quiz_alert_posted); lecture_id is None when not allowed."""
    if kind not in ("Lecture", "Section"):
        raise ValueError("kind")
    number = int(number)
    group = str(group_label or "") if kind == "Section" else ""
    quiz = kind == "Lecture" and number > 0 and number % 4 == 0
    with get_conn() as c:
        if not _doctor_owns_course(c, course_id, doctor_id):
            return None, False
        lid = c.execute(
            """INSERT INTO lectures(course_id, kind, group_label, lecture_number, topic_covered) VALUES (?,?,?,?,?)
               ON CONFLICT(course_id, kind, group_label, lecture_number)
               DO UPDATE SET topic_covered = excluded.topic_covered RETURNING lecture_id""",
            (course_id, kind, group, number, topic.strip())).fetchone()["lecture_id"]
        if quiz:
            c.execute("INSERT INTO alerts(course_id, lecture_id, alert_type) VALUES (?,?,'quiz') "
                      "ON CONFLICT(lecture_id, alert_type) DO NOTHING", (course_id, lid))
    return lid, quiz


def upsert_lecture(course_id, number, topic, doctor_id):
    return upsert_session(course_id, "Lecture", "", number, topic, doctor_id)


def active_alerts(year):
    """An alert is active only while its lecture is the course's LATEST lecture,
    so it disappears automatically once the doctor moves on to the next lecture."""
    return _rows(
        """SELECT a.alert_id, c.course_name, l.lecture_number, a.alert_type
           FROM alerts a
           JOIN courses c  ON c.course_id  = a.course_id
           JOIN lectures l ON l.lecture_id = a.lecture_id
           WHERE c.academic_year = ? AND (? IS NULL OR c.faculty_id = ?)
             AND l.lecture_number = (SELECT MAX(lecture_number) FROM lectures WHERE course_id = a.course_id AND kind = 'Lecture')
           ORDER BY a.timestamp DESC""",
        (year, *_sc()),
    )


# ----------------------------------------------------------------------------
# Attendance
# ----------------------------------------------------------------------------
def has_attended(student_code, lecture_id) -> bool:
    return _row("SELECT 1 AS x FROM attendance WHERE student_code=? AND lecture_id=?",
                (student_code, lecture_id)) is not None


# --- rotating attendance code (phase 1.2) ----------------------------------------------------------------------
# The doctor no longer types a code. Opening the attendance code creates a random SECRET for that session
# (lectures.code_secret, never shown to anyone). The code students must enter is derived from the secret and the clock:
#     code = 6 digits of HMAC-SHA256(secret, floor(unix_time / 30))
# so it changes every 30 seconds, like an authenticator app. The server accepts the current step and the previous one
# (CODE_GRACE_STEPS) so a student who types slowly still passes; a code older than that is refused. A code read out in class
# or sent to a friend is useless a minute later. It does NOT stop a friend who relays each new code live: that is why the
# GPS check, the window and the review flags (later steps) exist.
CODE_STEP_S = 30
CODE_DIGITS = 6
CODE_GRACE_STEPS = 1


def _epoch() -> float:
    """Seconds since 1970 (UTC). One place, so tests can move the clock."""
    return time.time()


def _code_at(secret: str, step: int) -> str:
    """The attendance code of one 30-second step (dynamic truncation, as in RFC 4226)."""
    mac = hmac.new(secret.encode(), int(step).to_bytes(8, "big"), hashlib.sha256).digest()
    off = mac[-1] & 0x0F
    n = int.from_bytes(mac[off:off + 4], "big") & 0x7FFFFFFF
    return f"{n % 10 ** CODE_DIGITS:0{CODE_DIGITS}d}"


def _code_matches(secret: str, typed: str, now_s: float) -> bool:
    """True when `typed` is the code of the current step or of CODE_GRACE_STEPS earlier steps. Constant-time per comparison;
    every candidate is compared (no early exit)."""
    step = int(now_s // CODE_STEP_S)
    typed_b = (typed or "").strip().encode()
    ok = False
    for k in range(CODE_GRACE_STEPS + 1):
        ok |= hmac.compare_digest(typed_b, _code_at(secret, step - k).encode())
    return ok


def _current_code(lecture_id):
    """Code of the current step for a session, or None when no code is open. NO ownership check: internal use only."""
    r = _row("SELECT code_secret AS s, code_expires_at AS e FROM lectures WHERE lecture_id = ?", (lecture_id,)) or {}
    if not r.get("s") or (r.get("e") or "") <= _ts():
        return None
    return _code_at(r["s"], int(_epoch() // CODE_STEP_S))


def _owns(c, lecture_id, doctor_id) -> bool:
    """True only when the session belongs to a course of the CURRENT faculty taught by this doctor."""
    if doctor_id is None:
        return False
    return c.execute("SELECT 1 FROM lectures l JOIN courses k ON k.course_id = l.course_id "
                     "WHERE l.lecture_id = ? AND k.doctor_id = ? AND k.faculty_id = ?",
                     (lecture_id, doctor_id, scope())).fetchone() is not None


def open_attendance_code(lecture_id, minutes, doctor_id):
    """The DOCTOR opens the rotating code for `minutes` (1-240). A new random secret is created every time, so any code
    shown before is dead. Returns ok | bad_minutes | forbidden | closed"""
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return "bad_minutes"
    if not 1 <= minutes <= 240:
        return "bad_minutes"
    with get_conn() as c:
        if not _owns(c, lecture_id, doctor_id):
            return "forbidden"
        row = c.execute("SELECT attendance_closed FROM lectures WHERE lecture_id = ?", (lecture_id,)).fetchone()
        if row["attendance_closed"]:
            return "closed"
        c.execute("UPDATE lectures SET code_secret = ?, attendance_code = NULL, code_expires_at = ? WHERE lecture_id = ?",
                  (secrets.token_hex(20), _ts(config.now() + timedelta(minutes=minutes)), lecture_id))
    log_action(f"doctor#{doctor_id}", "open_attendance_code", f"session {lecture_id}, {minutes} min")
    return "ok"


def clear_attendance_code(lecture_id, doctor_id):
    with get_conn() as c:
        if _owns(c, lecture_id, doctor_id):
            c.execute("UPDATE lectures SET code_secret = NULL, attendance_code = NULL, code_expires_at = NULL WHERE lecture_id = ?",
                      (lecture_id,))


def get_attendance_code(lecture_id, doctor_id):
    """The code of the CURRENT 30-second step - ONLY for the doctor who owns the session (students never read it).
    {code, expires_at, active, seconds_left (until the code changes), step_s}"""
    with get_conn() as c:
        if not _owns(c, lecture_id, doctor_id):
            return {"code": None, "expires_at": None, "active": False, "seconds_left": 0, "step_s": CODE_STEP_S}
    r = _row("SELECT code_secret AS s, code_expires_at AS e FROM lectures WHERE lecture_id = ?", (lecture_id,)) or {}
    active = bool(r.get("s")) and (r.get("e") or "") > _ts()
    now_s = _epoch()
    return {"code": _code_at(r["s"], int(now_s // CODE_STEP_S)) if active else None, "expires_at": r.get("e"), "active": active,
            "seconds_left": int(CODE_STEP_S - (now_s % CODE_STEP_S)) if active else 0, "step_s": CODE_STEP_S}


def session_locations(course_id, kind, group_label=""):
    """GPS points where this session may be attended: the halls (with coordinates) the timetable assigns
    to this course/kind/group. Empty list -> the faculty-wide point is used instead."""
    return _rows(
        """SELECT DISTINCT h.name, h.latitude AS lat, h.longitude AS lon, h.radius_m AS radius
           FROM schedule s JOIN halls h ON h.hall_id = s.hall_id
           WHERE s.course_id = ? AND s.session_type = ?
             AND (? = 'Lecture' OR s.group_label = ? OR s.group_label = '')
             AND h.latitude IS NOT NULL AND h.longitude IS NOT NULL""",
        (course_id, kind, kind, str(group_label or "")),
    )


def venue_points(course_id, kind, group="", faculty_id=None):
    """GPS points set for this course's hall(s); falls back to the faculty-wide point."""
    locs = session_locations(course_id, kind, group)
    if locs:
        return locs
    p = faculty_point(faculty_id)
    return [{"name": "faculty", **p}] if p else []


_AGE_UNSET = object()          # "the caller did not say how old the reading is" (legacy callers); None = "browser sent nothing"

# Every value mark_present can return. The UI looks up t("att_<code>") for each of them (tests/test_gps_validation.py checks it).
ATTENDANCE_RESULTS = ("ok", "already", "closed", "not_enrolled", "no_lecture", "cancelled", "lecture_cancelled", "code_inactive", "bad_code",
                      "locked", "no_location", "bad_position", "stale_location", "weak_gps", "outside", "no_point")


def _finite_number(v):
    """float(v) if v is a real, finite number (or a numeric string); otherwise None. Booleans are NOT numbers here."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def validate_position(lat, lon, accuracy, age_s=_AGE_UNSET):
    """Server-side validation of what the browser reported. Returns (reason, lat, lon, accuracy):
    reason is None when the position is usable; otherwise one of
      no_location     latitude or longitude missing
      bad_position    anything that is not a plausible reading: non-numeric, NaN/Infinity, latitude outside [-90, 90],
                      longitude outside [-180, 180], accuracy missing / not a number / NaN / Infinity / <= 0, bad age
      stale_location  the reading is older than config.GPS_MAX_AGE_S (only when the caller supplies the age)
    A missing accuracy is NEVER accepted: GPS accuracy is mandatory for attendance."""
    if lat is None or lon is None:
        return "no_location", None, None, None
    la, lo = _finite_number(lat), _finite_number(lon)
    if la is None or lo is None or not (-90.0 <= la <= 90.0) or not (-180.0 <= lo <= 180.0):
        return "bad_position", None, None, None
    acc = _finite_number(accuracy)
    if acc is None or acc <= 0:
        return "bad_position", None, None, None
    if age_s is not _AGE_UNSET and config.GPS_MAX_AGE_S > 0:
        age = _finite_number(age_s)
        if age is None or age < -config.GPS_AGE_TOLERANCE_S:
            return "bad_position", None, None, None
        if age > config.GPS_MAX_AGE_S:
            return "stale_location", None, None, None
    return None, la, lo, acc


def _valid_point(L) -> bool:
    la, lo, r = _finite_number(L.get("lat")), _finite_number(L.get("lon")), _finite_number(L.get("radius"))
    return la is not None and lo is not None and r is not None and r > 0 and -90 <= la <= 90 and -180 <= lo <= 180


def location_ok(lat, lon, locs) -> bool:
    """True when (lat, lon) lies inside the radius of at least one venue point. Venue points with unusable stored
    coordinates are ignored (they can never make a student 'present'); invalid input never raises."""
    la, lo = _finite_number(lat), _finite_number(lon)
    if la is None or lo is None or not (-90 <= la <= 90) or not (-180 <= lo <= 180):
        return False
    return any(geodesic((float(L["lat"]), float(L["lon"])), (la, lo)).meters <= float(L["radius"])
               for L in locs if _valid_point(L))


def _min_distance_m(lat, lon, locs):
    """Distance in whole metres from (lat, lon) to the NEAREST usable venue point (None when there is none)."""
    la, lo = _finite_number(lat), _finite_number(lon)
    ds = [geodesic((float(L["lat"]), float(L["lon"])), (la, lo)).meters for L in locs if _valid_point(L)]
    return int(round(min(ds))) if ds and la is not None and lo is not None else None


def _area_cell(lat, lon) -> str:
    """~100 m grid cell of a position ('g<row>_<col>'). The coordinates themselves are never stored (decision D2)."""
    step = 0.0009                                                   # ~100 m of latitude
    col_step = step / max(0.2, math.cos(math.radians(lat)))        # ~100 m of longitude at this latitude
    return f"g{int(math.floor(lat / step))}_{int(math.floor(lon / col_step))}"


def _location_gate(lec, lat, lon, accuracy, location_age_s):
    """The server-side location rules shared by every way of registering (code, QR). Returns (result, accuracy_m, distance_m):
    result is None when the position is acceptable, otherwise one of no_point | no_location | bad_position | stale_location |
    weak_gps | outside. Only these two NUMBERS are kept afterwards (never the coordinates)."""
    locs = venue_points(lec["course_id"], lec["kind"], lec["group_label"], lec["faculty_id"])
    if not locs:
        return "no_point", None, None, None
    bad, la, lo, acc = validate_position(lat, lon, accuracy, location_age_s)
    if bad:
        return bad, None, None, None
    if acc > config.MAX_ACCURACY_M:
        return "weak_gps", None, None, None
    if not location_ok(la, lo, locs):
        return "outside", None, None, None
    return None, int(round(acc)), _min_distance_m(la, lo, locs), _area_cell(la, lo)


def _result_when_not_recorded(student_code, lecture_id) -> str:
    """The guarded INSERT wrote nothing (the session closed, or a record appeared, in the same instant). Report what is TRUE:
    a Present record -> already; the doctor cancelled the student -> cancelled; otherwise (an Absent record created by the
    closing, or no record because the session closed) -> closed. (has_attended() counts Absent rows too, which told students
    who lost the race against the close that they were 'already present'.)"""
    old = _row("SELECT status, note FROM attendance WHERE student_code=? AND lecture_id=?", (student_code, lecture_id))
    if old and old["status"] == "Present":
        return "already"
    if old and old["note"] == "left_early":
        return "cancelled"
    return "closed"


def _mark_present(student_code, lecture_id, code="", lat=None, lon=None, accuracy=None, location_age_s=_AGE_UNSET):
    """Student taps 'present'. EVERYTHING is checked here on the server (the browser only reports its position):
    enrolment, code, attempts lock, GPS accuracy and distance. Returns:
    ok | already | closed | not_enrolled | no_lecture | cancelled | code_inactive | bad_code | locked |
    no_location | bad_position | stale_location | weak_gps | outside | no_point      (= ATTENDANCE_RESULTS)
    location_age_s: how old the browser's reading is, in seconds (None = the browser did not say -> rejected when the
    freshness check is on; omitted = legacy caller, freshness not checked). Nothing is written when any check fails."""
    lec = _row(
        """SELECT l.attendance_closed, l.lifecycle_state, l.kind, l.group_label, l.code_secret, l.code_expires_at, l.course_id,
                  c.academic_year, c.faculty_id FROM lectures l JOIN courses c ON c.course_id = l.course_id
           WHERE l.lecture_id = ?""", (lecture_id,))
    if lec is None:
        return "no_lecture"
    stu = _row("SELECT academic_year, section_no, faculty_id FROM university_roster WHERE student_code=?", (student_code,))
    if stu is None or stu["academic_year"] != lec["academic_year"] or stu["faculty_id"] != lec["faculty_id"]:
        return "not_enrolled"
    if lec["kind"] == "Section" and str(stu["section_no"]) != lec["group_label"]:
        return "not_enrolled"
    if lec["lifecycle_state"] == "Cancelled":            # the lecture was cancelled: nothing can be recorded for it
        return "lecture_cancelled"
    old = _row("SELECT status, note FROM attendance WHERE student_code=? AND lecture_id=?", (student_code, lecture_id))
    if old:
        if old["status"] == "Present":
            return "already"
        return "cancelled" if old["note"] == "left_early" else "closed"
    if lec["attendance_closed"]:
        return "closed"
    now = config.now()
    if not lec["code_secret"] or (lec["code_expires_at"] or "") <= _ts(now):
        return "code_inactive"
    # --- location (server side) -------------------------------------------------------------------------
    bad, accuracy_m, distance_m, area = _location_gate(lec, lat, lon, accuracy, location_age_s)
    if bad:
        return bad
    # --- code + attempt counter -----------------------------------------------------------------------------
    with get_conn() as c:
        att = c.execute("SELECT fails, locked_until FROM attendance_attempts WHERE student_code=? AND lecture_id=?",
                        (student_code, lecture_id)).fetchone()
        if att and att["locked_until"] and att["locked_until"] > _ts(now):
            return "locked"
        if not _code_matches(lec["code_secret"], clean_digits(code), _epoch()):
            fails = (att["fails"] if att else 0) + 1
            lock = _ts(now + timedelta(minutes=10)) if fails >= 5 else None
            c.execute("""INSERT INTO attendance_attempts(student_code, lecture_id, fails, locked_until) VALUES (?,?,?,?)
                         ON CONFLICT(student_code, lecture_id) DO UPDATE SET fails=excluded.fails,
                                                                             locked_until=excluded.locked_until""",
                      (student_code, lecture_id, 0 if lock else fails, lock))
            return "bad_code"
        # the session must still be open at the moment of writing (a doctor may close it at the same time)
        n = c.execute(
            """INSERT INTO attendance(student_code, lecture_id, status, method, accuracy_m, distance_m, area_cell)
               SELECT ?, ?, 'Present', 'code', ?, ?, ? WHERE EXISTS
                   (SELECT 1 FROM lectures WHERE lecture_id = ? AND attendance_closed = 0)
               ON CONFLICT(student_code, lecture_id) DO NOTHING""",
            (student_code, lecture_id, accuracy_m, distance_m, area, lecture_id)).rowcount
        if n == 0:
            return _result_when_not_recorded(student_code, lecture_id)
        c.execute("DELETE FROM attendance_attempts WHERE student_code=? AND lecture_id=?", (student_code, lecture_id))
    return "ok"



# --- audit of attendance attempts (Sprint 3) ----------------------------------------------------------------------
# Only the OUTCOME is recorded: who, which session, and why a security-relevant attempt was refused. Never the code that
# was typed, the coordinates, the accuracy or the distance (privacy: nothing about the student's position is stored).
_AUDITED_REJECTIONS = frozenset({"bad_code", "locked", "outside", "weak_gps", "bad_position", "stale_location", "not_enrolled"})
_AUDIT_THROTTLE_S = 600                  # the same refusal (student + session + reason) is written once per 10 minutes
_audit_seen: dict = {}
_audit_lock = threading.Lock()


def _audit_attendance(student_code, lecture_id, result):
    if result == "ok":
        log_action(student_code, "attendance_ok", f"lecture:{lecture_id}")
        return
    if result not in _AUDITED_REJECTIONS:
        return
    key, now = (str(student_code), lecture_id, result), time.monotonic()
    with _audit_lock:
        if now - _audit_seen.get(key, -1e9) < _AUDIT_THROTTLE_S:
            return
        if len(_audit_seen) > 5000:                                # bound the memory: forget the old entries
            for k in [k for k, v in _audit_seen.items() if now - v >= _AUDIT_THROTTLE_S]:
                _audit_seen.pop(k, None)
        _audit_seen[key] = now
    log_action(student_code, "attendance_rejected", f"lecture:{lecture_id} reason:{result}")


def mark_present(student_code, lecture_id, code="", lat=None, lon=None, accuracy=None, location_age_s=_AGE_UNSET):
    """Public entry point: see _mark_present for the rules. Adds the audit trail; an audit problem never changes the result."""
    result = _mark_present(student_code, lecture_id, code, lat, lon, accuracy, location_age_s)
    try:
        _audit_attendance(student_code, lecture_id, result)
    except Exception:
        log.exception("attendance audit failed")
    return result


def purge_audit(days) -> int:
    """Delete audit rows older than `days` days. days <= 0: keep everything.
    PRODUCTION: only the SEPARATE retention role can do this (database function audit_purge(), migration 003; run
    scripts/purge_audit.py as motabaa_retention). The application role has no such privilege, so calling this from the running
    app fails with a permission error by design. DEMO (SQLite, single local user): a flag row lets the trigger allow the delete."""
    if not days or int(days) <= 0:
        return 0
    if not edition.IS_DEMO:
        with get_conn() as c:
            return int(c.execute("SELECT audit_purge(?) AS n", (int(days),)).fetchone()["n"])
    cutoff = _ts(config.now() - timedelta(days=int(days)))
    with get_conn() as c:
        n = c.execute("SELECT COUNT(*) AS n FROM audit_log WHERE timestamp < ?", (cutoff,)).fetchone()["n"]
        if n:
            c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('audit_purge', '1')")
            c.execute("DELETE FROM audit_log WHERE timestamp < ?", (cutoff,))
            c.execute("DELETE FROM settings WHERE key = 'audit_purge'")
    return n


def cancel_attendance(lecture_id, student_code, actor, doctor_id):
    """A student left in the middle: the doctor types the student's code and the attendance is cancelled
    (status Absent, note 'left_early', and the student cannot register again). Returns ok | not_enrolled | forbidden."""
    lec = _row("SELECT l.kind, l.group_label, c.academic_year, c.faculty_id FROM lectures l "
               "JOIN courses c ON c.course_id=l.course_id WHERE l.lecture_id = ?", (lecture_id,))
    stu = _row("SELECT student_code, academic_year, section_no, faculty_id FROM university_roster WHERE student_code = ?",
               (clean_digits(student_code).strip(),))
    if not lec or not stu or lec["faculty_id"] != scope() \
            or stu["faculty_id"] != lec["faculty_id"] or stu["academic_year"] != lec["academic_year"] or (
            lec["kind"] == "Section" and str(stu["section_no"]) != lec["group_label"]):
        return "not_enrolled"
    with get_conn() as c:
        if not _owns(c, lecture_id, doctor_id):
            return "forbidden"
        if c.execute("SELECT 1 FROM lectures WHERE lecture_id = ? AND lifecycle_state = 'Cancelled'", (lecture_id,)).fetchone():
            return "forbidden"                           # nothing is recorded for a cancelled lecture
        c.execute("""INSERT INTO attendance(student_code, lecture_id, status, note) VALUES (?,?,'Absent','left_early')
                     ON CONFLICT(student_code, lecture_id) DO UPDATE SET status='Absent', note='left_early'""",
                  (stu["student_code"], lecture_id))
        _enqueue_archive(c, _course_of_lecture(c, lecture_id))
        c.execute("INSERT INTO audit_log(actor, action, target, faculty_id) VALUES (?, 'cancel_attendance', ?, ?)",
                  (actor, f"{stu['student_code']} @ session {lecture_id}", lec["faculty_id"]))
    return "ok"


def close_lecture(lecture_id, doctor_id) -> int:
    """Close attendance: everyone enrolled (for a section: only that section's students) without a record
    becomes 'Absent'. Returns the number of absences created (-1 if the session isn't the doctor's)."""
    with get_conn() as c:
        if not _owns(c, lecture_id, doctor_id):
            return -1
        if c.execute("SELECT 1 FROM lectures WHERE lecture_id = ? AND lifecycle_state = 'Cancelled'", (lecture_id,)).fetchone():
            return 0                                     # a cancelled lecture never produces absences
        n = c.execute(
            """INSERT INTO attendance(student_code, lecture_id, status)
               SELECT r.student_code, l.lecture_id, 'Absent'
               FROM lectures l
               JOIN courses c ON c.course_id = l.course_id
               JOIN university_roster r ON r.academic_year = c.academic_year AND r.faculty_id = c.faculty_id
               WHERE l.lecture_id = ?
                 AND (l.kind = 'Lecture' OR l.group_label = CAST(r.section_no AS TEXT))
               ON CONFLICT(student_code, lecture_id) DO NOTHING""",
            (lecture_id,)).rowcount
        c.execute("UPDATE lectures SET attendance_closed = 1, attendance_code = NULL, code_secret = NULL, code_expires_at = NULL "
                  "WHERE lecture_id = ?", (lecture_id,))
        c.execute("DELETE FROM attendance_attempts WHERE lecture_id = ?", (lecture_id,))
        _enqueue_archive(c, _course_of_lecture(c, lecture_id))
    log_action(f"doctor#{doctor_id}", "close_attendance", f"session {lecture_id}: {n} absent")
    return n


# ----------------------------------------------------------------------------
# Cancel a lecture + student notifications
# ----------------------------------------------------------------------------
CANCEL_REASON_MIN, CANCEL_REASON_MAX = 3, 300


def _lecture_audience(c, lecture_id):
    """Student codes a lecture targets: same rule attendance uses (faculty + year; a section: only its group)."""
    return [r["student_code"] for r in c.execute(
        """SELECT r.student_code FROM lectures l
           JOIN courses k ON k.course_id = l.course_id
           JOIN university_roster r ON r.academic_year = k.academic_year AND r.faculty_id = k.faculty_id
           WHERE l.lecture_id = ? AND (l.kind = 'Lecture' OR l.group_label = CAST(r.section_no AS TEXT))""",
        (lecture_id,)).fetchall()]


def cancel_lecture(lecture_id, reason) -> str:
    """Cancel a lecture / section session: the course doctor (or the faculty admin / admin of that faculty) gives a REQUIRED
    reason. The session becomes 'Cancelled' (history is kept), the attendance code is switched off, NO absence is created and
    every targeted student gets ONE notification. A lecture whose attendance is already closed cannot be cancelled.
    Returns ok | already | bad_reason | closed | forbidden | no_lecture."""
    a = _require("doctor", "faculty_admin", "admin")
    reason = " ".join(str(reason or "").split())
    if len(reason) < CANCEL_REASON_MIN:
        return "bad_reason"
    reason = reason[:CANCEL_REASON_MAX]
    with get_conn() as c:
        lec = c.execute(
            """SELECT l.lecture_id, l.kind, l.group_label, l.lecture_number, l.attendance_closed, l.lifecycle_state,
                      l.date_created, k.course_name, k.doctor_name, k.doctor_id, k.faculty_id
               FROM lectures l JOIN courses k ON k.course_id = l.course_id WHERE l.lecture_id = ?""", (lecture_id,)).fetchone()
        if lec is None or lec["faculty_id"] != scope():
            return "no_lecture"
        if a["role"] == "doctor" and lec["doctor_id"] != a["id"]:
            return "forbidden"
        if lec["lifecycle_state"] == "Cancelled":
            return "already"
        if lec["attendance_closed"]:
            return "closed"
        now = _ts(config.now())
        n = c.execute(
            """UPDATE lectures SET lifecycle_state = 'Cancelled', attendance_closed = 1, attendance_code = NULL,
                      code_secret = NULL, code_expires_at = NULL, cancelled_at = ?, cancel_reason = ?, cancelled_by_user_id = ?
               WHERE lecture_id = ? AND attendance_closed = 0 AND (lifecycle_state IS NULL OR lifecycle_state <> 'Cancelled')""",
            (now, reason, a["id"], lecture_id)).rowcount
        if n != 1:                                        # lost a race with close / another cancel: nothing was changed
            return "already"
        c.execute("DELETE FROM attendance_attempts WHERE lecture_id = ?", (lecture_id,))
        _enqueue_archive(c, _course_of_lecture(c, lecture_id))
        payload = json.dumps({"course": lec["course_name"], "kind": lec["kind"], "group": lec["group_label"],
                              "number": lec["lecture_number"], "doctor": lec["doctor_name"], "date": lec["date_created"],
                              "reason": reason, "cancelled_at": now}, ensure_ascii=False)
        for code in _lecture_audience(c, lecture_id):
            c.execute("""INSERT INTO notifications(student_code, event_type, event_ref, dedupe_key, payload)
                         VALUES (?, 'lecture_cancelled', ?, ?, ?) ON CONFLICT(student_code, dedupe_key) DO NOTHING""",
                      (code, str(lecture_id), f"lecture_cancelled:{lecture_id}", payload))
    log_action(f"{a['role']}#{a['id']}", "cancel_lecture", f"session {lecture_id}", lec["faculty_id"])
    return "ok"


def list_notifications(student_code, limit=30):
    """The student's OWN notifications (newest first); the payload is decoded to a dict."""
    out = []
    for r in _rows("SELECT notification_id, event_type, payload, created_at, read_at FROM notifications "
                   "WHERE student_code = ? ORDER BY notification_id DESC LIMIT ?", (student_code, int(limit))):
        try:
            r["data"] = json.loads(r["payload"] or "{}")
        except ValueError:
            r["data"] = {}
        out.append(r)
    return out


def unread_notification_count(student_code) -> int:
    return _row("SELECT COUNT(*) AS n FROM notifications WHERE student_code = ? AND read_at IS NULL", (student_code,))["n"]


def mark_notifications_read(student_code) -> None:
    with get_conn() as c:
        now = _ts(config.now())       # never earlier than created_at (the DB stamps created_at itself, rounded): CHECK read_at >= created_at
        c.execute("UPDATE notifications SET read_at = CASE WHEN created_at > ? THEN created_at ELSE ? END "
                  "WHERE student_code = ? AND read_at IS NULL", (now, now, student_code))


def student_attendance_summary(student_code, year, kind="Lecture"):
    """Per-course attendance for ONE student and one kind (Lecture / Section)."""
    return _rows(
        """SELECT c.course_id, c.course_name,
                  COUNT(m.lecture_id) AS total,
                  COALESCE(SUM(CASE WHEN m.status = 'Present' THEN 1 ELSE 0 END), 0) AS present
           FROM courses c
           LEFT JOIN v_attendance_matrix m
                  ON m.course_id = c.course_id AND m.student_code = ? AND m.kind = ?
           WHERE c.academic_year = ?
             AND c.faculty_id = (SELECT faculty_id FROM university_roster WHERE student_code = ?)
           GROUP BY c.course_id, c.course_name ORDER BY c.course_name""",
        (student_code, kind, year, student_code),
    )


# ----------------------------------------------------------------------------
# Private planner  (every function requires the owner's student_code)
# ----------------------------------------------------------------------------
def add_task(student_code, title):
    with get_conn() as c:
        c.execute("INSERT INTO private_planner(student_code, task_title) VALUES (?,?)",
                  (student_code, title.strip()[:300]))


def list_tasks(student_code):
    return _rows("SELECT * FROM private_planner WHERE student_code=? ORDER BY is_completed, task_id DESC",
                 (student_code,))


def set_task_done(student_code, task_id, done):
    with get_conn() as c:   # student_code in WHERE = nobody can touch another student's task
        c.execute("UPDATE private_planner SET is_completed=? WHERE task_id=? AND student_code=?",
                  (int(bool(done)), task_id, student_code))


def delete_task(student_code, task_id):
    with get_conn() as c:
        c.execute("DELETE FROM private_planner WHERE task_id=? AND student_code=?", (task_id, student_code))


# ----------------------------------------------------------------------------
# Complaints
# ----------------------------------------------------------------------------
def add_complaint(student_code, ctype, content, kind="Complaint", faculty_id=None):
    """student_code=None -> anonymous (no identity is stored). kind: Complaint | Suggestion."""
    if kind not in ("Complaint", "Suggestion"):
        kind = "Complaint"
    fid = faculty_id if faculty_id is not None else _peek_scope()
    with get_conn() as c:
        c.execute("INSERT INTO complaints(student_code, type, content, kind, faculty_id) VALUES (?,?,?,?,?)",
                  (student_code, ctype, content.strip()[:2000], kind, fid))


def my_complaints(student_code):
    return _rows("SELECT complaint_id, kind, type, content, status, response, timestamp FROM complaints "
                 "WHERE student_code = ? ORDER BY complaint_id DESC", (student_code,))


_WHO = {"all": "1=1", "anonymous": "c.student_code IS NULL", "named": "c.student_code IS NOT NULL"}


def list_complaints(who="all", kind=None):
    """who: all | anonymous | named.  kind: None | Complaint | Suggestion."""
    _require("admin", "faculty_admin")
    return _rows(
        f"""SELECT c.complaint_id, c.kind, c.type, c.content, c.status, c.response, c.timestamp,
                   c.student_code, r.full_name
            FROM complaints c LEFT JOIN university_roster r ON r.student_code = c.student_code
            WHERE {_WHO[who]} AND (? IS NULL OR c.kind = ?) AND (? IS NULL OR c.faculty_id = ?)
            ORDER BY c.complaint_id DESC""",   # the condition comes from the constant dict above
        (kind, kind, *_sc()),
    )


def set_complaint_status(complaint_id, status, response=None, actor=""):
    _require("admin", "faculty_admin")
    if status not in config.COMPLAINT_STATUSES:
        return
    with get_conn() as c:
        if response is None:
            c.execute("UPDATE complaints SET status=? WHERE complaint_id=? AND (? IS NULL OR faculty_id = ?)",
                      (status, complaint_id, *_sc()))
        else:
            c.execute("UPDATE complaints SET status=?, response=? WHERE complaint_id=? AND (? IS NULL OR faculty_id = ?)",
                      (status, response.strip()[:2000], complaint_id, *_sc()))
    if actor:
        log_action(actor, "complaint_update", f"#{complaint_id} -> {status}")


# ----------------------------------------------------------------------------
# Chat (office hours)
# ----------------------------------------------------------------------------
def doctor_code(doctor_id) -> str:
    return f"DR{doctor_id}"


def _chat_course(c, course_id):
    return c.execute("SELECT course_id, doctor_id, academic_year, faculty_id FROM courses "
                     "WHERE course_id = ? AND faculty_id = ?", (course_id, scope())).fetchone()


def is_chat_open(course_id) -> bool:
    r = _row("SELECT chat_open FROM course_settings WHERE course_id=?", (course_id,))
    return bool(r["chat_open"]) if r else True


def set_chat_open(course_id, is_open, doctor_id):
    with get_conn() as c:
        if not _doctor_owns_course(c, course_id, doctor_id):
            return False
        c.execute("""INSERT INTO course_settings(course_id, chat_open) VALUES (?,?)
                     ON CONFLICT(course_id) DO UPDATE SET chat_open = excluded.chat_open""",
                  (course_id, int(bool(is_open))))
    return True


def send_message(sender, receiver, course_id, text, from_student=True) -> bool:
    """Server-side rules: the course must be in this faculty; a student writes only to THIS course's doctor
    (and only while the chat is open); a doctor answers only students of the course's year."""
    text = text.strip()[:1000]
    if not text:
        return False
    with get_conn() as c:
        course = _chat_course(c, course_id)
        if not course or course["doctor_id"] is None:
            return False
        dr = doctor_code(course["doctor_id"])
        student = receiver if not from_student else sender
        if (from_student and receiver != dr) or (not from_student and sender != dr):
            return False
        if not c.execute("SELECT 1 FROM university_roster WHERE student_code = ? AND academic_year = ? AND faculty_id = ?",
                         (student, course["academic_year"], course["faculty_id"])).fetchone():
            return False
        if from_student and not is_chat_open(course_id):
            return False
        c.execute("INSERT INTO chat_messages(sender_code, receiver_code, course_id, message_text) VALUES (?,?,?,?)",
                  (sender, receiver, course_id, text))
    return True


def get_conversation(course_id, a, b, limit=100):
    return _rows(
        """SELECT t.* FROM (
             SELECT m.* FROM chat_messages m JOIN courses k ON k.course_id = m.course_id
             WHERE m.course_id = ? AND k.faculty_id = ?
               AND ((m.sender_code=? AND m.receiver_code=?) OR (m.sender_code=? AND m.receiver_code=?))
             ORDER BY m.message_id DESC LIMIT ?
           ) AS t ORDER BY t.message_id""",
        (course_id, scope(), a, b, b, a, limit),
    )


def chat_partners(course_id, dr_code):
    """Students who have written to this doctor in this course."""
    return _rows(
        """SELECT DISTINCT m.sender_code AS code, COALESCE(r.full_name, m.sender_code) AS name
           FROM chat_messages m JOIN courses k ON k.course_id = m.course_id
                LEFT JOIN university_roster r ON r.student_code = m.sender_code
           WHERE m.course_id = ? AND m.receiver_code = ? AND k.faculty_id = ?""",
        (course_id, dr_code, scope()),
    )


# ----------------------------------------------------------------------------
# Analytics (all read from v_attendance_matrix)
# ----------------------------------------------------------------------------
def attendance_by_group(kind="Lecture") -> pd.DataFrame:
    return _df(
        f"""SELECT academic_year, department,
                  {_present()} AS present, {_absent()} AS absent, {_rate()} AS rate
           FROM v_attendance_matrix WHERE (? IS NULL OR kind = ?) AND (? IS NULL OR faculty_id = ?)
           GROUP BY academic_year, department ORDER BY academic_year, department""",
        (kind, kind, *_sc()),
    )


def attendance_trend(year=None, kind="Lecture") -> pd.DataFrame:
    return _df(
        f"""SELECT lecture_date, {_rate()} AS rate
           FROM v_attendance_matrix WHERE (? IS NULL OR academic_year = ?) AND (? IS NULL OR kind = ?)
             AND (? IS NULL OR faculty_id = ?)
           GROUP BY lecture_date ORDER BY lecture_date""",
        (year, year, kind, kind, *_sc()),
    )


def early_warning(threshold=75, min_lectures=1, kind=None) -> pd.DataFrame:
    """Students below `threshold`% in any course/kind (with at least `min_lectures` closed sessions)."""
    return _df(
        f"""SELECT student_code, full_name, academic_year, department, study_type, course_name, kind,
                  {_present()} AS present, COUNT(*) AS total, {_rate()} AS rate
           FROM v_attendance_matrix WHERE (? IS NULL OR kind = ?) AND (? IS NULL OR faculty_id = ?)
           GROUP BY student_code, full_name, academic_year, department, study_type, course_id, course_name, kind
           HAVING COUNT(*) >= ? AND 100.0 * {_present()} / COUNT(*) < ?
           ORDER BY rate, full_name""",
        (kind, kind, *_sc(), min_lectures, threshold),
    )


# ----------------------------------------------------------------------------
# Live attendance + dashboard statistics
# ----------------------------------------------------------------------------
def attendance_record(student_code, lecture_id):
    return _row("SELECT status, timestamp, note FROM attendance WHERE student_code=? AND lecture_id=?",
                (student_code, lecture_id))


def lecture_attendees(lecture_id, doctor_id):
    """Who has marked present so far (ONLY for the doctor who owns the session)."""
    with get_conn() as c:
        if not _owns(c, lecture_id, doctor_id):
            return []
    return _rows(
        """SELECT r.full_name, r.student_code, r.academic_year, r.study_type, r.section_no, a.timestamp
           FROM attendance a JOIN university_roster r ON r.student_code = a.student_code
           WHERE a.lecture_id = ? AND a.status = 'Present'
           ORDER BY a.timestamp DESC""",
        (lecture_id,),
    )


def doctor_stats(doctor_id):
    one = lambda sql, p=(doctor_id,): _row(sql, p)["n"]
    today = config.now().strftime("%Y-%m-%d 00:00:00")
    return {
        "courses": one("SELECT COUNT(*) AS n FROM courses WHERE doctor_id = ?"),
        "students": one("""SELECT COUNT(DISTINCT r.student_code) AS n FROM courses c
                           JOIN university_roster r ON r.academic_year = c.academic_year
                                                    AND r.faculty_id = c.faculty_id
                           WHERE c.doctor_id = ?"""),
        "lectures": one("""SELECT COUNT(*) AS n FROM lectures l JOIN courses c ON c.course_id = l.course_id
                           WHERE c.doctor_id = ? AND l.kind = 'Lecture'"""),
        "today_present": one("""SELECT COUNT(*) AS n FROM attendance a
                                JOIN lectures l ON l.lecture_id = a.lecture_id
                                JOIN courses c ON c.course_id = l.course_id
                                WHERE c.doctor_id = ? AND a.status = 'Present' AND a.timestamp >= ?""",
                             (doctor_id, today)),
    }


def at_risk_count(threshold=75, min_lectures=3) -> int:
    """Students below the attendance threshold in some course (cached 30 s: it scans the attendance history)."""
    return _cached(("at_risk", scope(), threshold, min_lectures), 30,
                   lambda: int(early_warning(threshold, min_lectures)["student_code"].nunique()))


def admin_stats():
    """Numbers of the CURRENT faculty."""
    sc = _sc()
    n = lambda sql: _row(sql, sc)["n"]
    avg = _cached(("avg_rate", scope()), 30, lambda: _row(
        f"SELECT {_rate()} AS n FROM v_attendance_matrix WHERE (? IS NULL OR faculty_id = ?)", sc)["n"])
    return {
        "roster": n("SELECT COUNT(*) AS n FROM university_roster WHERE (? IS NULL OR faculty_id = ?)"),
        "activated": n("SELECT COUNT(*) AS n FROM users WHERE role='student' AND (? IS NULL OR faculty_id = ?)"),
        "open_complaints": n("SELECT COUNT(*) AS n FROM complaints WHERE status != 'Resolved' "
                             "AND (? IS NULL OR faculty_id = ?)"),
        "doctors": n("SELECT COUNT(*) AS n FROM users WHERE role='doctor' AND (? IS NULL OR faculty_id = ?)"),
        "courses": n("SELECT COUNT(*) AS n FROM courses WHERE (? IS NULL OR faculty_id = ?)"),
        "halls": n("SELECT COUNT(*) AS n FROM halls WHERE (? IS NULL OR faculty_id = ?)"),
        "avg_rate": avg,
    }


# ----------------------------------------------------------------------------
# Password management, registered students, audit log
# ----------------------------------------------------------------------------
# NOTE: passwords are stored as bcrypt hashes and can NEVER be read back.
# "Forgot password" = admin generates a temporary one (shown once) and the user must change it.
# Every password change bumps users.session_epoch, which signs the account out of all OTHER open sessions.
def change_password(user_id, new_pw):
    """Returns ok | same | not_found | short | long | weak."""
    problem = config.password_problem(new_pw)
    if problem:
        return problem
    row = _row("SELECT password_hash FROM users WHERE id=?", (user_id,))
    if row is None:
        return "not_found"
    if _check_password(new_pw, row["password_hash"]):
        return "same"
    with get_conn() as c:
        c.execute("UPDATE users SET password_hash=?, must_change_password=0, session_epoch = session_epoch + 1 "
                  "WHERE id=?", (hash_password(new_pw), user_id))
    log_action(f"user#{user_id}", "change_password", "")
    return "ok"


def reset_user_password(user_id, actor, actor_role=None):
    """Admin-generated TEMPORARY password (shown once); the user must change it at next login.
    The caller must be a verified system/college admin (no default role any more: no actor = None). `actor_role` is only an
    assertion that must match the verified role. Only the faculty's own accounts can be reset from inside a faculty, and a
    faculty admin can never reset another faculty admin or the system admin. Returns the temporary password or None."""
    ar = _verified_role(actor_role)
    if ar not in ("admin", "faculty_admin", _SYSTEM):
        return None
    try:
        _require("admin", "faculty_admin")
    except PermissionDenied:
        return None
    u = _row("SELECT id, email, role FROM users WHERE id = ? AND (? IS NULL OR faculty_id = ?)", (user_id, *_sc()))
    if not u or (ar == "faculty_admin" and u["role"] in ("admin", "faculty_admin")):
        return None
    temp = secrets.token_urlsafe(9)
    with get_conn() as c:
        c.execute("UPDATE users SET password_hash=?, must_change_password=1, session_epoch = session_epoch + 1 "
                  "WHERE id=?", (hash_password(temp), user_id))
        c.execute("INSERT INTO audit_log(actor, action, target, faculty_id) VALUES (?, 'reset_password', ?, ?)",
                  (actor, u["email"], scope()))
    return temp


def reset_student_password(student_code, actor, actor_role=None):
    u = _row("SELECT id FROM users WHERE student_code=? AND role='student' AND (? IS NULL OR faculty_id = ?)",
             (student_code, *_sc()))
    return reset_user_password(u["id"], actor, actor_role) if u else None


def set_recovery_email(user_id, email):
    """Returns ok | taken (the address already belongs to another account)."""
    e = email.strip().lower()
    if not _EMAIL_ANY.match(e):
        return "invalid_email"
    if _email_in_use(e, user_id):
        return "taken"
    try:
        with get_conn() as c:
            c.execute("UPDATE users SET recovery_email = ? WHERE id = ?", (e, user_id))
    except IntegrityError:
        return "taken"
    return "ok"


def check_password_of(user_id, password) -> bool:
    row = _row("SELECT password_hash FROM users WHERE id = ?", (user_id,))
    return bool(row) and _check_password(password, row["password_hash"])


# ---- forgot password: emailed one-time code ---------------------------------
RESET_TTL_MIN, RESET_MAX_ATTEMPTS, RESET_MAX_PER_HOUR = 10, 5, 3


def find_user_for_reset(email):
    """The user whose login email OR recovery email equals `email` (None if nobody; a login e-mail wins)."""
    e = email.strip().lower()
    return _row("SELECT id, email, recovery_email, role FROM users WHERE email = ? OR recovery_email = ? "
                "ORDER BY CASE WHEN email = ? THEN 0 ELSE 1 END, id LIMIT 1", (e, e, e))


def create_reset_code(user_id):
    """Returns (status, code). status: ok | rate_limited. Older unused codes are invalidated."""
    with get_conn() as c:
        recent = c.execute("SELECT COUNT(*) AS n FROM password_resets WHERE user_id = ? AND created_at > ?",
                           (user_id, _ts(config.now() - timedelta(hours=1)))).fetchone()["n"]
        if recent >= RESET_MAX_PER_HOUR:
            return "rate_limited", None
        c.execute("UPDATE password_resets SET used = 1 WHERE user_id = ? AND used = 0", (user_id,))
        code = f"{secrets.randbelow(10 ** 6):06d}"
        salt = secrets.token_hex(8)
        c.execute("INSERT INTO password_resets(user_id, code_hash, expires_at) VALUES (?,?,?)",
                  (user_id, f"{salt}${_code_hash(user_id, salt, code)}",
                   _ts(config.now() + timedelta(minutes=RESET_TTL_MIN))))
    return "ok", code


def complete_reset(user_id, code, new_password):
    """Check the emailed code and set the new password. Returns:
    ok | bad_code | expired | locked | no_code | same | short | long | weak"""
    problem = config.password_problem(new_password)
    if problem:
        return problem
    with get_conn() as c:
        row = c.execute("SELECT * FROM password_resets WHERE user_id = ? AND used = 0 ORDER BY id DESC LIMIT 1",
                        (user_id,)).fetchone()
        if row is None:
            return "no_code"
        if row["attempts"] >= RESET_MAX_ATTEMPTS:
            return "locked"
        if row["expires_at"] < _ts():
            return "expired"
        salt, digest = row["code_hash"].split("$", 1)
        if not hmac.compare_digest(_code_hash(user_id, salt, clean_digits(code).strip()), digest):
            c.execute("UPDATE password_resets SET attempts = attempts + 1 WHERE id = ?", (row["id"],))
            return "bad_code"
        old = c.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
        if old and _check_password(new_password, old["password_hash"]):
            return "same"
        c.execute("UPDATE password_resets SET used = 1 WHERE id = ?", (row["id"],))
        c.execute("UPDATE users SET password_hash = ?, must_change_password = 0, session_epoch = session_epoch + 1 "
                  "WHERE id = ?", (hash_password(new_password), user_id))
    log_action(f"user#{user_id}", "password_reset_by_code", "")
    return "ok"


def list_audit(limit=20):
    _require("admin", "faculty_admin")
    return _rows("SELECT * FROM audit_log WHERE (? IS NULL OR faculty_id = ?) ORDER BY id DESC LIMIT ?",
                 (*_sc(), limit))


def registered_students(year=None):
    return _rows(
        """SELECT r.student_code, r.full_name, r.academic_year, r.department, r.study_type, r.section_no,
                  u.email, u.recovery_email, u.created_at
           FROM users u JOIN university_roster r ON r.student_code = u.student_code
           WHERE u.role = 'student' AND (? IS NULL OR r.academic_year = ?) AND (? IS NULL OR r.faculty_id = ?)
           ORDER BY r.academic_year, r.full_name""",
        (year, year, *_sc()),
    )


def roster_by_year(year):
    return _rows(
        """SELECT r.student_code, r.full_name, r.faculty_email, r.department, r.study_type, r.section_no,
                  CASE WHEN u.id IS NOT NULL THEN 1 ELSE 0 END AS registered
           FROM university_roster r LEFT JOIN users u ON u.student_code = r.student_code
           WHERE r.academic_year = ? AND (? IS NULL OR r.faculty_id = ?) ORDER BY r.full_name""",
        (year, *_sc()),
    )


# ----------------------------------------------------------------------------
# Halls & timetable
# ----------------------------------------------------------------------------
def add_hall(name, kind, capacity, latitude=None, longitude=None, radius_m=30):
    _require("admin", "faculty_admin")
    fid = scope()
    if fid is None:
        return "no_faculty"
    try:
        with get_conn() as c:
            c.execute("INSERT INTO halls(faculty_id, name, kind, capacity, latitude, longitude, radius_m) VALUES (?,?,?,?,?,?,?)",
                      (fid, name.strip(), kind, int(capacity), latitude, longitude, int(radius_m)))
        return "ok"
    except IntegrityError:
        return "exists"


def update_hall(hall_id, name, kind, capacity, latitude, longitude, radius_m):
    a = _require("admin", "faculty_admin")
    try:
        with get_conn() as c:
            before = c.execute("SELECT name, kind, capacity, latitude, longitude, radius_m FROM halls WHERE hall_id=? AND (? IS NULL OR faculty_id = ?)",
                               (hall_id, *_sc())).fetchone()
            c.execute("UPDATE halls SET name=?, kind=?, capacity=?, latitude=?, longitude=?, radius_m=? "
                      "WHERE hall_id=? AND (? IS NULL OR faculty_id = ?)",
                      (name.strip(), kind, int(capacity), latitude, longitude, int(radius_m), hall_id, *_sc()))
        if before is not None:
            new = {"name": name.strip(), "kind": kind, "capacity": int(capacity), "latitude": latitude, "longitude": longitude, "radius_m": int(radius_m)}
            log_action(f"{a['role']}#{a['id']}", "update_hall", f"hall:{hall_id} " + _diff(dict(before), new, list(new)))
        return "ok"
    except IntegrityError:
        return "exists"


def halls_usage():
    """Which course / doctor / session type uses each hall (for the admin's overview)."""
    return _rows(
        """SELECT h.hall_id, h.name, h.kind, h.latitude, h.longitude, h.radius_m,
                  c.course_name, c.doctor_name, s.session_type, s.group_label
           FROM halls h LEFT JOIN schedule s ON s.hall_id = h.hall_id
                        LEFT JOIN courses c ON c.course_id = s.course_id
           WHERE (? IS NULL OR h.faculty_id = ?)
           ORDER BY h.name, c.course_name""", _sc())


def courses_without_location():
    """Courses with timetable sessions whose hall has no GPS point yet (attendance would fall back
    to the faculty-wide point)."""
    return _rows(
        """SELECT DISTINCT c.course_name, c.doctor_name, s.session_type
           FROM schedule s JOIN courses c ON c.course_id = s.course_id JOIN halls h ON h.hall_id = s.hall_id
           WHERE (h.latitude IS NULL OR h.longitude IS NULL) AND (? IS NULL OR c.faculty_id = ?)
           ORDER BY c.course_name""", _sc())


def list_halls():
    return _rows("SELECT * FROM halls WHERE (? IS NULL OR faculty_id = ?) AND archived_at IS NULL ORDER BY kind, name", _sc())


def add_slot(course_id, hall_id, session_type, group_label, day, start, end):
    """Insert a timetable slot after checking three kinds of clash.
    Returns: ok | time_invalid | no_course | foreign_hall | hall_conflict | doctor_conflict | year_conflict"""
    _require("admin", "faculty_admin")
    if start >= end:
        return "time_invalid"
    course = _row("SELECT doctor_id, academic_year, faculty_id FROM courses WHERE course_id=?", (course_id,))
    if course is None or course["faculty_id"] != scope():
        return "no_course"
    hall = _row("SELECT faculty_id FROM halls WHERE hall_id=?", (hall_id,))
    if hall is None or hall["faculty_id"] != course["faculty_id"]:
        return "foreign_hall"
    overlap = "s.day_of_week = ? AND s.start_time < ? AND s.end_time > ?"
    with get_conn() as c:
        if c.execute(f"SELECT 1 FROM schedule s WHERE s.hall_id = ? AND {overlap}",
                     (hall_id, day, end, start)).fetchone():
            return "hall_conflict"
        if course["doctor_id"] and c.execute(
                f"SELECT 1 FROM schedule s JOIN courses k ON k.course_id = s.course_id "
                f"WHERE k.doctor_id = ? AND {overlap}", (course["doctor_id"], day, end, start)).fetchone():
            return "doctor_conflict"
        # same faculty only (BUG-01: a lecture of another faculty must never block this one)
        if session_type == "Lecture" and c.execute(
                f"SELECT 1 FROM schedule s JOIN courses k ON k.course_id = s.course_id "
                f"WHERE k.faculty_id = ? AND k.academic_year = ? AND s.session_type = 'Lecture' AND {overlap}",
                (course["faculty_id"], course["academic_year"], day, end, start)).fetchone():
            return "year_conflict"
        c.execute(
            """INSERT INTO schedule(course_id, hall_id, session_type, group_label, day_of_week, start_time, end_time)
               VALUES (?,?,?,?,?,?,?)""",
            (course_id, hall_id, session_type, str(group_label or ""), day, start, end),
        )
    return "ok"


def list_schedule(year=None, doctor_id=None, hall_id=None):
    return _rows(
        """SELECT s.slot_id, s.day_of_week, s.start_time, s.end_time, s.session_type, s.group_label,
                  c.course_id, c.course_name, c.doctor_name, c.academic_year,
                  h.name AS hall_name, h.kind AS hall_kind
           FROM schedule s
           JOIN courses c ON c.course_id = s.course_id
           JOIN halls h   ON h.hall_id = s.hall_id
           WHERE (? IS NULL OR c.academic_year = ?)
             AND (? IS NULL OR c.doctor_id = ?)
             AND (? IS NULL OR s.hall_id = ?)
             AND (? IS NULL OR c.faculty_id = ?)
           ORDER BY s.day_of_week, s.start_time""",
        (year, year, doctor_id, doctor_id, hall_id, hall_id, *_sc()),
    )


def delete_slot(slot_id):
    _require("admin", "faculty_admin")
    with get_conn() as c:
        c.execute("DELETE FROM schedule WHERE slot_id = ? AND course_id IN "
                  "(SELECT course_id FROM courses WHERE faculty_id = ?)", (slot_id, scope()))


# ----------------------------------------------------------------------------
# Dean analytics: doctors' progress + attendance by department / doctor
# ----------------------------------------------------------------------------
def doctor_overview() -> pd.DataFrame:
    """One row per course: syllabus progress (last LECTURE / planned) and lecture attendance."""
    df = _df(
        f"""SELECT c.course_id, c.course_name, c.doctor_id, c.doctor_name, c.academic_year, c.planned_lectures,
                  COALESCE((SELECT MAX(lecture_number) FROM lectures l
                             WHERE l.course_id = c.course_id AND l.kind = 'Lecture'), 0) AS last_lecture,
                  (SELECT topic_covered FROM lectures l WHERE l.course_id = c.course_id AND l.kind = 'Lecture'
                    ORDER BY lecture_number DESC LIMIT 1) AS last_topic,
                  (SELECT MAX(date_created) FROM lectures l
                    WHERE l.course_id = c.course_id AND l.kind = 'Lecture') AS last_date,
                  (SELECT {_rate('m.status')}
                     FROM v_attendance_matrix m WHERE m.course_id = c.course_id AND m.kind = 'Lecture') AS attendance_rate
           FROM courses c WHERE (? IS NULL OR c.faculty_id = ?)
           ORDER BY c.doctor_name, c.course_name""", _sc()
    )
    df["progress"] = (100.0 * df["last_lecture"] / df["planned_lectures"]).clip(upper=100).round(1)
    last = pd.to_datetime(df["last_date"], errors="coerce")
    # TIMESTAMP(0) rounds to the nearest second, so a brand-new row can be "0.4 s in the future": clip at 0
    df["days_since"] = (pd.Timestamp(config.now()) - last).dt.days.clip(lower=0).astype("float64")   # NaN = never
    return df.drop(columns=["last_date"])


def attendance_by_department(year=None, kind="Lecture") -> pd.DataFrame:
    return _df(
        f"""SELECT department, {_present()} AS present, {_absent()} AS absent, {_rate()} AS rate
           FROM v_attendance_matrix WHERE (? IS NULL OR academic_year = ?) AND (? IS NULL OR kind = ?)
             AND (? IS NULL OR faculty_id = ?)
           GROUP BY department ORDER BY department""",
        (year, year, kind, kind, *_sc()),
    )


def attendance_by_doctor(kind="Lecture") -> pd.DataFrame:
    return _df(
        f"""SELECT c.doctor_name, {_present('m.status')} AS present, {_absent('m.status')} AS absent,
                  {_rate('m.status')} AS rate
           FROM v_attendance_matrix m JOIN courses c ON c.course_id = m.course_id
           WHERE (? IS NULL OR m.kind = ?) AND (? IS NULL OR m.faculty_id = ?)
           GROUP BY c.doctor_id, c.doctor_name ORDER BY c.doctor_name""",
        (kind, kind, *_sc()),
    )


def attendance_doctor_department(kind="Lecture") -> pd.DataFrame:
    return _df(
        f"""SELECT c.doctor_id, c.doctor_name, m.department, {_rate('m.status')} AS rate
           FROM v_attendance_matrix m JOIN courses c ON c.course_id = m.course_id
           WHERE (? IS NULL OR m.kind = ?) AND (? IS NULL OR m.faculty_id = ?)
           GROUP BY c.doctor_id, c.doctor_name, m.department""",
        (kind, kind, *_sc()),
    )


# ----------------------------------------------------------------------------
# Quizzes & projects (announced by the doctor, visible to the course's students)
# ----------------------------------------------------------------------------
def add_assignment(course_id, doctor_id, kind, title, description, link, due_at):
    if kind not in ("Quiz", "Project"):
        return "bad_kind"
    with get_conn() as c:
        if not _doctor_owns_course(c, course_id, doctor_id):
            return "forbidden"
        c.execute("INSERT INTO assignments(course_id, doctor_id, kind, title, description, link, due_at) "
                  "VALUES (?,?,?,?,?,?,?)",
                  (course_id, doctor_id, kind, title.strip()[:200], description.strip()[:2000], link.strip()[:500], due_at))
    return "ok"


def list_assignments(year=None, doctor_id=None):
    return _rows(
        """SELECT a.assignment_id, a.kind, a.title, a.description, a.link, a.due_at, a.created_at,
                  c.course_name, c.doctor_name, c.academic_year
           FROM assignments a JOIN courses c ON c.course_id = a.course_id
           WHERE (? IS NULL OR c.academic_year = ?) AND (? IS NULL OR c.doctor_id = ?)
             AND (? IS NULL OR c.faculty_id = ?)
           ORDER BY a.due_at""",
        (year, year, doctor_id, doctor_id, *_sc()),
    )


def delete_assignment(assignment_id, doctor_id):
    with get_conn() as c:
        c.execute("DELETE FROM assignments WHERE assignment_id = ? AND doctor_id = ?", (assignment_id, doctor_id))


def due_soon(year, days=3):
    now = config.now()
    return _rows(
        """SELECT a.kind, a.title, a.due_at, c.course_name
           FROM assignments a JOIN courses c ON c.course_id = a.course_id
           WHERE c.academic_year = ? AND a.due_at >= ? AND a.due_at <= ? AND (? IS NULL OR c.faculty_id = ?)
           ORDER BY a.due_at""",
        (year, now.strftime("%Y-%m-%d %H:%M"), (now + timedelta(days=days)).strftime("%Y-%m-%d %H:%M"), *_sc()),
    )


# ============================================================================================================================
# Phase 1.3 - Excel archive queue, registered courses (enrolments), manual attendance requests + doctor PIN
# ============================================================================================================================
ARCHIVE_JOB = "excel_archive_refresh"


def _enqueue_archive(c, course_id):
    """Queue ONE 'refresh the Excel files of this course' job (a second request while one is waiting is a no-op).
    Runs inside the caller's transaction: if the attendance change is rolled back, so is the job. Failure of the Excel
    export itself can never undo attendance (the worker runs later, on its own)."""
    row = c.execute("SELECT faculty_id FROM courses WHERE course_id = ?", (course_id,)).fetchone()
    if row is None:
        return
    c.execute("""INSERT INTO export_jobs(job_type, faculty_id, course_id, dedupe_key) VALUES (?, ?, ?, ?)
                 ON CONFLICT (job_type, dedupe_key) WHERE status IN ('Pending','Running') DO NOTHING""",
              (ARCHIVE_JOB, row["faculty_id"], course_id, f"course:{course_id}"))


def _course_of_lecture(c, lecture_id):
    r = c.execute("SELECT course_id FROM lectures WHERE lecture_id = ?", (lecture_id,)).fetchone()
    return r["course_id"] if r else None


def request_archive_refresh(course_id) -> str:
    """Admin / faculty admin: rebuild the Excel files of a course of the current faculty. ok | no_course"""
    _require("admin", "faculty_admin")
    with get_conn() as c:
        if c.execute("SELECT 1 FROM courses WHERE course_id = ? AND faculty_id = ?", (course_id, scope())).fetchone() is None:
            return "no_course"
        _enqueue_archive(c, course_id)
    log_action(f"{current_actor()['role']}", "archive_refresh_requested", f"course:{course_id}")
    return "ok"


def _student_actor(student_code):
    """The caller must be that student (or a trusted script). Returns the cleaned code."""
    a = current_actor()
    code = clean_digits(student_code).strip()
    if a is None:
        raise PermissionDenied("no authenticated actor")
    if a["role"] == _SYSTEM:
        return code
    r = _row("SELECT student_code FROM users WHERE id = ? AND role = 'student'", (a["id"],))
    if not r or r["student_code"] != code:
        raise PermissionDenied("a student can only act for himself")
    return code


# ---------------------------------------------------------------------------- registered courses (enrolments)
def list_enrollments(course_id=None, student_code=None, status="Active"):
    """Enrolments of the CURRENT faculty, newest first."""
    return _rows(
        """SELECT e.enrollment_id, e.student_code, r.full_name, r.academic_year AS student_year, r.section_no, e.course_id,
                  c.course_name, c.academic_year, c.semester, e.status, e.started_at, e.ended_at, e.cancel_reason
           FROM course_enrollments e
           JOIN courses c ON c.course_id = e.course_id
           JOIN university_roster r ON r.student_code = e.student_code
           WHERE c.faculty_id = ? AND (? IS NULL OR e.course_id = ?) AND (? IS NULL OR e.student_code = ?)
                 AND (? IS NULL OR e.status = ?)
           ORDER BY e.enrollment_id DESC""",
        (scope(), course_id, course_id, student_code, student_code, status, status))


def enroll_student(student_code, course_id) -> str:
    """Register one student in one course. ok | already | no_student | no_course | year_mismatch | forbidden"""
    a = _require("admin", "faculty_admin")
    code = clean_digits(student_code).strip()
    with get_conn() as c:
        course = c.execute("SELECT course_id, academic_year, faculty_id, archived_at FROM courses WHERE course_id = ?", (course_id,)).fetchone()
        if course is None or course["faculty_id"] != scope() or course["archived_at"]:
            return "no_course"
        stu = c.execute("SELECT student_code, academic_year, faculty_id FROM university_roster WHERE student_code = ?", (code,)).fetchone()
        if stu is None or stu["faculty_id"] != course["faculty_id"]:
            return "no_student"
        if stu["academic_year"] != course["academic_year"]:
            return "year_mismatch"
        n = c.execute("""INSERT INTO course_enrollments(student_code, course_id, enrolled_by_user_id) VALUES (?, ?, ?)
                         ON CONFLICT (student_code, course_id) WHERE status = 'Active' DO NOTHING""",
                      (code, course_id, a["id"])).rowcount
        if n == 0:
            return "already"
    log_action(f"{a['role']}#{a['id']}", "enroll_student", f"{code} -> course:{course_id}")
    return "ok"


def enroll_course_from_roster(course_id) -> int:
    """One reviewed click: register every roster student of the course's faculty + year (for a course, all sections) who is not
    registered yet. Returns how many were added (-1 when the course is not in this faculty)."""
    a = _require("admin", "faculty_admin")
    with get_conn() as c:
        course = c.execute("SELECT academic_year, faculty_id, archived_at FROM courses WHERE course_id = ?", (course_id,)).fetchone()
        if course is None or course["faculty_id"] != scope() or course["archived_at"]:
            return -1
        n = c.execute(
            """INSERT INTO course_enrollments(student_code, course_id, enrolled_by_user_id)
               SELECT r.student_code, ?, ? FROM university_roster r WHERE r.faculty_id = ? AND r.academic_year = ?
               ON CONFLICT (student_code, course_id) WHERE status = 'Active' DO NOTHING""",
            (course_id, a["id"], course["faculty_id"], course["academic_year"])).rowcount
    log_action(f"{a['role']}#{a['id']}", "enroll_from_roster", f"course:{course_id}: {n} added")
    return int(n)


def cancel_enrollment(enrollment_id, reason) -> str:
    """Cancel (never delete) a registration: the history stays. ok | bad_reason | no_enrollment | not_active"""
    a = _require("admin", "faculty_admin")
    reason = " ".join(str(reason or "").split())
    if len(reason) < 3:
        return "bad_reason"
    with get_conn() as c:
        e = c.execute("""SELECT e.status, c.faculty_id FROM course_enrollments e JOIN courses c ON c.course_id = e.course_id
                         WHERE e.enrollment_id = ?""", (enrollment_id,)).fetchone()
        if e is None or e["faculty_id"] != scope():
            return "no_enrollment"
        if e["status"] != "Active":
            return "not_active"
        now = _ts(config.now())          # never earlier than started_at (the database rounds its own clock): CHECK ended_at >= started_at
        c.execute("""UPDATE course_enrollments SET status = 'Cancelled', ended_at = CASE WHEN started_at > ? THEN started_at ELSE ? END,
                            cancelled_by_user_id = ?, cancel_reason = ?
                     WHERE enrollment_id = ? AND status = 'Active'""",
                  (now, now, a["id"], reason[:300], enrollment_id))
    log_action(f"{a['role']}#{a['id']}", "cancel_enrollment", f"enrollment:{enrollment_id}")
    return "ok"


def student_registered_courses(student_code):
    """A student's Active registrations (shown to the student himself)."""
    code = _student_actor(student_code)
    return _rows("""SELECT c.course_name, c.doctor_name, c.academic_year, c.semester, e.started_at
                    FROM course_enrollments e JOIN courses c ON c.course_id = e.course_id
                    WHERE e.student_code = ? AND e.status = 'Active' ORDER BY c.course_name""", (code,))


# ---------------------------------------------------------------------------- doctor PIN (confirmation code)
PIN_LEN = 6
PIN_MAX_FAILS = 5
PIN_LOCK_MIN = 15


def _pin_problem(pin) -> str:
    pin = clean_digits(pin).strip()
    if len(pin) != PIN_LEN or not pin.isdigit():
        return "bad_format"
    if len(set(pin)) == 1 or pin in "0123456789" or pin in "9876543210":
        return "weak"
    return ""


def has_doctor_pin() -> bool:
    a = _require("doctor")
    return _row("SELECT 1 FROM doctor_pins WHERE user_id = ?", (a["id"],)) is not None


def set_doctor_pin(account_password, pin) -> str:
    """The doctor sets (or changes) his personal confirmation code. It needs his ACCOUNT password; only a bcrypt hash is stored.
    ok | bad_password | bad_format | weak"""
    a = _require("doctor")
    problem = _pin_problem(pin)
    if problem:
        return problem
    u = _row("SELECT password_hash FROM users WHERE id = ?", (a["id"],))
    if not u or not _check_password(account_password or "", u["password_hash"]):
        return "bad_password"
    with _BCRYPT_SLOTS:
        h = bcrypt.hashpw(clean_digits(pin).strip().encode(), bcrypt.gensalt(rounds=config.BCRYPT_ROUNDS)).decode()
    with get_conn() as c:
        c.execute("""INSERT INTO doctor_pins(user_id, pin_hash, fails, locked_until, set_at) VALUES (?, ?, 0, NULL, ?)
                     ON CONFLICT(user_id) DO UPDATE SET pin_hash = excluded.pin_hash, fails = 0, locked_until = NULL,
                                                        set_at = excluded.set_at""",
                  (a["id"], h, _ts(config.now())))
    log_action(f"doctor#{a['id']}", "doctor_pin_set", "")
    return "ok"


def reset_doctor_pin(doctor_id) -> str:
    """Faculty admin / admin removes a doctor's PIN (he must set a new one). ok | no_doctor"""
    a = _require("admin", "faculty_admin")
    with get_conn() as c:
        if c.execute("SELECT 1 FROM users WHERE id = ? AND role = 'doctor' AND faculty_id = ?", (doctor_id, scope())).fetchone() is None:
            return "no_doctor"
        c.execute("DELETE FROM doctor_pins WHERE user_id = ?", (doctor_id,))
    log_action(f"{a['role']}#{a['id']}", "doctor_pin_reset", f"doctor:{doctor_id}")
    return "ok"


# ---------------------------------------------------------------------------- exceptional manual attendance
MANUAL_REASON_MIN, MANUAL_REASON_MAX = 3, 300
MANUAL_MAX_PER_DAY = 3


def _eligible(c, student_code, lec):
    stu = c.execute("SELECT academic_year, section_no, faculty_id FROM university_roster WHERE student_code = ?", (student_code,)).fetchone()
    if stu is None or stu["academic_year"] != lec["academic_year"] or stu["faculty_id"] != lec["faculty_id"]:
        return False
    return not (lec["kind"] == "Section" and str(stu["section_no"]) != lec["group_label"])


_LEC_SQL = """SELECT l.lecture_id, l.kind, l.group_label, l.lifecycle_state, l.attendance_closed, l.course_id,
                     k.academic_year, k.faculty_id, k.doctor_id, k.course_name, l.lecture_number
              FROM lectures l JOIN courses k ON k.course_id = l.course_id WHERE l.lecture_id = ?"""


def request_manual_attendance(student_code, lecture_id, reason) -> str:
    """A student asks the doctor to confirm that he WAS in the room although the normal check failed.
    ok | bad_reason | no_lecture | not_enrolled | lecture_cancelled | already | cancelled | pending | too_many"""
    code = _student_actor(student_code)
    reason = " ".join(str(reason or "").split())
    if len(reason) < MANUAL_REASON_MIN:
        return "bad_reason"
    now = config.now()
    with get_conn() as c:
        lec = c.execute(_LEC_SQL, (lecture_id,)).fetchone()
        if lec is None:
            return "no_lecture"
        if not _eligible(c, code, lec):
            return "not_enrolled"
        if lec["lifecycle_state"] == "Cancelled":
            return "lecture_cancelled"
        old = c.execute("SELECT status, note FROM attendance WHERE student_code = ? AND lecture_id = ?", (code, lecture_id)).fetchone()
        if old and old["status"] == "Present":
            return "already"
        if old and old["note"] == "left_early":
            return "cancelled"                              # the doctor sent him out: no request can undo that
        if c.execute("SELECT 1 FROM attendance_requests WHERE student_code = ? AND lecture_id = ? AND state = 'Pending'",
                     (code, lecture_id)).fetchone():
            return "pending"
        day = _ts(now - timedelta(days=1))
        if c.execute("SELECT COUNT(*) AS n FROM attendance_requests WHERE student_code = ? AND created_at >= ?",
                     (code, day)).fetchone()["n"] >= MANUAL_MAX_PER_DAY:
            return "too_many"
        c.execute("INSERT INTO attendance_requests(student_code, lecture_id, reason, created_at) VALUES (?, ?, ?, ?)",
                  (code, lecture_id, reason[:MANUAL_REASON_MAX], _ts(now)))
    log_action(code, "manual_attendance_requested", f"lecture:{lecture_id}", lec["faculty_id"])
    return "ok"


def cancel_manual_request(student_code, request_id) -> str:
    """The student withdraws his own pending request. ok | no_request"""
    code = _student_actor(student_code)
    with get_conn() as c:
        n = c.execute("UPDATE attendance_requests SET state = 'Cancelled', decided_at = ? "
                      "WHERE request_id = ? AND student_code = ? AND state = 'Pending'", (_ts(config.now()), request_id, code)).rowcount
    return "ok" if n == 1 else "no_request"


def my_manual_requests(student_code, limit=20):
    code = _student_actor(student_code)
    return _rows("""SELECT q.request_id, q.lecture_id, q.state, q.reason, q.created_at, q.decision_note, k.course_name, l.lecture_number, l.kind
                    FROM attendance_requests q JOIN lectures l ON l.lecture_id = q.lecture_id JOIN courses k ON k.course_id = l.course_id
                    WHERE q.student_code = ? ORDER BY q.request_id DESC LIMIT ?""", (code, int(limit)))


def pending_manual_requests(lecture_id=None):
    """Pending requests for the lectures of the CURRENT doctor."""
    a = _require("doctor")
    return _rows("""SELECT q.request_id, q.lecture_id, q.student_code, r.full_name, q.reason, q.created_at, k.course_name, l.lecture_number, l.kind
                    FROM attendance_requests q JOIN lectures l ON l.lecture_id = q.lecture_id JOIN courses k ON k.course_id = l.course_id
                    JOIN university_roster r ON r.student_code = q.student_code
                    WHERE q.state = 'Pending' AND k.doctor_id = ? AND k.faculty_id = ? AND (? IS NULL OR q.lecture_id = ?)
                    ORDER BY q.request_id""", (a["id"], scope(), lecture_id, lecture_id))


def _pin_check(c, doctor_id, pin, now):
    """-> '' when the PIN is right, else no_pin | locked | bad_pin. Failures are counted and lock the PIN."""
    row = c.execute("SELECT pin_hash, fails, locked_until FROM doctor_pins WHERE user_id = ?", (doctor_id,)).fetchone()
    if row is None:
        return "no_pin"
    if row["locked_until"] and row["locked_until"] > _ts(now):
        return "locked"
    try:
        with _BCRYPT_SLOTS:
            good = bcrypt.checkpw(clean_digits(pin).strip().encode(), row["pin_hash"].encode())
    except ValueError:
        good = False
    if good:
        c.execute("UPDATE doctor_pins SET fails = 0, locked_until = NULL WHERE user_id = ?", (doctor_id,))
        return ""
    fails = row["fails"] + 1
    lock = _ts(now + timedelta(minutes=PIN_LOCK_MIN)) if fails >= PIN_MAX_FAILS else None
    c.execute("UPDATE doctor_pins SET fails = ?, locked_until = ? WHERE user_id = ?", (0 if lock else fails, lock, doctor_id))
    return "bad_pin"


def reject_manual_request(request_id, note="") -> str:
    """The course doctor rejects a pending request (no PIN needed: rejecting grants nothing). ok | no_request | forbidden | not_pending"""
    a = _require("doctor")
    with get_conn() as c:
        q = c.execute("""SELECT q.state, k.doctor_id, k.faculty_id FROM attendance_requests q JOIN lectures l ON l.lecture_id = q.lecture_id
                         JOIN courses k ON k.course_id = l.course_id WHERE q.request_id = ?""", (request_id,)).fetchone()
        if q is None or q["faculty_id"] != scope():
            return "no_request"
        if q["doctor_id"] != a["id"]:
            return "forbidden"
        n = c.execute("""UPDATE attendance_requests SET state = 'Rejected', decided_by_user_id = ?, decided_at = ?, decision_note = ?
                         WHERE request_id = ? AND state = 'Pending'""",
                      (a["id"], _ts(config.now()), " ".join(str(note or "").split())[:300], request_id)).rowcount
        if n != 1:
            return "not_pending"
    log_action(f"doctor#{a['id']}", "manual_attendance_rejected", f"request:{request_id}")
    return "ok"


def approve_manual_request(request_id, pin) -> str:
    """The course doctor approves with his PERSONAL confirmation code. One transaction: the request becomes Approved, the student
    becomes Present (method 'manual', also when the lecture is already closed and he was recorded Absent), the Excel refresh is queued.
    A student the doctor sent out ('left_early') is never changed. A wrong PIN changes nothing.
    ok | no_request | forbidden | not_pending | no_pin | locked | bad_pin | left_early | lecture_cancelled | already"""
    a = _require("doctor")
    now = config.now()
    bad_pin_result = None
    with get_conn() as c:
        q = c.execute("""SELECT q.state, q.student_code, q.lecture_id, k.doctor_id, k.faculty_id, k.course_id, l.lifecycle_state
                         FROM attendance_requests q JOIN lectures l ON l.lecture_id = q.lecture_id
                         JOIN courses k ON k.course_id = l.course_id WHERE q.request_id = ?""", (request_id,)).fetchone()
        if q is None or q["faculty_id"] != scope():
            return "no_request"
        if q["doctor_id"] != a["id"]:
            return "forbidden"
        if q["state"] != "Pending":
            return "not_pending"
        pin_result = _pin_check(c, a["id"], pin, now)           # the failure counter must be saved even though nothing else is
        if pin_result:
            bad_pin_result = pin_result
        elif q["lifecycle_state"] == "Cancelled":
            return "lecture_cancelled"
        else:
            old = c.execute("SELECT status, note FROM attendance WHERE student_code = ? AND lecture_id = ?",
                            (q["student_code"], q["lecture_id"])).fetchone()
            if old and old["status"] == "Present":
                c.execute("UPDATE attendance_requests SET state = 'Approved', decided_by_user_id = ?, decided_at = ?, decision_note = 'already present' "
                          "WHERE request_id = ? AND state = 'Pending'", (a["id"], _ts(now), request_id))
                return "already"
            if old and old["note"] == "left_early":
                return "left_early"
            n = c.execute("UPDATE attendance_requests SET state = 'Approved', decided_by_user_id = ?, decided_at = ? "
                          "WHERE request_id = ? AND state = 'Pending'", (a["id"], _ts(now), request_id)).rowcount
            if n != 1:
                return "not_pending"
            c.execute("""INSERT INTO attendance(student_code, lecture_id, status, method, decided_by_user_id, decided_at)
                         VALUES (?, ?, 'Present', 'manual', ?, ?)
                         ON CONFLICT(student_code, lecture_id) DO UPDATE SET status = 'Present', method = 'manual', note = '',
                              decided_by_user_id = excluded.decided_by_user_id, decided_at = excluded.decided_at,
                              accuracy_m = NULL, distance_m = NULL""",
                      (q["student_code"], q["lecture_id"], a["id"], _ts(now)))
            _enqueue_archive(c, q["course_id"])
    if bad_pin_result:
        log_action(f"doctor#{a['id']}", "manual_attendance_pin_" + bad_pin_result, f"request:{request_id}")
        return bad_pin_result
    log_action(f"doctor#{a['id']}", "manual_attendance_approved", f"request:{request_id} student:{q['student_code']} lecture:{q['lecture_id']}")
    return "ok"


# ============================================================================================================================
# Phase 1.3 - QR fallback (the doctor's rotating code stays the PRIMARY way; QR is a second way, same GPS rules)
#   doctor screen shows a QR (token of the current 30 s step, same open window / secret as the code) ->
#   student: qr_begin() gets a single-use challenge (nonce, 2 min) -> camera photo of the QR is decoded ON THE SERVER ->
#   qr_mark_present() checks token + challenge + location and consumes the challenge in the same transaction as the attendance row.
# A photo of the QR passed to a friend works only inside the 30-60 s window and still needs the friend's own challenge and a
# position inside the hall: QR proves "has seen the screen recently", NOT physical presence by itself (documented limit).
# ============================================================================================================================
QR_PREFIX = "MTBQR1"
QR_CHALLENGE_S = 120


def _qr_token_at(secret: str, step: int) -> str:
    return hmac.new(("qr|" + secret).encode(), int(step).to_bytes(8, "big"), hashlib.sha256).hexdigest()[:20]


def _qr_token_matches(secret: str, token: str, now_s: float) -> bool:
    step = int(now_s // CODE_STEP_S)
    ok = False
    for k in range(CODE_GRACE_STEPS + 1):
        ok |= hmac.compare_digest((token or "").encode(), _qr_token_at(secret, step - k).encode())
    return ok


def get_qr_payload(lecture_id, doctor_id):
    """Text to draw as a QR on the OWNING doctor's screen: {payload, seconds_left, active}."""
    with get_conn() as c:
        if not _owns(c, lecture_id, doctor_id):
            return {"payload": None, "seconds_left": 0, "active": False}
    r = _row("SELECT code_secret AS s, code_expires_at AS e FROM lectures WHERE lecture_id = ?", (lecture_id,)) or {}
    if not r.get("s") or (r.get("e") or "") <= _ts():
        return {"payload": None, "seconds_left": 0, "active": False}
    now_s = _epoch()
    return {"payload": f"{QR_PREFIX}:{int(lecture_id)}:{_qr_token_at(r['s'], int(now_s // CODE_STEP_S))}",
            "seconds_left": int(CODE_STEP_S - (now_s % CODE_STEP_S)), "active": True}


def _parse_qr(payload):
    parts = str(payload or "").strip().split(":")
    if len(parts) != 3 or parts[0] != QR_PREFIX or not parts[1].isdigit() or len(parts[1]) > 9 or not re.fullmatch(r"[0-9a-f]{20}", parts[2]):
        return None
    return int(parts[1]), parts[2]


def _nonce_hash(nonce) -> str:
    return hashlib.sha256(str(nonce).encode()).hexdigest()


def qr_begin(student_code, lecture_id):
    """Start a QR check-in: returns (result, nonce). result: ok | no_lecture | not_enrolled | lecture_cancelled | already | cancelled |
    closed | code_inactive. Only the newest unused challenge of a student for a session is valid."""
    code = _student_actor(student_code)
    now = config.now()
    with get_conn() as c:
        lec = c.execute(_LEC_SQL.replace("l.lecture_number", "l.lecture_number, l.code_secret, l.code_expires_at"), (lecture_id,)).fetchone()
        if lec is None:
            return "no_lecture", None
        if not _eligible(c, code, lec):
            return "not_enrolled", None
        if lec["lifecycle_state"] == "Cancelled":
            return "lecture_cancelled", None
        old = c.execute("SELECT status, note FROM attendance WHERE student_code = ? AND lecture_id = ?", (code, lecture_id)).fetchone()
        if old:
            return ("already" if old["status"] == "Present" else "cancelled" if old["note"] == "left_early" else "closed"), None
        if lec["attendance_closed"]:
            return "closed", None
        if not lec["code_secret"] or (lec["code_expires_at"] or "") <= _ts(now):
            return "code_inactive", None
        nonce = secrets.token_urlsafe(24)
        c.execute("UPDATE qr_challenges SET consumed_at = ? WHERE student_code = ? AND lecture_id = ? AND consumed_at IS NULL",
                  (_ts(now), code, lecture_id))
        c.execute("INSERT INTO qr_challenges(lecture_id, student_code, nonce_hash, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                  (lecture_id, code, _nonce_hash(nonce), _ts(now), _ts(now + timedelta(seconds=QR_CHALLENGE_S))))
    return "ok", nonce


QR_RESULTS = ATTENDANCE_RESULTS + ("bad_qr", "bad_challenge")


def _qr_mark_present(student_code, payload, nonce, lat, lon, accuracy, location_age_s):
    code = _student_actor(student_code)
    parsed = _parse_qr(payload)
    if parsed is None:
        return "bad_qr"
    lecture_id, token = parsed
    lec = _row("""SELECT l.attendance_closed, l.lifecycle_state, l.kind, l.group_label, l.code_secret, l.code_expires_at, l.course_id,
                         c.academic_year, c.faculty_id FROM lectures l JOIN courses c ON c.course_id = l.course_id
                  WHERE l.lecture_id = ?""", (lecture_id,))
    if lec is None:
        return "no_lecture"
    with get_conn() as c0:
        if not _eligible(c0, code, lec):
            return "not_enrolled"
    if lec["lifecycle_state"] == "Cancelled":
        return "lecture_cancelled"
    old = _row("SELECT status, note FROM attendance WHERE student_code=? AND lecture_id=?", (code, lecture_id))
    if old:
        return "already" if old["status"] == "Present" else "cancelled" if old["note"] == "left_early" else "closed"
    if lec["attendance_closed"]:
        return "closed"
    now = config.now()
    if not lec["code_secret"] or (lec["code_expires_at"] or "") <= _ts(now):
        return "code_inactive"
    bad, accuracy_m, distance_m, area = _location_gate(lec, lat, lon, accuracy, location_age_s)
    if bad:
        return bad
    with get_conn() as c:
        att = c.execute("SELECT fails, locked_until FROM attendance_attempts WHERE student_code=? AND lecture_id=?", (code, lecture_id)).fetchone()
        if att and att["locked_until"] and att["locked_until"] > _ts(now):
            return "locked"
        if not _qr_token_matches(lec["code_secret"], token, _epoch()):
            fails = (att["fails"] if att else 0) + 1
            lock = _ts(now + timedelta(minutes=10)) if fails >= 5 else None
            c.execute("""INSERT INTO attendance_attempts(student_code, lecture_id, fails, locked_until) VALUES (?,?,?,?)
                         ON CONFLICT(student_code, lecture_id) DO UPDATE SET fails=excluded.fails, locked_until=excluded.locked_until""",
                      (code, lecture_id, 0 if lock else fails, lock))
            return "bad_qr"
        used = c.execute("""UPDATE qr_challenges SET consumed_at = ? WHERE student_code = ? AND lecture_id = ? AND nonce_hash = ?
                            AND consumed_at IS NULL AND expires_at > ?""",
                         (_ts(now), code, lecture_id, _nonce_hash(nonce or ""), _ts(now))).rowcount
        if used != 1:
            return "bad_challenge"                       # unknown, expired, already used, or belongs to another student/session
        n = c.execute(
            """INSERT INTO attendance(student_code, lecture_id, status, method, accuracy_m, distance_m, area_cell)
               SELECT ?, ?, 'Present', 'qr', ?, ?, ? WHERE EXISTS (SELECT 1 FROM lectures WHERE lecture_id = ? AND attendance_closed = 0)
               ON CONFLICT(student_code, lecture_id) DO NOTHING""",
            (code, lecture_id, accuracy_m, distance_m, area, lecture_id)).rowcount
        if n == 0:
            return _result_when_not_recorded(code, lecture_id)
        c.execute("DELETE FROM attendance_attempts WHERE student_code=? AND lecture_id=?", (code, lecture_id))
    return "ok"


def qr_mark_present(student_code, payload, nonce, lat=None, lon=None, accuracy=None, location_age_s=_AGE_UNSET):
    """Public entry point of the QR way (audited like mark_present)."""
    result = _qr_mark_present(student_code, payload, nonce, lat, lon, accuracy, location_age_s)
    try:
        parsed = _parse_qr(payload)
        if result == "ok":
            log_action(clean_digits(student_code).strip(), "attendance_ok_qr", f"lecture:{parsed[0]}")
        elif parsed and result in _AUDITED_REJECTIONS | {"bad_qr", "bad_challenge"}:
            log_action(clean_digits(student_code).strip(), "attendance_rejected_qr", f"lecture:{parsed[0]} reason:{result}")
    except Exception:
        log.exception("qr audit failed")
    return result


# ---- QR image helpers (optional libraries: qrcode to draw, opencv to read the student's camera photo) -----------------------
def qr_available() -> bool:
    try:
        import cv2      # noqa: F401
        import qrcode   # noqa: F401
        return True
    except ImportError:
        return False


def qr_png(payload) -> bytes:
    import io
    import qrcode
    buf = io.BytesIO()
    qrcode.make(payload, box_size=8, border=3).save(buf, format="PNG")
    return buf.getvalue()


def qr_decode(image_bytes):
    """Text of the QR code in a photo, or None. The photo is decoded on the SERVER and never stored."""
    if not image_bytes or len(image_bytes) > 8_000_000:
        return None
    import cv2
    import numpy as np
    img = cv2.imdecode(np.frombuffer(image_bytes, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return None
    text, _pts, _ = cv2.QRCodeDetector().detectAndDecode(img)
    return text or None


# ============================================================================================================================
# Phase 1.3 - Phase G: edit / archive (soft delete) with old and new values in the audit trail. Nothing here deletes history.
# ============================================================================================================================
def _diff(old, new, fields):
    """'field: old -> new' for the fields that changed (non-secret fields only)."""
    return "; ".join(f"{f}: {old[f]} -> {new[f]}" for f in fields if str(old[f]) != str(new[f]))[:480]


def update_course(course_id, name, doctor_id, year, semester, planned_lectures) -> str:
    """Edit a course of the current faculty. ok | no_course | bad_doctor | bad_input"""
    a = _require("admin", "faculty_admin")
    name = " ".join(str(name or "").split())
    try:
        planned = int(planned_lectures)
    except (TypeError, ValueError):
        return "bad_input"
    if not name or planned < 1 or planned > 40 or year not in faculty_years() or semester not in config.SEMESTERS:
        return "bad_input"
    with get_conn() as c:
        old = c.execute("SELECT * FROM courses WHERE course_id = ? AND faculty_id = ?", (course_id, scope())).fetchone()
        if old is None:
            return "no_course"
        doc_name = old["doctor_name"]
        if doctor_id is not None:
            d = c.execute("SELECT full_name FROM users WHERE id = ? AND faculty_id = ? AND role = 'doctor'", (doctor_id, scope())).fetchone()
            if d is None:
                return "bad_doctor"
            doc_name = d["full_name"]
        c.execute("""UPDATE courses SET course_name = ?, doctor_id = ?, doctor_name = ?, academic_year = ?, semester = ?, planned_lectures = ?
                     WHERE course_id = ?""", (name, doctor_id, doc_name, year, semester, planned, course_id))
        new = {"course_name": name, "doctor_id": doctor_id, "academic_year": year, "semester": semester, "planned_lectures": planned}
        change = _diff(dict(old), new, list(new))
        _enqueue_archive(c, course_id)
    log_action(f"{a['role']}#{a['id']}", "update_course", f"course:{course_id} {change}")
    return "ok"


def _set_archived(table, key_col, key, archived: bool, action) -> str:
    a = _require("admin", "faculty_admin")
    with get_conn() as c:
        row = c.execute(f"SELECT archived_at FROM {table} WHERE {key_col} = ? AND faculty_id = ?", (key, scope())).fetchone()   # table/col are constants
        if row is None:
            return "not_found"
        if bool(row["archived_at"]) == archived:
            return "unchanged"
        c.execute(f"UPDATE {table} SET archived_at = ? WHERE {key_col} = ?", (_ts(config.now()) if archived else None, key))
    log_action(f"{a['role']}#{a['id']}", action, f"{table}:{key}")
    return "ok"


def archive_course(course_id, archived=True) -> str:
    """Soft delete / restore a course (history and attendance stay). ok | not_found | unchanged"""
    return _set_archived("courses", "course_id", course_id, archived, "archive_course" if archived else "restore_course")


def archive_hall(hall_id, archived=True) -> str:
    return _set_archived("halls", "hall_id", hall_id, archived, "archive_hall" if archived else "restore_hall")


def set_user_disabled(user_id, disabled=True) -> str:
    """Disable / enable a staff or student account of the current faculty (never yourself, never an admin). ok | no_user | forbidden | unchanged"""
    a = _require("admin", "faculty_admin")
    if a["id"] == user_id:
        return "forbidden"
    with get_conn() as c:
        u = c.execute("SELECT role, disabled_at, faculty_id FROM users WHERE id = ?", (user_id,)).fetchone()
        if u is None or u["faculty_id"] != scope():
            return "no_user"
        if u["role"] in ("admin", "faculty_admin") and a["role"] != "admin":
            return "forbidden"
        if u["role"] == "admin":
            return "forbidden"
        if bool(u["disabled_at"]) == disabled:
            return "unchanged"
        c.execute("UPDATE users SET disabled_at = ?, session_epoch = session_epoch + 1 WHERE id = ?",
                  (_ts(config.now()) if disabled else None, user_id))
    log_action(f"{a['role']}#{a['id']}", "disable_user" if disabled else "enable_user", f"user:{user_id}")
    return "ok"


def list_archived_courses() -> list:
    return _rows("SELECT course_id, course_name, doctor_name, archived_at FROM courses WHERE archived_at IS NOT NULL AND (? IS NULL OR faculty_id = ?) ORDER BY archived_at DESC", _sc())


def list_archived_halls() -> list:
    return _rows("SELECT hall_id, name, archived_at FROM halls WHERE archived_at IS NOT NULL AND (? IS NULL OR faculty_id = ?) ORDER BY archived_at DESC", _sc())


# ============================================================================================================================
# Phase 1.3 - D2 retention, step 2 (head count + late check-ins) and step 4 (advisory anomaly flags).
# Flags only INFORM the doctor / admin. They never change an attendance record.
# ============================================================================================================================
LOCATION_EVIDENCE_DAYS = 30


def purge_location_evidence(days: int = LOCATION_EVIDENCE_DAYS) -> int:
    """Erase accuracy / distance / ~100 m area of check-ins older than `days` (the Present row itself is kept). Returns rows cleaned."""
    cutoff = _ts(config.now() - timedelta(days=days))
    with get_conn() as c:
        n = c.execute("UPDATE attendance SET accuracy_m = NULL, distance_m = NULL, area_cell = NULL "
                      "WHERE timestamp < ? AND (accuracy_m IS NOT NULL OR distance_m IS NOT NULL OR area_cell IS NOT NULL)", (cutoff,)).rowcount
    if n:
        log_action("system", "purge_location_evidence", f"{n} rows older than {days} days")
    return n


def set_headcount(lecture_id, doctor_id, n) -> str:
    """The doctor's own head count of people physically in the room (optional). ok | not_yours | bad_input"""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "bad_input"
    if not 0 <= n <= 5000:
        return "bad_input"
    with get_conn() as c:
        if not _owns(c, lecture_id, doctor_id):
            return "not_yours"
        c.execute("UPDATE lectures SET headcount = ? WHERE lecture_id = ?", (n, lecture_id))
    log_action(f"doctor#{doctor_id}", "set_headcount", f"session {lecture_id}: {n}")
    return "ok"


LATE_CHECKIN_MIN = 30          # a check-in later than this many minutes after the session was created is reported
FLAG_MIN_PRESENT = 5           # share-based flags need at least this many present students


def lecture_flags(lecture_id) -> dict:
    """Advisory review flags for one session of the current faculty (doctor of the course, dean or admin may read).
    Returns {present, headcount, flags: [{flag, ...numbers}]}. flags: headcount_mismatch | late_checkins | weak_gps_share | fallback_share."""
    u = current_actor()
    if not u or u["role"] == "student":
        return {"present": 0, "headcount": None, "flags": []}
    lec = _row("SELECT l.lecture_id, l.headcount, l.date_created, k.doctor_id FROM lectures l JOIN courses k ON k.course_id = l.course_id "
               "WHERE l.lecture_id = ? AND k.faculty_id = ?", (lecture_id, scope()))
    if lec is None:
        return {"present": 0, "headcount": None, "flags": []}
    if u and u["role"] == "doctor" and lec["doctor_id"] != u["id"]:
        return {"present": 0, "headcount": None, "flags": []}
    rows = _rows("SELECT method, accuracy_m, timestamp FROM attendance WHERE lecture_id = ? AND status = 'Present'", (lecture_id,))
    present = len(rows)
    flags = []
    hc = lec["headcount"]
    if hc is not None and present > hc + max(2, int(hc * 0.05)):
        flags.append({"flag": "headcount_mismatch", "present": present, "headcount": hc})
    limit = _ts(__import__("datetime").datetime.strptime(str(lec["date_created"])[:19], "%Y-%m-%d %H:%M:%S") + timedelta(minutes=LATE_CHECKIN_MIN))
    late = sum(1 for r in rows if r["method"] != "manual" and str(r["timestamp"])[:19] > limit)
    if late:
        flags.append({"flag": "late_checkins", "count": late, "minutes": LATE_CHECKIN_MIN})
    if present >= FLAG_MIN_PRESENT:
        weak = sum(1 for r in rows if r["accuracy_m"] is not None and r["accuracy_m"] > 0.8 * config.MAX_ACCURACY_M)
        if weak * 100 >= 30 * present:
            flags.append({"flag": "weak_gps_share", "count": weak, "present": present})
        fb = sum(1 for r in rows if r["method"] != "code")
        if fb * 100 >= 30 * present:
            flags.append({"flag": "fallback_share", "count": fb, "present": present})
    return {"present": present, "headcount": hc, "flags": flags}


# ---- Phase G: students, timetable slots, halls (old/new values in the audit) ------------------------------------------
def update_student(student_code, full_name, academic_year, department, study_type, section_no) -> str:
    """Correct a roster entry of the current faculty. ok | not_found | bad_input"""
    a = _require("admin", "faculty_admin")
    name = " ".join(str(full_name or "").split())
    try:
        sec = int(section_no)
    except (TypeError, ValueError):
        return "bad_input"
    if not name or sec < 1 or sec > 200 or academic_year not in faculty_years():
        return "bad_input"
    code = clean_digits(student_code).strip()
    with get_conn() as c:
        old = c.execute("SELECT * FROM university_roster WHERE student_code = ? AND faculty_id = ?", (code, scope())).fetchone()
        if old is None:
            return "not_found"
        new = {"full_name": name, "academic_year": academic_year, "department": department or old["department"],
               "study_type": study_type or old["study_type"], "section_no": sec}
        c.execute("UPDATE university_roster SET full_name=?, academic_year=?, department=?, study_type=?, section_no=? WHERE student_code=?",
                  (new["full_name"], new["academic_year"], new["department"], new["study_type"], sec, code))
        change = _diff(dict(old), new, list(new))
    log_action(f"{a['role']}#{a['id']}", "update_student", f"student:{code} {change}")
    return "ok"


def update_slot(slot_id, hall_id, session_type, group_label, day, start, end) -> str:
    """Move / change a timetable slot with the same clash checks as add_slot (ignoring itself).
    ok | not_found | time_invalid | foreign_hall | hall_conflict | doctor_conflict | year_conflict"""
    a = _require("admin", "faculty_admin")
    if start >= end:
        return "time_invalid"
    old = _row("""SELECT s.*, k.doctor_id, k.academic_year, k.faculty_id FROM schedule s JOIN courses k ON k.course_id = s.course_id
                  WHERE s.slot_id = ? AND k.faculty_id = ?""", (slot_id, scope()))
    if old is None:
        return "not_found"
    hall = _row("SELECT faculty_id FROM halls WHERE hall_id = ? AND archived_at IS NULL", (hall_id,))
    if hall is None or hall["faculty_id"] != old["faculty_id"]:
        return "foreign_hall"
    ov = "s.slot_id <> ? AND s.day_of_week = ? AND s.start_time < ? AND s.end_time > ?"
    with get_conn() as c:
        if c.execute(f"SELECT 1 FROM schedule s WHERE s.hall_id = ? AND {ov}", (hall_id, slot_id, day, end, start)).fetchone():
            return "hall_conflict"
        if old["doctor_id"] and c.execute(f"SELECT 1 FROM schedule s JOIN courses k ON k.course_id = s.course_id WHERE k.doctor_id = ? AND {ov}",
                                          (old["doctor_id"], slot_id, day, end, start)).fetchone():
            return "doctor_conflict"
        if session_type == "Lecture" and c.execute(
                f"SELECT 1 FROM schedule s JOIN courses k ON k.course_id = s.course_id WHERE k.faculty_id = ? AND k.academic_year = ? "
                f"AND s.session_type = 'Lecture' AND {ov}", (old["faculty_id"], old["academic_year"], slot_id, day, end, start)).fetchone():
            return "year_conflict"
        new = {"hall_id": hall_id, "session_type": session_type, "group_label": str(group_label or ""), "day_of_week": day,
               "start_time": start, "end_time": end}
        c.execute("UPDATE schedule SET hall_id=?, session_type=?, group_label=?, day_of_week=?, start_time=?, end_time=? WHERE slot_id=?",
                  (hall_id, session_type, new["group_label"], day, start, end, slot_id))
        change = _diff(dict(old), new, list(new))
    log_action(f"{a['role']}#{a['id']}", "update_slot", f"slot:{slot_id} {change}")
    return "ok"
