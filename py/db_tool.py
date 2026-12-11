"""Database helper. SQLite is built in; PostgreSQL and MySQL need an optional driver."""
import os
import sqlite3
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

from _common import ToolError, abs_path, redact, run


def conv(v):
    if isinstance(v, (bytes, bytearray, memoryview)):
        return "<blob %d bytes>" % len(bytes(v))
    return v


def parse_target(db):
    if not isinstance(db, str) or not db.strip():
        raise ToolError("database is required (absolute SQLite file path, or a postgresql:// / mysql:// URL)")
    s = db.strip()
    low = s.lower()
    if low.startswith("sqlite:///"):
        return "sqlite", s[len("sqlite:///"):]
    if low.startswith(("postgres://", "postgresql://")):
        return "postgres", s
    if low.startswith(("mysql://", "mariadb://")):
        return "mysql", s
    if "://" in s:
        raise ToolError("unsupported database scheme; use a file path, postgresql:// or mysql://")
    return "sqlite", s


def connect(req, read_only, timeout):
    kind, target = parse_target(req.get("database"))
    if kind == "sqlite":
        path = abs_path(target, "database path")
        if not os.path.isfile(path):
            raise ToolError("database file not found: %s" % path)
        if read_only:
            conn = sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True, timeout=timeout)
            conn.execute("PRAGMA query_only=ON")
        else:
            conn = sqlite3.connect(path, timeout=timeout)
        deadline = time.time() + timeout
        conn.set_progress_handler(lambda: 1 if time.time() > deadline else 0, 10000)
        return kind, conn
    if kind == "postgres":
        try:
            import psycopg as drv
            v3 = True
        except ImportError:
            try:
                import psycopg2 as drv
                v3 = False
            except ImportError:
                raise ToolError('PostgreSQL needs a driver: python -m pip install "psycopg[binary]"')
        opts = "-c statement_timeout=%d" % int(timeout * 1000)
        conn = drv.connect(target, connect_timeout=int(max(timeout, 1)), options=opts)
        if v3:
            conn.read_only = bool(read_only)
        else:
            conn.set_session(readonly=bool(read_only))
        return kind, conn
    try:
        import pymysql
    except ImportError:
        raise ToolError("MySQL needs a driver: python -m pip install pymysql")
    u = urlparse(target)
    conn = pymysql.connect(host=u.hostname, port=u.port or 3306, user=unquote(u.username or ""),
                           password=unquote(u.password or ""), database=(u.path or "/").lstrip("/") or None,
                           connect_timeout=int(max(timeout, 1)), read_timeout=int(max(timeout, 1)),
                           write_timeout=int(max(timeout, 1)), charset="utf8mb4", autocommit=False)
    if read_only:
        conn.cursor().execute("SET SESSION TRANSACTION READ ONLY")
    return kind, conn


def explain(e, read_only):
    msg = redact(str(e))
    low = msg.lower()
    if read_only and ("readonly" in low or "read-only" in low or "read only" in low):
        msg += " (the connection is read-only; pass read_only=false to allow writes)"
    if "interrupted" in low:
        msg += " (query exceeded the timeout)"
    return "%s: %s" % (type(e).__name__, msg)


def query(req):
    sql = req.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise ToolError("sql is required")
    params = req.get("params") or []
    if not isinstance(params, list):
        raise ToolError("params must be an array")
    read_only = req.get("read_only") is not False
    timeout = float(req.get("timeout") or 30)
    max_rows = min(max(int(req.get("max_rows") or 200), 1), 5000)
    kind, conn = connect(req, read_only, timeout)
    try:
        cur = conn.cursor()
        try:
            if kind == "sqlite":
                cur.execute(sql, params)
            else:
                cur.execute(sql, params or None)
            if cur.description:
                cols = [d[0] for d in cur.description]
                rows = cur.fetchmany(max_rows + 1)
                truncated = len(rows) > max_rows
                rows = rows[:max_rows]
                result = {"columns": cols, "rows": [[conv(v) for v in r] for r in rows], "rowCount": len(rows), "truncated": truncated}
            else:
                result = {"rowsAffected": cur.rowcount, "lastRowId": getattr(cur, "lastrowid", None)}
            if not read_only:
                conn.commit()
        except Exception as e:
            raise ToolError(explain(e, read_only))
        out = {"ok": True, "engine": kind, "readOnly": read_only}
        out.update(result)
        return out
    finally:
        conn.close()


def sqlite_schema(conn, table, counts):
    q = "SELECT name, type FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%'"
    args = []
    if table:
        q += " AND name = ?"
        args.append(table)
    q += " ORDER BY name"
    out = []
    for name, typ in conn.execute(q, args).fetchall():
        qn = '"' + name.replace('"', '""') + '"'
        cols = [{"name": r[1], "type": r[2], "notNull": bool(r[3]), "default": r[4], "primaryKey": r[5] > 0}
                for r in conn.execute("PRAGMA table_info(%s)" % qn)]
        t = {"name": name, "type": typ, "columns": cols}
        if typ == "table":
            t["indexes"] = [{"name": r[1], "unique": bool(r[2])} for r in conn.execute("PRAGMA index_list(%s)" % qn)]
            t["foreignKeys"] = [{"from": r[3], "table": r[2], "to": r[4]} for r in conn.execute("PRAGMA foreign_key_list(%s)" % qn)]
            if counts:
                t["rowCount"] = conn.execute("SELECT COUNT(*) FROM %s" % qn).fetchone()[0]
        out.append(t)
    return out


def sql_schema(kind, conn, table, schema):
    cur = conn.cursor()
    q = "SELECT table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE "
    args = []
    if kind == "postgres":
        q += "table_schema = %s"
        args.append(schema or "public")
    else:
        q += "table_schema = DATABASE()"
    if table:
        q += " AND table_name = %s"
        args.append(table)
    q += " ORDER BY table_name, ordinal_position"
    cur.execute(q, args or None)
    tables = {}
    for tn, cn, dt, nullable, default in cur.fetchall():
        tables.setdefault(tn, []).append({"name": cn, "type": dt, "notNull": str(nullable).upper() == "NO", "default": default})
    return [{"name": n, "type": "table", "columns": c} for n, c in tables.items()]


def schema(req):
    timeout = float(req.get("timeout") or 30)
    kind, conn = connect(req, True, timeout)
    try:
        try:
            if kind == "sqlite":
                tables = sqlite_schema(conn, req.get("table"), bool(req.get("include_counts")))
            else:
                tables = sql_schema(kind, conn, req.get("table"), req.get("schema"))
        except Exception as e:
            raise ToolError(explain(e, True))
        return {"ok": True, "engine": kind, "tableCount": len(tables), "tables": tables}
    finally:
        conn.close()


if __name__ == "__main__":
    run({"query": query, "schema": schema})
