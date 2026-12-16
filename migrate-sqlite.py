#!/usr/bin/python3
"""Copy the linear TV database from MariaDB into a new SQLite file.

    ./migrate-sqlite.py /var/lib/lineartv/lineartv.db

Reads MariaDB with the usual settings (LINEARTV_DB_PASS etc. from
/etc/lineartv.env), so run it with those loaded:

    set -a; . /etc/lineartv.env; set +a
    ./migrate-sqlite.py /var/lib/lineartv/lineartv.db

Every table is copied with its columns, primary key, indexes and rows. Text
columns compare and sort ignoring case, as they did in MariaDB. Then the
row counts of both databases are compared, and any newer column or table
the suite needs is added (what schema-changes.sql does for MariaDB).

MariaDB itself is only read, never changed. To switch over, add
LINEARTV_SQLITE=/var/lib/lineartv/lineartv.db to /etc/lineartv.env; remove
it again to go back to MariaDB. Anything changed after the copy is in only
one of the two, so copy again (--force) if you go back and forth.
"""
import argparse
import datetime
import decimal
import os
import sys

import lineartv as L

BATCH = 2000


def sqltype(data_type):
    t = data_type.lower()
    if t in ("tinyint", "smallint", "mediumint", "int", "integer", "bigint", "bit", "bool", "boolean"):
        return "INTEGER"
    if t in ("float", "double", "real", "decimal", "numeric"):
        return "REAL"
    if t in ("blob", "tinyblob", "mediumblob", "longblob", "binary", "varbinary"):
        return "BLOB"
    if t in ("date", "datetime", "timestamp", "time", "year"):
        return "TEXT"
    return "TEXT COLLATE NOCASE"         # char, varchar, text, enum, set...: case-insensitive like MariaDB


def sqldefault(default, typ):
    """MariaDB's COLUMN_DEFAULT -> an SQLite DEFAULT clause ('' if none or not portable)."""
    if default is None:
        return ""
    d = str(default).strip()
    if d.upper() == "NULL" or "(" in d:                  # NULL, or a function like current_timestamp()
        return ""
    if d.startswith("'") and d.endswith("'"):
        return f" DEFAULT {d}"
    try:
        float(d)
        return f" DEFAULT {d}"
    except ValueError:                                   # older MariaDB/MySQL: an unquoted string
        return " DEFAULT '" + d.replace("'", "''") + "'"


def value(v):
    """A MariaDB value as SQLite stores it."""
    if isinstance(v, decimal.Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, datetime.timedelta):                # TIME: as MariaDB writes it, HH:MM:SS
        secs = int(v.total_seconds())
        sign = "-" if secs < 0 else ""
        secs = abs(secs)
        return f"{sign}{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}"
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat(sep=" ") if isinstance(v, datetime.datetime) else v.isoformat()
    if isinstance(v, bytearray):
        return bytes(v)
    if isinstance(v, set):                               # SET columns
        return ",".join(sorted(v))
    return v


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("path", help="the new SQLite file, e.g. /var/lib/lineartv/lineartv.db")
    ap.add_argument("--force", action="store_true", help="replace the file if it already exists")
    a = ap.parse_args(argv)

    path = os.path.abspath(a.path)
    if os.path.exists(path) and not a.force:
        raise SystemExit(f"{path} already exists (add --force to replace it)")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part"
    for f in (tmp, tmp + "-wal", tmp + "-shm"):
        if os.path.exists(f):
            os.remove(f)

    src = L.mysqlconnect()
    cur = src.cursor()
    schema = L.DB_NAME
    cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES "
                "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME", (schema,))
    tables = [r[0] for r in cur.fetchall()]
    if not tables:
        raise SystemExit(f"no tables in MariaDB database {schema!r} on {L.DB_HOST}")
    print(f"copying {len(tables)} tables from MariaDB {schema} on {L.DB_HOST} to {path}")

    dst = L.sqliteconnect(tmp, create=True)
    counts = {}
    for t in tables:
        cur.execute("SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_DEFAULT, COLUMN_KEY "
                    "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s "
                    "ORDER BY ORDINAL_POSITION", (schema, t))
        cols = cur.fetchall()
        defs, pk = [], []
        for name, dtype, nullable, default, key in cols:
            typ = sqltype(dtype)
            defs.append(f'"{name}" {typ}' + ("" if nullable == "YES" else " NOT NULL") + sqldefault(default, typ))
            if key == "PRI":
                pk.append(f'"{name}"')
        if pk:
            defs.append(f"PRIMARY KEY ({', '.join(pk)})")
        dst.execute(f'CREATE TABLE "{t}" ({", ".join(defs)})')

        cur.execute("SELECT INDEX_NAME, NON_UNIQUE, COLUMN_NAME FROM information_schema.STATISTICS "
                    "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND INDEX_NAME <> 'PRIMARY' "
                    "ORDER BY INDEX_NAME, SEQ_IN_INDEX", (schema, t))
        indexes = {}
        for iname, nonunique, col in cur.fetchall():
            indexes.setdefault(iname, [int(nonunique) == 0, []])[1].append(f'"{col}"')

        names = [c[0] for c in cols]
        collist = ", ".join(f"`{n}`" for n in names)
        cur.execute(f"SELECT {collist} FROM `{t}`")
        marks = ", ".join("?" * len(names))
        insert = f'INSERT INTO "{t}" ({", ".join(chr(34) + n + chr(34) for n in names)}) VALUES ({marks})'
        n = 0
        dst.execute("BEGIN")
        while True:
            rows = cur.fetchmany(BATCH)
            if not rows:
                break
            dst.executemany(insert, [tuple(value(v) for v in r) for r in rows])
            n += len(rows)
        dst.execute("COMMIT")
        for iname, (unique, icols) in indexes.items():
            dst.execute(f'CREATE {"UNIQUE " if unique else ""}INDEX "{t}_{iname}" ON "{t}" ({", ".join(icols)})')
        counts[t] = n
        print(f"  {t:16} {n:>8} rows  {len(cols)} columns" + (f", {len(indexes)} indexes" if indexes else ""))

    # same number of rows on both sides?
    bad = []
    for t in tables:
        cur.execute(f"SELECT COUNT(*) FROM `{t}`")
        mine = dst.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        theirs = cur.fetchone()[0]
        if mine != theirs:
            bad.append(f"{t}: MariaDB {theirs}, SQLite {mine}")
    if bad:
        dst.close()
        raise SystemExit("row counts differ (was something writing to MariaDB?), nothing kept:\n  " + "\n  ".join(bad)
                         + f"\nThe partial copy is {tmp}; run again when nothing is changing the database.")

    added = L.sqliteupgrade(dst)
    if added:
        print("added what this version needs (schema-changes.sql hadn't been run for these): " + ", ".join(added))
    problem = dst.execute("PRAGMA integrity_check").fetchone()[0]
    if problem != "ok":
        raise SystemExit(f"integrity check of the copy failed: {problem}")
    dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    dst.close()
    for f in (path + "-wal", path + "-shm"):
        if os.path.exists(f):
            os.remove(f)
    os.replace(tmp, path)
    for f in (tmp + "-wal", tmp + "-shm"):
        if os.path.exists(f):
            os.remove(f)
    total = sum(counts.values())
    print(f"\ndone: {total} rows in {len(tables)} tables, counts match. To switch over, add this line to "
          f"/etc/lineartv.env:\n  LINEARTV_SQLITE={path}\nthen restart the linear-* services.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
