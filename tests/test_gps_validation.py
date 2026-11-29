"""Sprint 1: the server must reject every unusable GPS report safely (never accept, never crash, never write)."""
import math

import pytest
from geopy.distance import geodesic

import config
import db
import i18n
from conftest import World

HALL = (30.0, 31.0)        # World: the faculty-wide point (no timetable slot), radius 50 m
GOOD = (30.0, 31.0, 10)


@pytest.fixture
def w():
    return World()


def _session(w, code="4821"):
    db.set_scope(w.fa)
    lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    assert db.set_attendance_code(lid, code, 10, w.dr1) == "ok"
    return lid


def _rows():
    with db.get_conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM attendance WHERE status='Present'").fetchone()["n"]


def _attempts():
    with db.get_conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM attendance_attempts").fetchone()["n"]


# ------------------------------------------------------------------------------------------------ validate_position (unit)
@pytest.mark.parametrize("acc", [None, float("nan"), float("inf"), float("-inf"), -5, 0, -0.1, "abc", "", True, False, [], {}, object()])
def test_invalid_accuracy_is_rejected(acc):
    assert db.validate_position(30.0, 31.0, acc)[0] == "bad_position"


@pytest.mark.parametrize("lat,lon", [(91, 31), (-91, 31), (30, 181), (30, -181), (90.0001, 0), (0, 180.0001),
                                     (float("nan"), 31), (30, float("nan")), (float("inf"), 31), (30, float("-inf")),
                                     ("abc", 31), (30, "x"), (True, 31), ([], 31), ({}, 31)])
def test_invalid_coordinates_are_rejected(lat, lon):
    assert db.validate_position(lat, lon, 10)[0] == "bad_position"


@pytest.mark.parametrize("lat,lon", [(None, 31), (30, None), (None, None)])
def test_missing_coordinates_mean_no_location(lat, lon):
    assert db.validate_position(lat, lon, 10)[0] == "no_location"


@pytest.mark.parametrize("lat,lon", [(90, 180), (-90, -180), (0, 0), (30.0, 31.0), ("30.5", "31.5")])
def test_boundary_and_numeric_string_coordinates_are_valid(lat, lon):
    r = db.validate_position(lat, lon, 10)
    assert r[0] is None and isinstance(r[1], float) and isinstance(r[2], float) and r[3] == 10.0


@pytest.mark.parametrize("age,expected", [(0, None), (5, None), (config.GPS_MAX_AGE_S, None), (config.GPS_MAX_AGE_S + 1, "stale_location"),
                                          (-config.GPS_AGE_TOLERANCE_S, None), (-config.GPS_AGE_TOLERANCE_S - 1, "bad_position"),
                                          (None, "bad_position"), (float("nan"), "bad_position"), (float("inf"), "bad_position"),
                                          ("abc", "bad_position")])
def test_location_age_rules(age, expected):
    assert db.validate_position(30.0, 31.0, 10, age)[0] == expected


def test_age_check_can_be_switched_off_by_configuration(monkeypatch):
    monkeypatch.setattr(config, "GPS_MAX_AGE_S", 0)
    assert db.validate_position(30.0, 31.0, 10, 99999)[0] is None
    assert db.validate_position(30.0, 31.0, 10, None)[0] is None


def test_legacy_callers_that_do_not_pass_the_age_are_not_blocked():
    assert db.validate_position(30.0, 31.0, 10)[0] is None            # age omitted entirely (the 46 original tests)


# ------------------------------------------------------------------------------------------------ mark_present (integration)
BAD_REPORTS = [
    ("acc None", (30.0, 31.0, None)), ("acc NaN", (30.0, 31.0, float("nan"))), ("acc inf", (30.0, 31.0, float("inf"))),
    ("acc -5", (30.0, 31.0, -5)), ("acc 'abc'", (30.0, 31.0, "abc")), ("acc 0", (30.0, 31.0, 0)),
    ("lat 91", (91, 31.0, 10)), ("lat -91", (-91, 31.0, 10)), ("lon 181", (30.0, 181, 10)), ("lon -181", (30.0, -181, 10)),
    ("lat NaN", (float("nan"), 31.0, 10)), ("lon NaN", (30.0, float("nan"), 10)), ("lat inf", (float("inf"), 31.0, 10)),
    ("lon -inf", (30.0, float("-inf"), 10)), ("lat text", ("x", 31.0, 10)),
]


@pytest.mark.parametrize("label,args", BAD_REPORTS, ids=[b[0] for b in BAD_REPORTS])
def test_bad_reports_are_rejected_without_writing_or_counting_code_attempts(w, label, args):
    lid = _session(w)
    assert db.mark_present("1001", lid, "4821", *args) == "bad_position"       # never an exception, never 'ok'
    assert _rows() == 0 and _attempts() == 0                                    # nothing recorded, no attempt consumed


def test_rejected_position_does_not_reveal_whether_the_code_is_right(w):
    lid = _session(w)
    assert db.mark_present("1001", lid, "WRONG", 91, 31.0, 10) == "bad_position"
    assert db.mark_present("1001", lid, "4821", 91, 31.0, 10) == "bad_position"


def test_stale_reading_is_rejected_and_fresh_one_accepted(w):
    lid = _session(w)
    assert db.mark_present("1001", lid, "4821", *GOOD, location_age_s=config.GPS_MAX_AGE_S + 5) == "stale_location"
    assert db.mark_present("1001", lid, "4821", *GOOD, location_age_s=None) == "bad_position"
    assert _rows() == 0
    assert db.mark_present("1001", lid, "4821", *GOOD, location_age_s=3) == "ok"
    assert _rows() == 1


def test_weak_accuracy_boundary(w):
    lid = _session(w)
    assert db.mark_present("1001", lid, "4821", 30.0, 31.0, config.MAX_ACCURACY_M + 0.5) == "weak_gps"
    assert db.mark_present("1001", lid, "4821", 30.0, 31.0, config.MAX_ACCURACY_M) == "ok"


@pytest.mark.parametrize("offset,expected", [(49.0, "ok"), (51.0, "outside")])
def test_distance_boundary_plus_minus_one_metre(w, offset, expected):
    lid = _session(w)
    lat, lon = geodesic(meters=offset).destination(HALL, 90).latitude, geodesic(meters=offset).destination(HALL, 90).longitude
    assert db.mark_present("1001", lid, "4821", lat, lon, 5) == expected


def test_repeat_attempts_never_create_a_second_record(w):
    lid = _session(w)
    assert db.mark_present("1001", lid, "4821", *GOOD) == "ok"
    for _ in range(3):
        assert db.mark_present("1001", lid, "4821", *GOOD) == "already"
    assert _rows() == 1


def test_corrupt_venue_point_in_the_database_never_crashes_or_admits(w):
    assert db.location_ok(30.0, 31.0, [{"lat": 999, "lon": 31.0, "radius": 40}]) is False
    assert db.location_ok(30.0, 31.0, [{"lat": None, "lon": 31.0, "radius": 40}]) is False
    assert db.location_ok(30.0, 31.0, [{"lat": 30.0, "lon": 31.0, "radius": 0}]) is False
    assert db.location_ok(float("nan"), 31.0, [{"lat": 30.0, "lon": 31.0, "radius": 40}]) is False
    assert db.location_ok(30.0, 31.0, [{"lat": 999, "lon": 31.0, "radius": 40}, {"lat": 30.0, "lon": 31.0, "radius": 40}]) is True


def test_every_result_code_has_a_message_in_both_languages():
    for code in db.ATTENDANCE_RESULTS:
        if code == "ok":
            continue
        key = f"att_{code}"
        assert key in i18n.TEXT, f"missing message for result {code!r}"
        assert all(isinstance(x, str) and x.strip() for x in i18n.TEXT[key]), key


# ------------------------------------------------------------------------------------- race between a tap and the closing
def test_result_when_the_insert_wrote_nothing_tells_the_truth(w):
    """Regression (found by the concurrency tests): a student who lost the race against 'close' was told 'already present'."""
    lid = _session(w)
    assert db._result_when_not_recorded("1001", lid) == "closed"                       # no record, session closed meanwhile
    assert db.mark_present("1001", lid, "4821", *GOOD) == "ok"
    assert db._result_when_not_recorded("1001", lid) == "already"                      # a Present record
    db.cancel_attendance(lid, "1001", "t", w.dr1)
    assert db._result_when_not_recorded("1001", lid) == "cancelled"                    # the doctor cancelled it
    db.close_lecture(lid, w.dr1)
    assert db._result_when_not_recorded("1002", lid) == "closed"                       # an Absent record made by the closing
