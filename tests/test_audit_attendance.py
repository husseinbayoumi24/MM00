"""Sprint 3: attendance audit trail + privacy (no position data stored, no secrets logged, audit log is append-only in code)."""
import logging
import os
import re

import pytest

import config
import db
import edition
from conftest import ROOT, World

HERE = (30.0, 31.0, 10)


@pytest.fixture
def w():
    db._audit_seen.clear()
    return World()


def _session(w, code="4821"):
    db.set_scope(w.fa)
    lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    assert db.set_attendance_code(lid, code, 10, w.dr1) == "ok"
    return lid


def _audit(action=None):
    db.set_scope(None)
    rows = db.list_audit(500)
    return [r for r in rows if action is None or r["action"] == action]


def test_successful_attendance_is_audited_once(w):
    lid = _session(w)
    assert db.mark_present("1001", lid, "4821", *HERE) == "ok"
    assert db.mark_present("1001", lid, "4821", *HERE) == "already"
    rows = _audit("attendance_ok")
    assert len(rows) == 1 and rows[0]["actor"] == "1001" and rows[0]["target"] == f"lecture:{lid}"


@pytest.mark.parametrize("args,code,reason", [
    ((30.0, 31.0, 500), "4821", "weak_gps"), ((31.5, 31.0, 10), "4821", "outside"), ((91, 31.0, 10), "4821", "bad_position"),
    ((30.0, 31.0, None), "4821", "bad_position"), ((30.0, 31.0, 10), "WRONG", "bad_code")])
def test_security_relevant_refusals_are_audited_with_the_reason(w, args, code, reason):
    lid = _session(w)
    assert db.mark_present("1001", lid, code, *args) == reason
    rows = _audit("attendance_rejected")
    assert [r["target"] for r in rows] == [f"lecture:{lid} reason:{reason}"] and rows[0]["actor"] == "1001"


def test_stale_reading_refusal_is_audited(w):
    lid = _session(w)
    assert db.mark_present("1001", lid, "4821", *HERE, location_age_s=config.GPS_MAX_AGE_S + 1) == "stale_location"
    assert [r["target"] for r in _audit("attendance_rejected")] == [f"lecture:{lid} reason:stale_location"]


def test_lock_and_not_enrolled_are_audited(w):
    lid = _session(w)
    assert db.mark_present("9999", lid, "4821", *HERE) == "not_enrolled"
    for _ in range(5):
        db.mark_present("1002", lid, "bad", *HERE)
    assert db.mark_present("1002", lid, "4821", *HERE) == "locked"
    reasons = sorted(r["target"].split("reason:")[1] for r in _audit("attendance_rejected"))
    assert reasons == ["bad_code", "locked", "not_enrolled"]          # five identical bad codes are written ONCE (throttled)


def test_routine_outcomes_are_not_audited(w):
    lid = _session(w)
    assert db.mark_present("1001", lid, "4821") == "no_location"
    db.mark_present("1001", lid, "4821", *HERE)
    db.mark_present("1001", lid, "4821", *HERE)                       # already
    db.set_attendance_code(lid, "", 10, w.dr1)
    assert _audit("attendance_rejected") == []


def test_repeated_identical_refusals_do_not_flood_the_audit_log(w):
    lid = _session(w)
    for _ in range(40):
        assert db.mark_present("1001", lid, "4821", 31.5, 31.0, 10) == "outside"
    assert len(_audit("attendance_rejected")) == 1
    assert db.mark_present("1001", lid, "4821", 30.0, 31.0, 500) == "weak_gps"      # a different reason is still recorded
    assert db.mark_present("1002", lid, "4821", 31.5, 31.0, 10) == "outside"        # another student too
    assert len(_audit("attendance_rejected")) == 3


def test_audit_failure_never_changes_the_attendance_result(w, monkeypatch):
    lid = _session(w)

    def boom(*a, **k):
        raise RuntimeError("audit down")
    monkeypatch.setattr(db, "log_action", boom)
    assert db.mark_present("1001", lid, "4821", *HERE) == "ok"
    assert db.attendance_record("1001", lid)["status"] == "Present"


def test_secrets_never_reach_the_audit_log_or_the_logs(w, caplog):
    lid = _session(w, code="S3CRET9")
    caplog.set_level(logging.DEBUG)
    db.mark_present("1001", lid, "TYPEDWRONG77", 30.123456, 31.654321, 10)        # bad code (inside the radius? no: outside)
    db.mark_present("1001", lid, "TYPEDWRONG78", 30.0, 31.0, 10)                  # bad code, inside
    db.mark_present("1001", lid, "S3CRET9", 30.0, 31.0, 10)                       # the real code
    blob = " | ".join(" ".join(str(v) for v in r.values()) for r in _audit()) + " | " + caplog.text
    for secret in ("S3CRET9", "TYPEDWRONG77", "TYPEDWRONG78", "30.123456", "31.654321"):
        assert secret not in blob, secret


def _all_columns():
    with db.get_conn() as c:
        if edition.IS_DEMO:
            out = {}
            for (t,) in [(r["name"],) for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]:
                out[t] = [r["name"] for r in c.execute(f"PRAGMA table_info({t})").fetchall()]
            return out
        out = {}
        for r in c.execute("SELECT table_name, column_name FROM information_schema.columns WHERE table_schema='public'").fetchall():
            out.setdefault(r["table_name"], []).append(r["column_name"])
        return out


def test_no_student_position_data_is_stored_anywhere():
    """Privacy promise shown to students: their coordinates are not saved. Only VENUE points (halls / faculties) have coordinates."""
    pat = re.compile(r"lat|lon|coord|gps|accuracy|distance|geo|location|position", re.I)
    offenders = {t: [c for c in cols if pat.search(c)] for t, cols in _all_columns().items()}
    offenders = {t: c for t, c in offenders.items() if c}
    # Phase 1.3 (decision D2, approved by the owner): a Present record also keeps the GPS ACCURACY and the DISTANCE from the venue as plain
    # numbers (for review), never a coordinate.
    allowed = offenders.pop("attendance", [])
    assert set(allowed) <= {"accuracy_m", "distance_m", "area_cell"}, allowed
    assert set(offenders) <= {"halls", "faculties"}, offenders


def test_audit_log_is_append_only_in_application_code():
    """The ONLY statements that change or delete audit rows live in purge_audit (retention). Nothing can edit a record."""
    src = open(f"{ROOT}/db.py", encoding="utf-8").read()
    assert not re.search(r"UPDATE\s+audit_log", src, re.I)
    deletes = [m.start() for m in re.finditer(r"DELETE\s+FROM\s+audit_log", src, re.I)]
    fn = src.index("def purge_audit")
    assert len(deletes) == 1 and fn < deletes[0] < src.index("\ndef ", fn + 5)
    app = open(f"{ROOT}/app.py", encoding="utf-8").read()
    assert not re.search(r"(FROM|INTO|UPDATE|DELETE)\s+audit_log", app, re.I)      # the UI never runs SQL on the table


def test_audit_retention_is_configurable_and_off_by_default(w):
    assert config.AUDIT_RETENTION_DAYS == 0
    db.log_action("old-actor", "x", "t")
    with db.get_conn() as c:
        c.execute("INSERT INTO audit_log(actor, action, target, timestamp) VALUES ('ancient','x','t', ?)",
                  (db._ts(config.now() - __import__("datetime").timedelta(days=400)),))
    if edition.IS_DEMO:
        assert db.purge_audit(0) == 0 and db.purge_audit(None) == 0            # disabled: nothing is deleted
        assert any(r["actor"] == "ancient" for r in _audit())
        assert db.purge_audit(365) == 1                                        # only the 400-day-old row
        actors = {r["actor"] for r in _audit()}
        assert "ancient" not in actors and "old-actor" in actors
        assert db.purge_audit(365) == 0
        return
    # production: ONLY a motabaa_retention session may purge (it cannot read the table, so the checks read it as the owner)
    url = os.environ.get("MOTABAA_TEST_RETENTION_URL", "")
    if not url:
        pytest.skip("MOTABAA_TEST_RETENTION_URL not set")
    from conftest import connected_as
    with connected_as(url):
        assert db.purge_audit(0) == 0 and db.purge_audit(None) == 0
    assert any(r["actor"] == "ancient" for r in _audit())
    with connected_as(url):
        assert db.purge_audit(365) == 1
    actors = {r["actor"] for r in _audit()}
    assert "ancient" not in actors and "old-actor" in actors
    with connected_as(url):
        assert db.purge_audit(365) == 0
