"""Service database fixtures. With TEST_DATABASE_URL set (a Postgres URL) the service DB tests run on Postgres, each
test in its own throw-away schema; without it they use SQLite files under tmp_path, as always."""
import os
import uuid

import pytest

PG_URL = os.environ.get("TEST_DATABASE_URL") or None


@pytest.fixture
def make_db(tmp_path):
    """make_db(store, name) -> a ServiceDB for a service's db module. Asking again for the same name opens another
    handle on the same data (a restart, a second connection)."""
    opened, namespaces, names = [], {}, {}   # every handle; namespace -> the first handle on it

    def make(store, name):
        if PG_URL is None:
            db = store.open_db(tmp_path / f"{name}.db")
        else:
            db = store.open_db(url=PG_URL, namespace=names.setdefault(name, f"t_{name}_{uuid.uuid4().hex[:10]}"))
        opened.append(db)
        namespaces.setdefault(db.namespace, db)
        return db

    yield make
    for db in opened:
        db.close()
    for db in namespaces.values():
        if db.postgres:
            db.drop_namespace()
