"""The service database layer (services/common/db.py): SQL translation, backend choice, and, with TEST_DATABASE_URL
set, the Postgres behaviour (rows, schema isolation, reconnecting)."""
import os
import uuid

import pytest

from services.common import db as svc_db
from services.common.db import ServiceDB, database_url, to_pg_schema, translate
from services.user import db as user_store

PG_URL = os.environ.get("TEST_DATABASE_URL") or None

needs_pg = pytest.mark.skipif(PG_URL is None, reason="TEST_DATABASE_URL is not set")


def test_placeholders_are_translated_outside_string_literals():
    assert translate("SELECT * FROM t WHERE a = ? AND b = ?") == "SELECT * FROM t WHERE a = %s AND b = %s"
    assert translate("INSERT INTO t (a, b) VALUES (:a, :b)") == "INSERT INTO t (a, b) VALUES (%(a)s, %(b)s)"
    assert translate("SELECT '?' , ':x', 'it''s 100%', ? , x::text") == "SELECT '?' , ':x', 'it''s 100%%', %s , x::text"
    assert translate("SELECT a FROM t WHERE a LIKE 'x%' AND b = ?") == "SELECT a FROM t WHERE a LIKE 'x%%' AND b = %s"


def test_sqlite_type_spellings_become_postgres_ones():
    out = to_pg_schema("id INTEGER PRIMARY KEY AUTOINCREMENT, b BLOB, r REAL, n TEXT COLLATE NOCASE")
    assert out == "id BIGSERIAL PRIMARY KEY, b BYTEA, r DOUBLE PRECISION, n TEXT"


def test_the_backend_follows_the_environment(monkeypatch, tmp_path):
    for var in ("DATABASE_URL", "USER_DATABASE_URL", "MEMORY_DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    assert database_url("user") is None and not ServiceDB("user", "", tmp_path / "u.db").postgres
    monkeypatch.setenv("DATABASE_URL", "postgresql://shared/db")
    monkeypatch.setenv("USER_DATABASE_URL", "postgresql://own/db")
    assert database_url("user") == "postgresql://own/db" and database_url("memory") == "postgresql://shared/db"
    assert ServiceDB("user", "").namespace == "user_svc" and ServiceDB("memory", "").namespace == "memory"
    assert not ServiceDB("user", "", tmp_path / "u.db").postgres   # an explicit file is always SQLite


@pytest.fixture
def pg():
    namespace = f"t_db_{uuid.uuid4().hex[:10]}"
    db = ServiceDB("demo", "CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT NOT NULL);",
                   url=PG_URL, namespace=namespace)
    yield db
    db.drop_namespace()


@needs_pg
def test_rows_read_by_name_index_and_dict(pg):
    with pg.tx() as c:
        c.execute("INSERT INTO t (v) VALUES (?)", ("a",))
        c.executemany("INSERT INTO t (v) VALUES (:v)", [{"v": "b"}, {"v": "c"}])
        assert c.execute("INSERT INTO t (v) VALUES (?) RETURNING id", ("d",)).fetchone()[0] == 4
    with pg.tx() as c:
        row = c.execute("SELECT id, v FROM t WHERE v = ?", ("a",)).fetchone()
        assert (row["id"], row[1], dict(row)) == (1, "a", {"id": 1, "v": "a"})
        assert [r["v"] for r in c.execute("SELECT v FROM t ORDER BY id")] == ["a", "b", "c", "d"]
        assert c.execute("DELETE FROM t WHERE v IN (?, ?)", ("a", "b")).rowcount == 2
        assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 2


@needs_pg
def test_a_failed_transaction_rolls_back_and_the_next_one_works(pg):
    with pytest.raises(Exception):
        with pg.tx() as c:
            c.execute("INSERT INTO t (v) VALUES ('x')")
            c.execute("INSERT INTO t (v) VALUES (NULL)")
    with pg.tx() as c:
        assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
        assert c.columns("t") == {"id", "v"}


@needs_pg
def test_each_service_keeps_to_its_own_schema(pg):
    other = ServiceDB("demo2", "CREATE TABLE IF NOT EXISTS t (id TEXT PRIMARY KEY);", url=PG_URL,
                      namespace=pg.namespace + "_b")
    try:
        with pg.tx() as c:
            c.execute("INSERT INTO t (v) VALUES ('mine')")
        with other.tx() as c:
            assert c.columns("t") == {"id"}
            assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0
    finally:
        other.drop_namespace()


@needs_pg
def test_a_connection_the_server_closed_is_replaced_before_the_next_transaction(pg):
    with pg.tx() as c:
        c.execute("INSERT INTO t (v) VALUES ('kept')")
    import psycopg
    with psycopg.connect(PG_URL, autocommit=True) as admin:   # what Neon does to an idle connection
        admin.execute("SELECT pg_terminate_backend(%s)", (pg._conn.info.backend_pid,))
    with pg.tx() as c:   # the old connection is dead (not yet known to be): the first statement reconnects
        assert [r["v"] for r in c.execute("SELECT v FROM t")] == ["kept"]


@needs_pg
def test_a_transaction_that_already_ran_a_statement_is_not_replayed(pg):
    import psycopg
    with pytest.raises(psycopg.Error):
        with pg.tx() as c:
            c.execute("INSERT INTO t (v) VALUES ('half')")
            with psycopg.connect(PG_URL, autocommit=True) as admin:
                admin.execute("SELECT pg_terminate_backend(%s)", (pg._conn.info.backend_pid,))
            c.execute("INSERT INTO t (v) VALUES ('rest')")
    with pg.tx() as c:
        assert c.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 0


@needs_pg
def test_user_names_ignore_case_on_postgres():
    db = user_store.open_db(url=PG_URL, namespace=f"t_user_{uuid.uuid4().hex[:10]}")
    try:
        user_store.sign_up(db, "Alice", "correct horse battery")
        with pytest.raises(user_store.UsernameTaken):
            user_store.sign_up(db, "aLICE", "correct horse battery")
        assert user_store.log_in(db, "ALICE", "correct horse battery")[0]["username"] == "Alice"
    finally:
        db.drop_namespace()


def test_module_exports_stay_importable():
    from services.common import sqlite_db
    assert sqlite_db.ServiceDB is svc_db.ServiceDB


def test_database_url_tolerates_pasted_quotes_and_spaces(monkeypatch):
    from services.common import db as common_db
    monkeypatch.delenv("USER_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL_UNPOOLED", "")
    monkeypatch.setenv("DATABASE_URL", '  "postgresql://u:p@h/db?sslmode=require" ')
    assert common_db.database_url("user") == "postgresql://u:p@h/db?sslmode=require"
    monkeypatch.setenv("DATABASE_URL", "  ")
    assert common_db.database_url("user") is None


def test_connection_errors_never_show_the_password():
    from services.common import db as common_db
    msg = common_db.redact('invalid connection option "postgresql://owner:npg_secret@ep-x.neon.tech/neondb"')
    assert "npg_secret" not in msg and "postgresql://owner:***@ep-x.neon.tech" in msg
