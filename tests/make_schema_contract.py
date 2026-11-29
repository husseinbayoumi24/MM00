"""Regenerate tests/schema_contract.json from a LIVE PostgreSQL TEST database (the authoritative production engine):
    MOTABAA_TEST_DATABASE_URL=postgresql://.../motabaa_test python tests/make_schema_contract.py
Review the diff of the JSON file like code. The SQLite demo schema must then be changed to match (the contract test tells you where)."""
import json, os, subprocess, sys
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.dirname(HERE)
sys.path[:0] = [ROOT, HERE]
import _safety
url = os.environ["MOTABAA_TEST_DATABASE_URL"]
_safety.check_url(url, [u for u in (os.environ.get("MOTABAA_DATABASE_URL"),) if u])
os.environ["MOTABAA_DATABASE_URL"] = url
import psycopg
from _schema_introspect import describe
with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
    class W:                                  # minimal wrapper: '?' placeholders like the application driver
        def execute(self, sql, params=()):
            return conn.execute(sql.replace("?", "%s"), params)
    data = describe(W(), False)
json.dump(data, open(os.path.join(HERE, "schema_contract.json"), "w", encoding="utf-8"), indent=1, sort_keys=True, ensure_ascii=False)
print("written:", len(data["tables"]), "tables,", len(data["views"]), "views")
