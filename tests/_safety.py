"""Safety net for the destructive test fixtures (Sprint 0).

The PostgreSQL test fixture DROPS every table owned by the connecting role. That must never be able to run against a real
database. Three independent checks must ALL pass before anything is dropped:

1. NAME   - the database name in the URL must contain the token `test` / `tests` / `testing` (e.g. motabaa_test).
2. TARGET - the URL must not point at the same server+database as the application's real URL
            (MOTABAA_DATABASE_URL / DATABASE_URL captured BEFORE the tests override them).
3. LIVE   - the live connection must report the same name (`current_database()`), and the database must be either
            EMPTY or carry the marker table created by an earlier run of this harness. A non-empty database
            without the marker is refused, so an old production-like database can never be wiped by accident.

This module has no third-party imports so it can be unit-tested on both editions.
"""
import re
from urllib.parse import parse_qs, unquote, urlparse

MARKER_SCHEMA = "motabaa_test_guard"      # the marker lives in its own schema so it never disturbs the app schema / migrate.py
MARKER_TABLE = "marker"
_TEST_NAME = re.compile(r"(^|[_\-.])(test|tests|testing)([_\-.]|$)", re.IGNORECASE)


class UnsafeTestDatabase(Exception):
    """Raised when the target database cannot be proven to be a disposable test database."""


def parse_target(url: str) -> dict:
    """Return {host, port, dbname, user} from a postgresql:// URL or a libpq 'key=value' string."""
    url = (url or "").strip()
    if not url:
        return {"host": "", "port": "", "dbname": "", "user": ""}
    if "://" in url:
        u = urlparse(url)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        dbname = unquote(u.path.lstrip("/")) or q.get("dbname", "")
        host = q.get("host") or u.hostname or ""
        return {"host": host, "port": str(u.port or q.get("port", "") or ""), "dbname": q.get("dbname", dbname) if not u.path.lstrip("/") else dbname,
                "user": unquote(u.username or q.get("user", ""))}
    parts = dict(p.split("=", 1) for p in url.split() if "=" in p)
    return {"host": parts.get("host", ""), "port": parts.get("port", ""), "dbname": parts.get("dbname", ""), "user": parts.get("user", "")}


def _norm_host(h: str) -> str:
    return {"": "localhost", "127.0.0.1": "localhost", "::1": "localhost"}.get(h.strip().lower(), h.strip().lower())


def check_url(url: str, real_urls=()) -> dict:
    """Checks 1 and 2 (no connection needed). Returns the parsed target or raises UnsafeTestDatabase."""
    t = parse_target(url)
    if not t["dbname"]:
        raise UnsafeTestDatabase("The test URL has no database name: refusing to run a destructive fixture.")
    if not _TEST_NAME.search(t["dbname"]):
        raise UnsafeTestDatabase(
            f"Database name {t['dbname']!r} does not look like a TEST database (it must contain 'test', e.g. 'motabaa_test'). "
            "Refusing to wipe it.")
    for real in real_urls:
        r = parse_target(real)
        if r["dbname"] and r["dbname"] == t["dbname"] and _norm_host(r["host"]) == _norm_host(t["host"]) \
                and (r["port"] or "5432") == (t["port"] or "5432"):
            raise UnsafeTestDatabase("The test URL points at the SAME server and database as the application URL. Refusing.")
    return t


def check_live(current_database: str, expected_dbname: str, public_tables, marker_exists: bool) -> bool:
    """Check 3. `public_tables` = names of the tables in the public schema, `marker_exists` = whether
    motabaa_test_guard.marker exists. Returns True when the marker must be created (database is empty); raises
    UnsafeTestDatabase when the database cannot be proven disposable."""
    if current_database != expected_dbname:
        raise UnsafeTestDatabase(f"Connected database is {current_database!r} but the URL says {expected_dbname!r}. Refusing.")
    tables = set(public_tables)
    if marker_exists:
        return False
    if not tables:
        return True
    raise UnsafeTestDatabase(
        f"Database {current_database!r} is not empty ({len(tables)} tables) and has no '{MARKER_SCHEMA}.{MARKER_TABLE}' marker, so it "
        "cannot be proven to be disposable. Use an EMPTY database, or (only if you are 100% sure it is a throw-away test "
        f"database) create the marker yourself:  CREATE SCHEMA {MARKER_SCHEMA}; "
        f"CREATE TABLE {MARKER_SCHEMA}.{MARKER_TABLE}(created_at timestamptz DEFAULT now());")
