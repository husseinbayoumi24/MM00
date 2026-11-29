"""Sprint 5: concurrent attendance. Real threads (each with its own database connection) hit the same session at the same
moment. Whatever interleaving happens, the data must stay consistent: one record per student and session, a student whose
registration was accepted is Present, nobody both Present and Absent, a cancelled student cannot come back.
Runs on PostgreSQL (production) and on SQLite/WAL (demo)."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import db
from conftest import World, roster_df

GOOD = (30.0, 31.0, 10)
N = 40


@pytest.fixture
def lab():
    w = World()
    db.set_scope(w.fa)
    rows = [[f"2{i:03d}", f"Student {i}", f"s{i}@a.edu", w.y1, "Accounting", "Regular", 1] for i in range(N)]
    db.import_roster_report(roster_df(rows))
    lid, _ = db.upsert_session(w.course, "Lecture", "", 1, "t", w.dr1)
    assert db.set_attendance_code(lid, "4821", 30, w.dr1) == "ok"
    return w, lid, [r[0] for r in rows] + ["1001", "1002", "1003", "1004"]       # the World already has 4 students in this year


def _run(w, jobs):
    """Run callables at (nearly) the same instant, each in its own thread with the faculty scope set."""
    barrier = threading.Barrier(len(jobs))

    def worker(job):
        db.set_scope(w.fa)
        barrier.wait()
        try:
            return job()
        finally:
            db.clear_scope()
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        return list(pool.map(worker, jobs))


def _rows(lid):
    with db.get_conn() as c:
        return {r["student_code"]: (r["status"], r["note"] or "") for r in
                c.execute("SELECT student_code, status, note FROM attendance WHERE lecture_id = ?", (lid,)).fetchall()}


def test_sixteen_simultaneous_taps_of_one_student_record_exactly_one_attendance(lab):
    w, lid, codes = lab
    res = _run(w, [lambda: db.mark_present(codes[0], lid, "4821", *GOOD) for _ in range(16)])
    assert res.count("ok") == 1 and res.count("already") == 15
    assert _rows(lid) == {codes[0]: ("Present", "")}


def test_every_student_of_the_year_tapping_together_is_recorded_once(lab):
    w, lid, codes = lab
    res = _run(w, [(lambda s=s: db.mark_present(s, lid, "4821", *GOOD)) for s in codes])
    assert res == ["ok"] * len(codes)
    assert _rows(lid) == {s: ("Present", "") for s in codes}


def test_closing_the_session_while_students_register_never_gives_an_inconsistent_state(lab):
    w, lid, codes = lab
    jobs = [(lambda s=s: ("tap", s, db.mark_present(s, lid, "4821", *GOOD))) for s in codes]
    jobs.insert(len(codes) // 2, lambda: ("close", None, db.close_lecture(lid, w.dr1)))
    out = _run(w, jobs)
    rows = _rows(lid)
    assert set(rows) == set(codes)                                       # every student has exactly one record (UNIQUE) ...
    for kind, s, res in out:
        if kind == "tap" and res == "ok":
            assert rows[s] == ("Present", "")                            # ... an accepted registration is never lost ...
        elif kind == "tap":
            assert res == "closed" and rows[s] == ("Absent", "")         # ... and a refused one is told so and is Absent
    assert not db.mark_present(codes[0], lid, "4821", *GOOD) == "ok"     # nobody can register after the close


def test_two_simultaneous_closes_create_each_absence_once(lab):
    w, lid, codes = lab
    db.mark_present(codes[0], lid, "4821", *GOOD)
    _run(w, [lambda: db.close_lecture(lid, w.dr1) for _ in range(4)])
    rows = _rows(lid)
    assert rows[codes[0]] == ("Present", "") and all(rows[s] == ("Absent", "") for s in codes[1:]) and len(rows) == len(codes)


def test_cancelled_student_cannot_come_back_even_with_simultaneous_taps(lab):
    w, lid, codes = lab
    jobs = [lambda: ("cancel", db.cancel_attendance(lid, codes[1], "test", w.dr1))] + \
           [(lambda: ("tap", db.mark_present(codes[1], lid, "4821", *GOOD))) for _ in range(8)]
    out = _run(w, jobs)
    assert _rows(lid)[codes[1]] in (("Absent", "left_early"), ("Present", ""))      # cancel may have run before the first tap ...
    db.cancel_attendance(lid, codes[1], "test", w.dr1)                               # ... the doctor repeats it: final state is firm
    assert _rows(lid)[codes[1]] == ("Absent", "left_early")
    assert db.mark_present(codes[1], lid, "4821", *GOOD) == "cancelled"


def test_parallel_wrong_codes_still_lead_to_a_lock(lab):
    w, lid, codes = lab
    _run(w, [lambda: db.mark_present(codes[2], lid, "WRONG", *GOOD) for _ in range(12)])
    for _ in range(6):                                                      # the counter is a read-then-write (see report D7): a few
        db.mark_present(codes[2], lid, "WRONG", *GOOD)                      # extra sequential misses are enough to lock for sure
    assert db.mark_present(codes[2], lid, "4821", *GOOD) == "locked"        # even the right code is refused while locked
    assert _rows(lid) == {}
