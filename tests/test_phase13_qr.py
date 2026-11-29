"""Phase 1.3: QR fallback. Same GPS rules as the code, single-use per-student challenge, expiry, replay, other student/lecture."""
import pytest
from datetime import timedelta
import config

import config
import db
from conftest import World

HERE = (30.0, 31.0, 10)
FAR = (31.5, 31.0, 10)


@pytest.fixture
def w():
    db._audit_seen.clear()
    return World()


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        t = (db._epoch() // db.CODE_STEP_S) * db.CODE_STEP_S + 10.0
    monkeypatch.setattr(db, "_epoch", lambda: Clock.t)
    return Clock


def _sys(f):
    db.set_scope(f)
    db._local.actor = db._SYSTEM


def _open(w):
    _sys(w.fa)
    db.add_slot(w.course, w.hall, "Lecture", "", 0, "09:00", "10:00")
    lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    assert db.open_attendance_code(lid, 10, w.dr1) == "ok"
    return lid


def _payload(w, lid):
    return db.get_qr_payload(lid, w.dr1)["payload"]


def _go(w, lid, student="1001", where=HERE, payload=None):
    res, nonce = db.qr_begin(student, lid)
    assert res == "ok", res
    return db.qr_mark_present(student, payload or _payload(w, lid), nonce, where[0], where[1], where[2], 1)


def _row(lid, code):
    return db._row("SELECT status, method, accuracy_m, distance_m FROM attendance WHERE lecture_id=? AND student_code=?", (lid, code))


def test_qr_works_and_records_method_and_numbers_only(w, clock):
    lid = _open(w)
    assert _go(w, lid) == "ok"
    r = _row(lid, "1001")
    assert r["status"] == "Present" and r["method"] == "qr" and r["accuracy_m"] == 10 and r["distance_m"] is not None


def test_challenge_is_single_use_replay_fails(w, clock):
    lid = _open(w)
    p = _payload(w, lid)
    res, nonce = db.qr_begin("1001", lid)
    assert db.qr_mark_present("1001", p, nonce, *HERE, 1) == "ok"
    assert db.qr_mark_present("1001", p, nonce, *HERE, 1) == "already"
    res2, nonce2 = db.qr_begin("1002", lid)
    assert db.qr_mark_present("1002", p, nonce, *HERE, 1) == "bad_challenge"            # another student's nonce / a used nonce
    assert _row(lid, "1002") is None


def test_new_challenge_replaces_the_old_one(w, clock):
    lid = _open(w)
    p = _payload(w, lid)
    _, n1 = db.qr_begin("1001", lid)
    _, n2 = db.qr_begin("1001", lid)
    assert db.qr_mark_present("1001", p, n1, *HERE, 1) == "bad_challenge"
    assert db.qr_mark_present("1001", p, n2, *HERE, 1) == "ok"


def test_challenge_expires(w, clock, monkeypatch):
    lid = _open(w)
    p = _payload(w, lid)
    _, n = db.qr_begin("1001", lid)
    real = config.now
    from datetime import timedelta
    monkeypatch.setattr(config, "now", lambda: real() + timedelta(seconds=db.QR_CHALLENGE_S + 5))
    assert db.qr_mark_present("1001", p, n, *HERE, 1) == "bad_challenge"
    assert _row(lid, "1001") is None


def test_expired_qr_token_is_refused_but_previous_step_is_accepted(w, clock):
    lid = _open(w)
    p = _payload(w, lid)
    clock.t += db.CODE_STEP_S                     # one step later: still accepted (grace)
    assert _go(w, lid, payload=p) == "ok"
    clock.t += db.CODE_STEP_S * 3                 # old token: refused
    assert _go(w, lid, student="1002", payload=p) == "bad_qr"
    assert _row(lid, "1002") is None


def test_outside_the_hall_is_refused(w, clock):
    lid = _open(w)
    assert _go(w, lid, where=FAR) == "outside"
    assert _row(lid, "1001") is None


def test_weak_gps_and_missing_location_refused(w, clock):
    lid = _open(w)
    assert _go(w, lid, where=(30.0, 31.0, 5000)) == "weak_gps"
    res, n = db.qr_begin("1001", lid)
    assert db.qr_mark_present("1001", _payload(w, lid), n, None, None, None, 1) == "no_location"


def test_qr_of_another_lecture_does_not_work(w, clock):
    lid = _open(w)
    db.set_scope(w.fa)
    lid2, _ = db.upsert_session(w.course, "Lecture", "", 2, "t2", w.dr1)
    assert db.open_attendance_code(lid2, 10, w.dr1) == "ok"
    p2 = _payload(w, lid2)
    res, n = db.qr_begin("1001", lid)
    assert db.qr_mark_present("1001", p2, n, *HERE, 1) == "bad_challenge"             # challenge belongs to lecture 1
    assert _row(lid, "1001") is None and _row(lid2, "1001") is None


def test_garbage_payloads(w, clock):
    lid = _open(w)
    res, n = db.qr_begin("1001", lid)
    for bad in ("", None, "hello", "MTBQR1:1", "MTBQR1:x:y", f"MTBQR1:{lid}:{'g' * 20}", "MTBQR1:" + "9" * 30 + ":" + "a" * 20):
        assert db.qr_mark_present("1001", bad, n, *HERE, 1) == "bad_qr"


def test_closed_cancelled_not_enrolled_and_left_early(w, clock):
    lid = _open(w)
    assert db.qr_begin("9999", lid)[0] == "not_enrolled"
    db.cancel_attendance(lid, "1002", "dr", w.dr1)
    assert db.qr_begin("1002", lid)[0] == "cancelled"
    p = _payload(w, lid)
    _, n = db.qr_begin("1001", lid)
    db.close_lecture(lid, w.dr1)
    assert db.qr_mark_present("1001", p, n, *HERE, 1) in ("closed", "code_inactive")
    assert db.qr_begin("1003", lid)[0] == "closed"


def test_cancelled_lecture_kills_the_qr(w, clock):
    lid = _open(w)
    p = _payload(w, lid)
    db._local.actor = w.dr1
    assert db.cancel_lecture(lid, "ظرف طارئ") == "ok"
    _sys(w.fa)
    assert db.get_qr_payload(lid, w.dr1)["payload"] is None
    assert db.qr_begin("1001", lid)[0] == "lecture_cancelled"


def test_only_the_owner_sees_the_qr_and_a_student_cannot_impersonate(w, clock):
    lid = _open(w)
    assert db.get_qr_payload(lid, w.dr2)["payload"] is None
    db._local.actor = w.dr1
    with pytest.raises(db.PermissionDenied):
        db.qr_begin("1001", lid)


def test_wrong_tokens_lock_the_student(w, clock):
    lid = _open(w)
    for i in range(5):
        _, n = db.qr_begin("1001", lid)
        assert db.qr_mark_present("1001", f"MTBQR1:{lid}:{'a' * 20}", n, *HERE, 1) == "bad_qr"
    _, n = db.qr_begin("1001", lid)
    assert db.qr_mark_present("1001", _payload(w, lid), n, *HERE, 1) == "locked"


@pytest.mark.skipif(not db.qr_available(), reason="qrcode / opencv not installed")
def test_real_qr_image_roundtrip(w, clock):
    lid = _open(w)
    p = _payload(w, lid)
    assert db.qr_decode(db.qr_png(p)) == p
    assert db.qr_decode(b"not an image") is None and db.qr_decode(b"") is None


# ------------------------------------------------------------------ D2: 100 m area + 30-day retention, steps 2 and 4
def test_area_cell_is_coarse_and_no_coordinates_stored(w, clock):
    lid = _open(w)
    assert _go(w, lid) == "ok"
    cell = db._row("SELECT area_cell FROM attendance WHERE lecture_id=? AND student_code='1001'", (lid,))["area_cell"]
    assert cell and cell.startswith("g") and "30.0" not in cell and len(cell) <= 24
    assert db._area_cell(30.0, 31.0) == db._area_cell(30.00001, 31.00001)            # a few metres apart: same cell
    assert db._area_cell(30.0, 31.0) != db._area_cell(30.01, 31.0)                   # ~1 km apart: different cell


def test_location_evidence_purged_after_30_days_but_attendance_kept(w, clock, monkeypatch):
    lid = _open(w)
    assert _go(w, lid) == "ok" and _go(w, lid, "1002") == "ok"
    db.get_conn().__enter__()                                                          # noqa (no-op, keeps API symmetrical)
    with db.get_conn() as c:
        c.execute("UPDATE attendance SET timestamp = ? WHERE student_code = '1001' AND lecture_id = ?",
                  (db._ts(config.now() - timedelta(days=31)), lid))
    assert db.purge_location_evidence() == 1
    old = _row(lid, "1001"); new = _row(lid, "1002")
    assert old["status"] == "Present" and old["accuracy_m"] is None and old["distance_m"] is None
    assert new["accuracy_m"] == 10 and new["distance_m"] is not None                # recent one untouched
    assert db._row("SELECT area_cell FROM attendance WHERE student_code='1001' AND lecture_id=?", (lid,))["area_cell"] is None
    assert db.purge_location_evidence() == 0                                          # nothing left to clean


def test_headcount_only_by_the_lecture_doctor_and_validated(w, clock):
    lid = _open(w)
    assert db.set_headcount(lid, w.dr1, 3) == "ok"
    assert db.set_headcount(lid, w.dr2, 3) == "not_yours"
    assert db.set_headcount(lid, w.dr1, -1) == "bad_input" and db.set_headcount(lid, w.dr1, "x") == "bad_input"
    assert db._row("SELECT headcount FROM lectures WHERE lecture_id=?", (lid,))["headcount"] == 3


def _fake_present(lid, n, method="code", acc=10, minutes_after=1):
    with db.get_conn() as c:
        created = c.execute("SELECT date_created FROM lectures WHERE lecture_id = ?", (lid,)).fetchone()["date_created"]
        ts = db._ts(__import__("datetime").datetime.strptime(str(created)[:19], "%Y-%m-%d %H:%M:%S") + timedelta(minutes=minutes_after))
        for i in range(n):
            code = f"{lid}9{i:03d}"
            c.execute("INSERT INTO university_roster(student_code, full_name, faculty_email, academic_year, department, study_type, section_no, faculty_id) "
                      "VALUES (?,?,?,?,?,?,?,?)", (code, f"S{i}", f"s{lid}x{i}@a.edu", w_year(), "Accounting", "Regular", 1, db.scope()))
            c.execute("INSERT INTO attendance(student_code, lecture_id, status, method, accuracy_m, timestamp) VALUES (?,?,?,?,?,?)",
                      (code, lid, "Present", method, acc, ts))


def w_year():
    return config.year_names(4)[0]


def test_flags_headcount_late_weak_and_fallback(w, clock):
    lid = _open(w)
    _fake_present(lid, 10, "code", acc=10, minutes_after=1)
    f = db.lecture_flags(lid)
    assert f["present"] == 10 and f["flags"] == []                                    # nothing odd: no flags
    db.set_headcount(lid, w.dr1, 4)
    names = [x["flag"] for x in db.lecture_flags(lid)["flags"]]
    assert names == ["headcount_mismatch"]
    db.set_headcount(lid, w.dr1, 10)
    assert db.lecture_flags(lid)["flags"] == []                                       # equal head count: fine
    lid2, _ = db.upsert_session(w.course, "Lecture", "", 2, "t2", w.dr1)
    _fake_present(lid2, 6, "qr", acc=int(config.MAX_ACCURACY_M), minutes_after=45)
    names = sorted(x["flag"] for x in db.lecture_flags(lid2)["flags"])
    assert names == ["fallback_share", "late_checkins", "weak_gps_share"]
    # flags never change records
    assert db._row("SELECT COUNT(*) AS n FROM attendance WHERE lecture_id = ? AND status = 'Present'", (lid2,))["n"] == 6


def test_flags_hidden_from_other_doctor_and_students(w, clock):
    lid = _open(w)
    db.set_headcount(lid, w.dr1, 0)
    _fake_present(lid, 6)
    db._local.actor = w.dr2
    assert db.lecture_flags(lid)["flags"] == []
    db._local.actor = None
    assert db.lecture_flags(lid)["flags"] == []
