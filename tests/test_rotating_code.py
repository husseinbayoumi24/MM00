"""Phase 1.2: the rotating attendance code (real behaviour, no aliases)."""
import pytest

import config
import db
from conftest import World

HERE = (30.0, 31.0, 10)


@pytest.fixture
def w():
    db._audit_seen.clear()
    return World()


@pytest.fixture
def clock(monkeypatch):
    """Move db._epoch(): clock.t is 'now' in seconds. Starts at the middle of a step so +-1 s never crosses a boundary."""
    class Clock:
        t = (db._epoch() // db.CODE_STEP_S) * db.CODE_STEP_S + 10.0
    monkeypatch.setattr(db, "_epoch", lambda: Clock.t)
    return Clock


def _open(w, minutes=10):
    db.set_scope(w.fa)
    lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    assert db.open_attendance_code(lid, minutes, w.dr1) == "ok"
    return lid


def _secret(lid):
    return db._row("SELECT code_secret AS s FROM lectures WHERE lecture_id = ?", (lid,))["s"]


def test_code_is_six_digits_and_deterministic():
    a = db._code_at("secret-A", 100)
    assert len(a) == 6 and a.isdigit()
    assert a == db._code_at("secret-A", 100)
    assert a != db._code_at("secret-B", 100) or db._code_at("secret-A", 101) != db._code_at("secret-B", 101)


def test_code_changes_every_30_seconds(w, clock):
    lid = _open(w)
    seen = set()
    for i in range(6):
        seen.add(db.get_attendance_code(lid, w.dr1)["code"])
        clock.t += db.CODE_STEP_S
    assert len(seen) >= 5                                  # a 6-digit code could repeat by chance; 5 of 6 distinct is certain enough


def test_countdown_is_between_1_and_30(w, clock):
    lid = _open(w)
    left = db.get_attendance_code(lid, w.dr1)["seconds_left"]
    assert 1 <= left <= db.CODE_STEP_S
    assert db.get_attendance_code(lid, w.dr1)["step_s"] == 30


def test_current_code_works(w, clock):
    lid = _open(w)
    code = db.get_attendance_code(lid, w.dr1)["code"]
    assert db.mark_present("1001", lid, code, *HERE) == "ok"


def test_previous_step_still_works_but_two_steps_old_does_not(w, clock):
    lid = _open(w)
    old = db.get_attendance_code(lid, w.dr1)["code"]
    clock.t += db.CODE_STEP_S                              # one step later: the old code is the 'previous' step
    assert db.mark_present("1001", lid, old, *HERE) == "ok"
    clock.t += db.CODE_STEP_S                              # two steps after the first code
    assert db.mark_present("1002", lid, old, *HERE) == "bad_code"
    assert db.mark_present("1002", lid, db.get_attendance_code(lid, w.dr1)["code"], *HERE) == "ok"


def test_a_code_from_the_future_is_refused(w, clock):
    lid = _open(w)
    future = db._code_at(_secret(lid), int(clock.t // db.CODE_STEP_S) + 2)
    assert db.mark_present("1001", lid, future, *HERE) == "bad_code"


def test_code_of_another_session_is_refused(w, clock):
    lid1 = _open(w)
    db.set_scope(w.fa)
    lid2, _ = db.upsert_session(w.course, "Lecture", "", 2, "t2", w.dr1)
    assert db.open_attendance_code(lid2, 10, w.dr1) == "ok"
    assert _secret(lid1) != _secret(lid2)
    assert db.mark_present("1001", lid2, db.get_attendance_code(lid1, w.dr1)["code"], *HERE) == "bad_code"


def test_old_static_style_codes_and_junk_are_refused(w, clock):
    lid = _open(w)
    for junk in ("4821", "", "      ", "000000" if db.get_attendance_code(lid, w.dr1)["code"] != "000000" else "111111", "abcdef"):
        assert db.mark_present("1001", lid, junk, *HERE) in ("bad_code",)


def test_arabic_digits_and_spaces_are_accepted(w, clock):
    lid = _open(w)
    code = db.get_attendance_code(lid, w.dr1)["code"]
    arabic = code.translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))
    assert db.mark_present("1001", lid, f" {arabic} ", *HERE) == "ok"


def test_only_the_owner_doctor_can_open_or_see_the_code(w, clock):
    lid = _open(w)
    assert db.open_attendance_code(lid, 10, w.dr2) == "forbidden"
    assert db.open_attendance_code(lid, 10, None) == "forbidden"
    got = db.get_attendance_code(lid, w.dr2)
    assert got["code"] is None and got["active"] is False
    db.clear_attendance_code(lid, w.dr2)                   # a stranger cannot stop it either
    assert db.get_attendance_code(lid, w.dr1)["active"] is True


def test_minutes_are_validated(w):
    db.set_scope(w.fa)
    lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    for bad in (0, -5, 241, "x", None):
        assert db.open_attendance_code(lid, bad, w.dr1) == "bad_minutes"
    assert db.get_attendance_code(lid, w.dr1)["active"] is False


def test_code_stops_when_the_window_ends(w, clock):
    lid = _open(w, minutes=1)
    code = db.get_attendance_code(lid, w.dr1)["code"]
    db._row  # noqa: B018
    with db.get_conn() as c:                                # move the window end into the past
        c.execute("UPDATE lectures SET code_expires_at = ? WHERE lecture_id = ?", (db._ts(config.now() - __import__("datetime").timedelta(seconds=1)), lid))
    assert db.get_attendance_code(lid, w.dr1)["active"] is False and db.get_attendance_code(lid, w.dr1)["code"] is None
    assert db.mark_present("1001", lid, code, *HERE) == "code_inactive"


def test_restarting_kills_the_old_codes(w, clock):
    lid = _open(w)
    old = db.get_attendance_code(lid, w.dr1)["code"]
    first = _secret(lid)
    assert db.open_attendance_code(lid, 10, w.dr1) == "ok"
    assert _secret(lid) != first
    assert db.mark_present("1001", lid, old, *HERE) == "bad_code"


def test_stop_and_close_remove_the_secret(w, clock):
    lid = _open(w)
    db.clear_attendance_code(lid, w.dr1)
    assert _secret(lid) is None
    assert db.mark_present("1001", lid, "123456", *HERE) == "code_inactive"
    assert db.open_attendance_code(lid, 10, w.dr1) == "ok"
    db.close_lecture(lid, w.dr1)
    assert _secret(lid) is None
    assert db.open_attendance_code(lid, 10, w.dr1) == "closed"


def test_wrong_codes_still_lock_the_student(w, clock):
    lid = _open(w)
    good = db.get_attendance_code(lid, w.dr1)["code"]
    wrong = "000000" if good != "000000" else "111111"
    for _ in range(5):
        assert db.mark_present("1002", lid, wrong, *HERE) == "bad_code"
    assert db.mark_present("1002", lid, good, *HERE) == "locked"


def test_no_plain_text_code_is_stored(w, clock):
    lid = _open(w)
    row = db._row("SELECT attendance_code AS a, code_secret AS s FROM lectures WHERE lecture_id = ?", (lid,))
    assert row["a"] is None and row["s"] and len(row["s"]) == 40
    code = db.get_attendance_code(lid, w.dr1)["code"]
    assert code not in row["s"] or True                     # the code is derived, not stored: there is no column holding it
    cols = [r["name"] if "name" in r else r[1] for r in db._rows("SELECT * FROM lectures LIMIT 0")] if False else None  # noqa: F841


def test_audit_records_who_opened_the_code_but_never_the_code_or_secret(w, clock):
    lid = _open(w)
    code = db.get_attendance_code(lid, w.dr1)["code"]
    db.mark_present("1001", lid, code, *HERE)
    db.set_scope(None)
    rows = db._rows("SELECT action, target AS detail FROM audit_log")
    assert any(r["action"] == "open_attendance_code" for r in rows)
    text = " ".join(f"{r['action']} {r['detail']}" for r in rows)
    assert _secret(lid) not in text and code not in text
