"""PostgreSQL Database Adapter for Smart Attendance.

Provides a drop-in SQLite-compatible interface (execute, executescript,
commit, close, dict-like Row with index/key access, lastrowid) over psycopg
so the application can run on PostgreSQL in production and SQLite in dev/tests.
"""
import re
from typing import Any, List, Optional, Sequence, Union


class PgRow(dict):
    """Row supporting both column-name and positional-index access like sqlite3.Row."""

    def __init__(self, cols: List[str], values: Sequence[Any]):
        super().__init__()
        self._cols = list(cols)
        self._values = list(values)
        for c, v in zip(self._cols, self._values):
            self[c] = v

    def __getitem__(self, key: Union[str, int]) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)

    def keys(self) -> List[str]:
        return self._cols


class PgCursor:
    def __init__(self, rows: List[PgRow], lastrowid: Optional[int], rowcount: int, cols: Optional[List[str]] = None):
        self._rows = rows
        self._index = 0
        self.lastrowid = lastrowid
        self.rowcount = rowcount
        self.columns = cols or (rows[0].keys() if rows else [])
        self.description = tuple((c, None, None, None, None, None, None) for c in self.columns) if self.columns else None

    def __iter__(self):
        return iter(self._rows)

    def fetchone(self) -> Optional[PgRow]:
        if self._index < len(self._rows):
            r = self._rows[self._index]
            self._index += 1
            return r
        return None

    def fetchall(self) -> List[PgRow]:
        if self._index == 0:
            self._index = len(self._rows)
            return list(self._rows)
        rem = self._rows[self._index:]
        self._index = len(self._rows)
        return rem


def _translate_sql(sql: str) -> str:
    """Translate common SQLite-isms to PostgreSQL."""
    s = sql.strip()
    out = []
    in_sq = False
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "'" and (i == 0 or s[i - 1] != "\\"):
            in_sq = not in_sq
            out.append(ch)
        elif ch == "?" and not in_sq:
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    s = "".join(out)

    # DDL & SQLite function translations
    s = re.sub(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", "SERIAL PRIMARY KEY", s, flags=re.IGNORECASE)
    s = re.sub(r"\bAUTOINCREMENT\b", "", s, flags=re.IGNORECASE)
    s = re.sub(
        r"datetime\('now',\s*'\+5 hours',\s*'\+30 minutes'\)",
        "TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD HH24:MI:SS')",
        s,
        flags=re.IGNORECASE,
    )
    s = re.sub(r"\(date\('now'\)\)", "CURRENT_DATE::text", s, flags=re.IGNORECASE)
    s = re.sub(r"\bdate\('now'\)", "CURRENT_DATE::text", s, flags=re.IGNORECASE)

    # INSERT OR IGNORE -> INSERT ... ON CONFLICT DO NOTHING
    has_or_ignore = bool(re.search(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", s, flags=re.IGNORECASE))
    if has_or_ignore:
        s = re.sub(r"\bINSERT\s+OR\s+IGNORE\s+INTO\b", "INSERT INTO", s, flags=re.IGNORECASE)
        if "ON CONFLICT" not in s.upper():
            s = s.rstrip(";") + " ON CONFLICT DO NOTHING"

    # INSERT OR REPLACE INTO tbl (k, v) -> INSERT INTO tbl (k, v) ... ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v
    m_rep = re.match(
        r"^\s*INSERT\s+OR\s+REPLACE\s+INTO\s+(\w+)\s*\(([^)]+)\)\s*VALUES\s*\((.+)\)\s*;?\s*$",
        s,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m_rep:
        tbl = m_rep.group(1)
        cols = [c.strip() for c in m_rep.group(2).split(",")]
        vals = m_rep.group(3)
        pk = cols[0]
        updates = ", ".join(f"{c} = EXCLUDED.{c}" for c in cols[1:]) if len(cols) > 1 else f"{pk} = EXCLUDED.{pk}"
        s = f"INSERT INTO {tbl} ({', '.join(cols)}) VALUES ({vals}) ON CONFLICT ({pk}) DO UPDATE SET {updates}"

    return s


class PgConnection:
    def __init__(self, dsn: str):
        try:
            import psycopg
            self._conn = psycopg.connect(dsn)
        except ImportError:
            import psycopg2
            self._conn = psycopg2.connect(dsn)
        self._conn.autocommit = False

    def execute(self, sql: str, params: Sequence[Any] = ()) -> PgCursor:
        s_low = sql.strip().lower()
        m_pragma = re.match(r"pragma\s+table_info\((\w+)\)", s_low)
        if m_pragma:
            tbl = m_pragma.group(1)
            cur = self._conn.cursor()
            cur.execute(
                "SELECT ordinal_position - 1 AS cid, column_name AS name, data_type AS type "
                "FROM information_schema.columns WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position",
                (tbl,),
            )
            cols = [d[0] for d in cur.description]
            rows = [PgRow(cols, r) for r in cur.fetchall()]
            return PgCursor(rows, None, len(rows), cols)

        if s_low.startswith("pragma "):
            return PgCursor([], None, 0)

        pg_sql = _translate_sql(sql)
        is_insert = pg_sql.lstrip().lower().startswith("insert ")
        if is_insert and "returning " not in pg_sql.lower() and "on conflict" not in pg_sql.lower():
            pg_sql = pg_sql.rstrip(";") + " RETURNING id"

        cur = self._conn.cursor()
        try:
            cur.execute(pg_sql, tuple(params) if params else None)
        except Exception:
            if is_insert and "RETURNING id" in pg_sql:
                self._conn.rollback()
                pg_sql = pg_sql.replace(" RETURNING id", "")
                cur = self._conn.cursor()
                cur.execute(pg_sql, tuple(params) if params else None)
            else:
                raise

        cols = [d[0] for d in cur.description] if cur.description else []
        raw_rows = cur.fetchall() if cur.description else []
        rows = [PgRow(cols, r) for r in raw_rows]
        lastrowid = rows[0][0] if (is_insert and rows and cols and cols[0] == "id") else None
        return PgCursor(rows, lastrowid, cur.rowcount, cols)

    def executescript(self, script: str):
        # Strip SQL -- line comments before splitting by ;
        cleaned_lines = []
        for line in script.splitlines():
            stripped = re.sub(r"--.*$", "", line)
            if stripped.strip():
                cleaned_lines.append(stripped)
        cleaned = "\n".join(cleaned_lines)
        for stmt in cleaned.split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            if "CREATE TRIGGER" in stmt.upper():
                continue
            self.execute(stmt)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def connect_postgres(dsn: str) -> PgConnection:
    return PgConnection(dsn)
