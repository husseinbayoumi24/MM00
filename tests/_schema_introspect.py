"""Engine-neutral description of a database schema, used by the schema CONTRACT tests (Sprint 5).

describe(conn, is_sqlite) returns a normalised dict so the SQLite demo schema and the PostgreSQL production schema can be
compared with the SAME expectations (tests/schema_contract.json). Differences that are intentional (PostgreSQL has real
timestamps, SQLite stores them as text) are collapsed by the type mapping below; everything else - tables, columns,
nullability, primary keys, unique sets, foreign keys (+ ON DELETE), indexes, number of CHECK constraints, views - must match.
"""
import re


def _logical(pg_type=None, sqlite_type=None):
    t = (pg_type or sqlite_type or "").lower()
    if any(k in t for k in ("int", "serial")):
        return "int"
    if any(k in t for k in ("real", "double", "float", "numeric", "decimal")):
        return "real"
    return "text"            # text / varchar / citext / timestamp / date  (SQLite keeps dates as text)


def _rows(conn, sql, params=()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def describe(conn, is_sqlite: bool) -> dict:
    out = {"tables": {}, "views": {}}
    if is_sqlite:
        names = [r["name"] for r in _rows(conn, "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        for t in names:
            cols, pk = {}, []
            for c in _rows(conn, f"PRAGMA table_info({t})"):
                cols[c["name"]] = {"type": _logical(sqlite_type=c["type"]), "notnull": bool(c["notnull"] or c["pk"])}
                if c["pk"]:
                    pk.append((c["pk"], c["name"]))
            uniques, indexes = set(), set()
            for ix in _rows(conn, f"PRAGMA index_list({t})"):
                cols_ix = tuple(r["name"] for r in sorted(_rows(conn, f"PRAGMA index_info({ix['name']})"), key=lambda r: r["seqno"]))
                if ix["origin"] == "pk":
                    continue
                (uniques if ix["unique"] else indexes).add(cols_ix)
            fks = sorted((f["from"], f["table"], f["to"], f["on_delete"].upper()) for f in _rows(conn, f"PRAGMA foreign_key_list({t})"))
            sql = _rows(conn, "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,))[0]["sql"] or ""
            out["tables"][t] = {"columns": cols, "pk": [n for _, n in sorted(pk)], "unique": sorted(map(list, uniques)),
                                "indexes": sorted(map(list, indexes)), "fks": [list(f) for f in fks],
                                "checks": len(re.findall(r"\bCHECK\s*\(", sql, re.I))}
        for v in _rows(conn, "SELECT name FROM sqlite_master WHERE type='view' ORDER BY name"):
            out["views"][v["name"]] = [c["name"] for c in _rows(conn, f"PRAGMA table_info({v['name']})")]
        return out
    # ---- PostgreSQL
    composite_targets = set()
    tables = [r["table_name"] for r in _rows(conn, "SELECT table_name FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE' ORDER BY 1")]
    for t in tables:
        cols = {r["column_name"]: {"type": _logical(pg_type=r["data_type"]), "notnull": r["is_nullable"] == "NO"}
                for r in _rows(conn, "SELECT column_name, data_type, is_nullable FROM information_schema.columns WHERE table_schema='public' AND table_name=? ORDER BY ordinal_position", (t,))}
        cons = _rows(conn, """SELECT c.contype, c.conname, pg_get_constraintdef(c.oid) AS d,
                                     ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY k(attnum, ord)
                                           JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum ORDER BY k.ord) AS cols
                              FROM pg_constraint c WHERE c.conrelid = ('public.' || ?)::regclass""", (t,))
        pk = next((list(c["cols"]) for c in cons if c["contype"] == "p"), [])
        uniques = {tuple(c["cols"]) for c in cons if c["contype"] == "u"}
        fks = []
        for c in cons:
            if c["contype"] == "f":
                m = re.match(r"FOREIGN KEY \((.+?)\) REFERENCES (\w+)\((.+?)\)(?: ON DELETE (CASCADE|SET NULL|RESTRICT|SET DEFAULT|NO ACTION))?", c["d"])
                a_cols, b_cols = [x.strip() for x in m.group(1).split(",")], [x.strip() for x in m.group(3).split(",")]
                if len(a_cols) > 1:                   # composite FK: SQLite has the simple FK on the first column + a guard trigger
                    composite_targets.add((m.group(2), tuple(b_cols)))
                    fks.append([a_cols[0], m.group(2), b_cols[0], "SET NULL" if "SET NULL" in c["d"] else (m.group(4) or "NO ACTION")])
                    continue
                fks.append([a_cols[0], m.group(2), b_cols[0], (m.group(4) or "NO ACTION")])
        indexes = set()
        for ix in _rows(conn, "SELECT i.indisunique AS u, i.indisprimary AS p, ARRAY(SELECT a.attname FROM unnest(i.indkey) WITH ORDINALITY k(attnum, ord) "
                              "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum ORDER BY k.ord) AS cols "
                              "FROM pg_index i WHERE i.indrelid = ('public.' || ?)::regclass", (t,)):
            if ix["p"]:
                continue
            (uniques if ix["u"] else indexes).add(tuple(ix["cols"]))
        uniques_full = sorted(map(list, uniques))
        # a unique index also appears as a (non-unique) index in SQLite's list only once; keep sets disjoint
        out["tables"][t] = {"columns": cols, "pk": pk, "unique": uniques_full, "indexes": sorted(map(list, indexes - uniques)),
                            "fks": sorted(fks), "checks": sum(1 for c in cons if c["contype"] == "c")}
    for (tt, cols_t) in composite_targets:                # the unique key that only exists to support a composite FK
        out["tables"][tt]["unique"] = [u for u in out["tables"][tt]["unique"] if tuple(u) != cols_t]
    for v in _rows(conn, "SELECT table_name FROM information_schema.views WHERE table_schema='public' ORDER BY 1"):
        out["views"][v["table_name"]] = [r["column_name"] for r in _rows(conn, "SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=? ORDER BY ordinal_position", (v["table_name"],))]
    return out


def diff(expected: dict, actual: dict) -> list:
    """Human readable list of differences between two describe() results (empty list = identical)."""
    d = []
    for t in sorted(set(expected["tables"]) | set(actual["tables"])):
        if t not in actual["tables"]:
            d.append(f"missing table {t}"); continue
        if t not in expected["tables"]:
            d.append(f"unexpected table {t}"); continue
        e, a = expected["tables"][t], actual["tables"][t]
        for c in sorted(set(e["columns"]) | set(a["columns"])):
            if c not in a["columns"]: d.append(f"{t}.{c}: missing column")
            elif c not in e["columns"]: d.append(f"{t}.{c}: unexpected column")
            elif e["columns"][c] != a["columns"][c]: d.append(f"{t}.{c}: {e['columns'][c]} expected, got {a['columns'][c]}")
        for k in ("pk", "unique", "indexes", "fks", "checks"):
            if e[k] != a[k]: d.append(f"{t}.{k}: expected {e[k]}, got {a[k]}")
    for v in sorted(set(expected["views"]) | set(actual["views"])):
        if expected["views"].get(v) != actual["views"].get(v):
            d.append(f"view {v}: expected {expected['views'].get(v)}, got {actual['views'].get(v)}")
    return d
