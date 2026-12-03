"""A service's own database: a SQLite file per service by default, Postgres when a URL is configured.

    db = ServiceDB("user", SCHEMA, pg_schema=PG_SCHEMA)   # SQLite: <data dir>/user.db; Postgres: schema `user_svc`
    with db.tx() as c: c.execute("SELECT ... WHERE id = ?", (x,))   # serialized; commits on success, rolls back on error

Which backend: an explicit `path` is always SQLite; otherwise `<NAME>_DATABASE_URL`, then `DATABASE_URL` (or an
explicit `url`) selects Postgres, and with neither it is SQLite as before. On both, tx() yields something with
execute(sql, params) / executemany(sql, rows) (a cursor back: fetchone / fetchall / iteration / rowcount) where rows
read as row["col"], row[0] and dict(row). Write SQL with `?` or `:name` placeholders (translated for Postgres), and
keep it portable:

  * INSERT ... ON CONFLICT DO NOTHING / DO UPDATE (qualify the table in `SET n = tbl.n + excluded.n`), not
    INSERT OR IGNORE / REPLACE; INSERT ... RETURNING id, not lastrowid;
  * lower(a) = lower(?), not COLLATE NOCASE; `db.rowid` ("rowid" / "seq": a column that grows with every insert)
    for insertion order, never the literal rowid;
  * DDL per dialect: `schema` (SQLite) and `pg_schema` (default: `schema` through to_pg_schema, which rewrites
    AUTOINCREMENT / BLOB / REAL / COLLATE NOCASE); `migrate(conn)` for SQLite, `pg_migrate(tx)` for Postgres
    (tx.columns(table) lists a table's columns; use ADD COLUMN IF NOT EXISTS).
  * Postgres is strict: no ints in TEXT columns, no 0/1 for booleans (use INTEGER 0/1 or real BOOLEAN consistently).

Postgres: each service owns one schema (search_path), made if missing. A connection that was closed (Neon idles and
autosuspends) is replaced at the start of a transaction, or when its first statement fails; a transaction that has
already run statements is never replayed. Use Neon's direct (non-pooled) URL: the schema is set per connection.
"""
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def utc_now(timespec: str = "auto") -> str:
    """The current UTC time as ISO 8601, the form every service stores its timestamps in."""
    return datetime.now(timezone.utc).isoformat(timespec=timespec)

from services.common import config

PG_NAMESPACES = {"user": "user_svc"}   # `user` is a reserved word in Postgres


def database_url(name: str) -> str | None:
    """`<NAME>_DATABASE_URL`, else `DATABASE_URL_UNPOOLED` (Neon's direct URL: the schema is set per connection, which
    its pooler would lose), else `DATABASE_URL`, else None (SQLite)."""
    url = (os.environ.get(f"{name.upper()}_DATABASE_URL") or os.environ.get("DATABASE_URL_UNPOOLED")
           or os.environ.get("DATABASE_URL") or "")
    return url.strip().strip("'\"").strip() or None   # a value pasted with its .env quotes or spaces still works


def redact(text: str) -> str:
    """`text` with any password in a connection URL replaced by ***, so errors never print a credential."""
    return re.sub(r"(\w+://[^:/@\s]+:)[^@\s]+@", r"\1***@", str(text))


def to_pg_schema(schema: str) -> str:
    """A SQLite schema's type spellings in Postgres."""
    out = schema.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    out = re.sub(r"\bBLOB\b", "BYTEA", out)
    out = re.sub(r"\bREAL\b", "DOUBLE PRECISION", out)
    return re.sub(r"\s+COLLATE NOCASE", "", out)


def translate(sql: str) -> str:
    """`?` -> `%s`, `:name` -> `%(name)s` (outside string literals and `::` casts); a literal `%` is doubled."""
    out, i, n = [], 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n and not (sql[j] == "'" and not (j + 1 < n and sql[j + 1] == "'")):
                j += 2 if sql[j] == "'" else 1
            out.append(sql[i:j + 1].replace("%", "%%"))
            i = j + 1
        elif ch == ":" and sql[i + 1:i + 2] == ":":
            out.append("::")
            i += 2
        elif ch == ":" and (sql[i + 1:i + 2].isalpha() or sql[i + 1:i + 2] == "_"):
            j = i + 1
            while j < n and (sql[j].isalnum() or sql[j] == "_"):
                j += 1
            out.append(f"%({sql[i + 1:j]})s")
            i = j
        else:
            out.append("%s" if ch == "?" else "%%" if ch == "%" else ch)
            i += 1
    return "".join(out)


class Row(tuple):
    """A result row: row[0], row["col"], dict(row), row.keys()."""
    _index: dict

    def __getitem__(self, key):
        return tuple.__getitem__(self, self._index[key] if isinstance(key, str) else key)

    def keys(self):
        return list(self._index)


def _row_factory(cursor):
    index = {c.name: i for i, c in enumerate(cursor.description or ())}

    def make(values):
        row = Row(values)
        row._index = index
        return row
    return make


class PgTx:
    """What tx() yields on Postgres: sqlite3-connection-like execute / executemany."""

    def __init__(self, db: "ServiceDB"):
        self._db = db
        self._ran = False   # a statement has run: the transaction can't move to a new connection any more

    def _run(self, method: str, sql: str, params):
        import psycopg
        text = translate(sql) if params else sql   # no parameters: psycopg doesn't touch % either
        for attempt in (0, 1):
            cur = self._db._conn.cursor()
            try:
                getattr(cur, method)(text, params) if params else cur.execute(text)
                self._ran = True
                return cur
            except (psycopg.OperationalError, psycopg.InterfaceError):
                if self._ran or attempt:
                    raise
                self._db._reconnect()

    def execute(self, sql: str, params=()):
        return self._run("execute", sql, params)

    def executemany(self, sql: str, rows):
        rows = list(rows)
        if rows:
            self._run("executemany", sql, rows)

    def columns(self, table: str) -> set[str]:
        """Column names of `table` in the service's schema (the counterpart of PRAGMA table_info)."""
        return {r[0] for r in self.execute("SELECT column_name FROM information_schema.columns "
                                           "WHERE table_schema = current_schema() AND table_name = ?", (table,))}


class ServiceDB:
    def __init__(self, name: str, schema: str, path: str | Path | None = None, migrate=None, *,
                 url: str | None = None, pg_schema: str | None = None, pg_migrate=None, namespace: str | None = None):
        self.name = name
        self.schema = schema
        self.migrate = migrate   # migrate(conn): run after the schema, for columns added to tables that already exist
        self.pg_schema = pg_schema if pg_schema is not None else to_pg_schema(schema)
        self.pg_migrate = pg_migrate   # pg_migrate(tx): the same on Postgres
        self.url = None if path else (url or database_url(name))
        self.postgres = bool(self.url)
        self.namespace = namespace or PG_NAMESPACES.get(name, name)   # the Postgres schema this service owns
        self.rowid = "seq" if self.postgres else "rowid"   # grows with every insert: stable order for equal timestamps
        self.path = Path(path) if path else config.data_dir() / f"{name}.db"
        self._lock = threading.RLock()
        self._conn = None
        self._ready = False   # Postgres: schema and migrations done once per ServiceDB

    # ------------------------------------------------------------ SQLite
    def connection(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.executescript(self.schema)
                if self.migrate:
                    self.migrate(conn)
                    conn.commit()
                self._conn = conn
            return self._conn

    # ------------------------------------------------------------ Postgres
    def _connect_pg(self) -> None:
        import psycopg
        from psycopg import sql
        try:
            conn = psycopg.connect(self.url, autocommit=True, row_factory=_row_factory, prepare_threshold=None,
                                   connect_timeout=30)
        except psycopg.Error as e:   # libpq may echo the whole URL (password included) in its message
            raise type(e)(redact(e)) from None
        try:
            ident = sql.Identifier(self.namespace)
            if not self._ready:
                conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(ident))
            conn.execute(sql.SQL("SET search_path TO {}").format(ident))
            conn.autocommit = False
            self._conn = conn
            if not self._ready:
                conn.execute(self.pg_schema)
                if self.pg_migrate:
                    self.pg_migrate(_Setup(conn))
                conn.commit()
                self._ready = True
        except BaseException:
            self._conn = None
            conn.close()
            raise

    def _reconnect(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        self._connect_pg()

    @contextmanager
    def tx(self):
        with self._lock:
            if not self.postgres:
                conn = self.connection()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
                return
            if self._conn is None or self._conn.closed or self._conn.broken:
                self._reconnect()
            tx = PgTx(self)
            try:
                yield tx
                self._conn.commit()
            except BaseException:
                try:
                    self._conn.rollback()
                except Exception:
                    pass   # a broken connection is replaced at the next transaction
                raise

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def drop_namespace(self) -> None:
        """Postgres: drop this service's schema with everything in it (tests)."""
        from psycopg import sql
        with self._lock:
            self.close()
            self._conn = None
            self._ready = True
            self._connect_pg()
            self._conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.namespace)))
            self._conn.commit()
            self.close()


class _Setup:
    """The Postgres migration hook's handle on the new connection: execute + columns, like a PgTx."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql: str, params=()):
        return self._conn.execute(translate(sql), params) if params else self._conn.execute(sql)

    columns = PgTx.columns
