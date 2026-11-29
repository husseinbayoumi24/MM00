"""Sprint 5: schema CONTRACT. The SQLite demo schema and the PostgreSQL production schema must both match tests/schema_contract.json
(tables, columns, nullability, PK, unique sets, foreign keys + ON DELETE, indexes, CHECK counts, views). Run on both editions:
any structural drift between the two engines fails here. Regenerate the snapshot deliberately with
`python tests/make_schema_contract.py` (PostgreSQL test database) after an approved schema change."""
import json
import os

import pytest

import db
import edition
from _schema_introspect import describe, diff

CONTRACT = os.path.join(os.path.dirname(__file__), "schema_contract.json")


def _actual():
    with db.get_conn() as c:
        return describe(c.raw if hasattr(c, "raw") and False else c, edition.IS_DEMO)


def test_schema_matches_the_contract():
    expected = json.load(open(CONTRACT, encoding="utf-8"))
    problems = diff(expected, json.loads(json.dumps(_actual())))
    assert not problems, "\n".join(problems)


def test_contract_covers_every_table_and_the_attendance_view():
    expected = json.load(open(CONTRACT, encoding="utf-8"))
    assert {"attendance", "lectures", "users", "audit_log", "university_roster", "schema_version"} <= set(expected["tables"])
    assert "v_attendance_matrix" in expected["views"]
