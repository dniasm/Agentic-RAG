"""One-off: copy the local data (SQLite service databases, local Qdrant folders, library files) into the cloud stores
(Postgres, Qdrant Cloud, an S3 bucket). The source is only read: SQLite files and Qdrant folders are copied to a temp
folder first and opened there; library files are read in place.

    python scripts/copy_to_cloud.py --dry-run                  # what would be copied (needs no cloud settings)
    python scripts/copy_to_cloud.py                            # copy everything, then verify counts
    python scripts/copy_to_cloud.py --only sql,files --force   # some parts; --force writes into a non-empty target

Targets come from the environment, then .env at the repo root: DATABASE_URL (or USER_/CONVERSATION_/MEMORY_/
DOCUMENT_DATABASE_URL), QDRANT_URL + QDRANT_API_KEY, S3_BUCKET + S3_ENDPOINT_URL + S3_REGION + S3_ACCESS_KEY_ID +
S3_SECRET_ACCESS_KEY + S3_PREFIX. Secrets are never printed. Exit status 1 if a target is refused or verification fails.

--force: Postgres tables are emptied (TRUNCATE) before the copy; Qdrant points and bucket objects with the same id/key
are overwritten, others stay (so verification then reports the extras).
"""
import argparse
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SERVICES = ("user", "conversation", "memory", "document")
QDRANT_FOLDERS = {"memory": "memory_qdrant", "document": "document_qdrant"}
# payload fields the services index (services/memory/vectors.py, services/document/vectorstore.py)
QDRANT_INDEXES = {"memory": ("user_id", "conversation_id"), "document": ("metadata.user_id", "metadata.doc_id")}
PARTS = ("sql", "vectors", "files")
FILE_FOLDERS = ("library", "versions")
BATCH = 500


class Refused(Exception):
    """A target already holds data (and --force wasn't given), or isn't configured."""


def load_env(extra: dict | None = None) -> dict:
    """The process environment over the repo's .env (no side effects on os.environ)."""
    env: dict = {}
    dotenv = ROOT / ".env"
    if dotenv.is_file():
        for line in dotenv.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
            if m and not line.lstrip().startswith("#"):
                v = m.group(2)
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                env[m.group(1)] = v
    env.update({k: v for k, v in os.environ.items() if v != ""})
    env.update(extra or {})
    return env


def pg_url(env: dict, service: str) -> str | None:
    return (env.get(f"{service.upper()}_DATABASE_URL") or env.get("DATABASE_URL_UNPOOLED")
            or env.get("DATABASE_URL") or None)


def s3_key(env: dict, rel: str) -> str:
    prefix = (env.get("S3_PREFIX") or "").strip("/")
    return f"{prefix}/{rel}" if prefix else rel


# ------------------------------------------------------------------ report
class Report:
    def __init__(self):
        self.rows: list[tuple[str, str, object, object]] = []   # (area, name, source, target)

    def add(self, area: str, name: str, source, target) -> None:
        self.rows.append((area, name, source, target))

    @property
    def failed(self) -> list:
        return [r for r in self.rows if r[2] != r[3]]

    def print(self) -> None:
        if not self.rows:
            return
        width = max(len(f"{a}: {n}") for a, n, _, _ in self.rows)
        print(f"\n{'item'.ljust(width)}  {'source':>14}  {'target':>14}  result")
        for area, name, src, dst in self.rows:
            print(f"{f'{area}: {name}'.ljust(width)}  {str(src):>14}  {str(dst):>14}  {'ok' if src == dst else 'MISMATCH'}")
        print(f"\n{len(self.rows) - len(self.failed)} of {len(self.rows)} checks match.")


# ------------------------------------------------------------------ source snapshots
def snapshot_sqlite(path: Path, tmp: Path) -> sqlite3.Connection:
    """Open a copy of the database (with its WAL, so recent writes count): the original is never opened."""
    dest = tmp / path.name
    shutil.copy2(path, dest)
    wal = path.with_name(path.name + "-wal")
    if wal.is_file():
        shutil.copy2(wal, dest.with_name(dest.name + "-wal"))
    conn = sqlite3.connect(dest)
    conn.text_factory = lambda b: b.decode("utf-8", "replace")
    return conn


def sqlite_tables(conn) -> list[str]:
    """User tables, parents before the tables that reference them."""
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    deps = {n: {r[2] for r in conn.execute(f'PRAGMA foreign_key_list("{n}")') if r[2] in names and r[2] != n} for n in names}
    ordered: list[str] = []
    while len(ordered) < len(names):
        ready = [n for n in sorted(names) if n not in ordered and deps[n] <= set(ordered)]
        ordered.extend(ready or [n for n in sorted(names) if n not in ordered])   # a cycle: the rest in name order
    return ordered


def source_counts(conn) -> dict[str, int]:
    return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in sqlite_tables(conn)}


# ------------------------------------------------------------------ SQL
def open_target_db(service: str, url: str, prefix: str):
    import importlib
    from services.common.db import PG_NAMESPACES
    store = importlib.import_module(f"services.{service}.db")
    return store.open_db(url=url, namespace=prefix + PG_NAMESPACES.get(service, service))


def pg_columns(tx, table: str) -> list[tuple[str, str, bool]]:
    """(name, data_type, generated) for the table in the service's schema, in column order."""
    rows = tx.execute("SELECT column_name, data_type, column_default, is_identity FROM information_schema.columns "
                      "WHERE table_schema = current_schema() AND table_name = ? ORDER BY ordinal_position",
                      (table,)).fetchall()
    return [(r[0], r[1], (r[2] or "").startswith("nextval") or r[3] == "YES") for r in rows]


def pg_tables(tx) -> list[str]:
    return [r[0] for r in tx.execute("SELECT table_name FROM information_schema.tables "
                                     "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'").fetchall()]


def convert(value, data_type: str):
    """A SQLite value in the shape the Postgres column wants."""
    if value is None:
        return None
    if data_type == "boolean":
        return bool(value)
    if data_type == "bytea":
        return value.encode("utf-8") if isinstance(value, str) else bytes(value)
    if data_type in ("text", "character varying", "character"):
        text = value.decode("utf-8", "replace") if isinstance(value, (bytes, bytearray)) else str(value)
        return text.replace("\x00", "")
    if data_type == "double precision" or data_type == "real":
        return float(value)
    if data_type in ("integer", "bigint", "smallint") and isinstance(value, str):
        return int(value)
    return value


def copy_sql_service(service: str, src: sqlite3.Connection, db, report: Report) -> None:
    with db.tx() as c:   # the service's own DDL and migrations ran when the first transaction opened
        targets = set(pg_tables(c))
        tables = sqlite_tables(src)
        missing = [t for t in tables if t not in targets]
        if missing:
            raise Refused(f"{service}: the Postgres schema has no table {', '.join(missing)} (source and code differ)")
        if any(c.execute(f'SELECT 1 FROM "{t}" LIMIT 1').fetchone() for t in targets):   # only with --force
            c.execute("TRUNCATE " + ", ".join(f'"{t}"' for t in sorted(targets)) + " RESTART IDENTITY CASCADE")
        for table in tables:
            cols = pg_columns(c, table)
            src_cols = [r[1] for r in src.execute(f'PRAGMA table_info("{table}")')]
            unknown = [n for n in src_cols if n not in {name for name, _, _ in cols}]
            if unknown:
                raise Refused(f"{service}.{table}: source columns {', '.join(unknown)} have no Postgres column")
            # a generated column the source doesn't have (`seq`) fills itself, in the order the rows are inserted
            use = [(n, t) for n, t, _ in cols if n in src_cols]
            names = ", ".join(f'"{n}"' for n, _ in use)
            insert = f'INSERT INTO "{table}" ({names}) VALUES ({", ".join("?" for _ in use)})'
            cur = src.execute(f'SELECT {names} FROM "{table}" ORDER BY rowid')   # rowid order = insertion order
            while True:
                batch = cur.fetchmany(BATCH)
                if not batch:
                    break
                c.executemany(insert, [tuple(convert(v, t) for v, (_, t) in zip(row, use)) for row in batch])
            for name, _, generated in cols:
                if generated:   # rows came with their own ids: move the counters past them
                    c.execute(f"SELECT setval(pg_get_serial_sequence('\"{table}\"', '{name}'), "
                              f'COALESCE(MAX("{name}"), 1), MAX("{name}") IS NOT NULL) FROM "{table}"')
        for table in sorted(targets):
            n_src = src.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0] if table in tables else 0
            report.add("sql", f"{service}.{table}", n_src, c.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])


def check_sql_empty(service: str, db, force: bool) -> None:
    with db.tx() as c:
        filled = [t for t in pg_tables(c) if c.execute(f'SELECT 1 FROM "{t}" LIMIT 1').fetchone()]
    if filled and not force:
        raise Refused(f"{service}: Postgres already has rows in {', '.join(sorted(filled))} (--force empties those tables first)")


# ------------------------------------------------------------------ vectors
def copy_qdrant_folder(service: str, folder: Path, target, tmp: Path, report: Report, force: bool) -> None:
    from qdrant_client import QdrantClient, models
    work = tmp / f"qdrant_{service}"
    shutil.copytree(folder, work, ignore=shutil.ignore_patterns(".lock"))
    source = QdrantClient(path=str(work))
    try:
        for coll in source.get_collections().collections:
            name = coll.name
            params = source.get_collection(name).config.params
            if target.collection_exists(name):
                have = target.count(name, exact=True).count
                if have and not force:
                    raise Refused(f"vectors: collection {name} already has {have} points (--force overwrites same ids)")
            else:
                kwargs = {"vectors_config": params.vectors}
                if params.sparse_vectors:
                    kwargs["sparse_vectors_config"] = params.sparse_vectors
                target.create_collection(name, **kwargs)
            for field in QDRANT_INDEXES[service]:   # a server needs an index on each field it filters on
                target.create_payload_index(name, field_name=field, field_schema=models.PayloadSchemaType.KEYWORD)
            offset = None
            while True:
                points, offset = source.scroll(name, limit=BATCH, offset=offset, with_payload=True, with_vectors=True)
                if points:
                    target.upsert(name, points=[models.PointStruct(id=p.id, vector=p.vector, payload=p.payload)
                                                for p in points], wait=True)
                if offset is None:
                    break
            report.add("vectors", name, source.count(name, exact=True).count, target.count(name, exact=True).count)
    finally:
        source.close()


def count_qdrant_folder(folder: Path, tmp: Path, service: str) -> dict[str, int]:
    from qdrant_client import QdrantClient
    work = tmp / f"qdrant_{service}_count"
    shutil.copytree(folder, work, ignore=shutil.ignore_patterns(".lock"))
    client = QdrantClient(path=str(work))
    try:
        return {c.name: client.count(c.name, exact=True).count for c in client.get_collections().collections}
    finally:
        client.close()


def open_target_qdrant(env: dict):
    from qdrant_client import QdrantClient
    url = env.get("QDRANT_URL")
    if not url:
        raise Refused("vectors: QDRANT_URL is not set")
    if url.startswith(("http://", "https://")):
        return QdrantClient(url=url, api_key=env.get("QDRANT_API_KEY") or None)
    return QdrantClient(path=url)   # a folder: a second embedded store (tests)


def check_qdrant_empty(target, names: list[str], force: bool) -> None:
    for name in names:
        if target.collection_exists(name):
            have = target.count(name, exact=True).count
            if have and not force:
                raise Refused(f"vectors: collection {name} already has {have} points (--force overwrites same ids)")


# ------------------------------------------------------------------ files
def local_files(data_dir: Path) -> dict[str, Path]:
    found = {}
    for folder in FILE_FOLDERS:
        base = data_dir / folder
        for p in sorted(base.rglob("*")) if base.is_dir() else []:
            if p.is_file() and not p.name.endswith(".part"):
                found[p.relative_to(data_dir).as_posix()] = p
    return found


def open_target_s3(env: dict):
    if not env.get("S3_BUCKET"):
        raise Refused("files: S3_BUCKET is not set")
    import boto3
    from botocore.config import Config
    return boto3.client(
        "s3", endpoint_url=env.get("S3_ENDPOINT_URL") or None, region_name=env.get("S3_REGION") or "auto",
        aws_access_key_id=env.get("S3_ACCESS_KEY_ID") or None, aws_secret_access_key=env.get("S3_SECRET_ACCESS_KEY") or None,
        config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 4, "mode": "standard"}))


def bucket_objects(s3, env: dict) -> dict[str, int]:
    """key -> size of the objects under the library/ and versions/ folders (with the prefix)."""
    found: dict[str, int] = {}
    for folder in FILE_FOLDERS:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=env["S3_BUCKET"], Prefix=s3_key(env, folder) + "/"):
            found.update({o["Key"]: o["Size"] for o in page.get("Contents", [])})
    return found


def check_bucket_empty(s3, env: dict, force: bool) -> None:
    have = bucket_objects(s3, env)
    if have and not force:
        raise Refused(f"files: the bucket already has {len(have)} objects under library/ and versions/ (--force overwrites same keys)")


def copy_files(data_dir: Path, s3, env: dict, report: Report) -> None:
    files = local_files(data_dir)
    for rel, path in files.items():
        s3.upload_file(str(path), env["S3_BUCKET"], s3_key(env, rel))
    expected = {s3_key(env, rel): p.stat().st_size for rel, p in files.items()}
    after = bucket_objects(s3, env)
    report.add("files", "objects", len(expected), len(after))
    report.add("files", "bytes", sum(expected.values()), sum(after.values()))
    report.add("files", "same key and size", len(expected), sum(1 for k, s in expected.items() if after.get(k) == s))


# ------------------------------------------------------------------ main
def run(args, env: dict) -> int:
    parts = [p.strip() for p in args.only.split(",") if p.strip()]
    bad = [p for p in parts if p not in PARTS]
    if bad:
        print(f"unknown part(s) in --only: {', '.join(bad)} (choose from {', '.join(PARTS)})")
        return 2
    source = Path(args.source).resolve()
    services_dir = Path(args.services_dir).resolve() if args.services_dir else source / "services"
    report = Report()
    sql_jobs: list[tuple[str, sqlite3.Connection, object]] = []   # (service, source snapshot, target db)
    qdrant_jobs: list[tuple[str, Path]] = []
    target_q = s3 = None
    with tempfile.TemporaryDirectory(prefix="copy_to_cloud_") as t:
        tmp = Path(t)
        try:
            # 1. look at the sources, and (unless dry) open every target and refuse before anything is written
            if "sql" in parts:
                for service in SERVICES:
                    db_file = services_dir / f"{service}.db"
                    if not db_file.is_file():
                        print(f"sql: {db_file} not found, skipped")
                        continue
                    src = snapshot_sqlite(db_file, tmp)
                    if args.dry_run:
                        for table, n in source_counts(src).items():
                            print(f"[dry-run] sql {service}.{table}: {n} rows -> Postgres schema {service}")
                        src.close()
                        continue
                    url = pg_url(env, service)
                    if not url:
                        raise Refused("sql: no DATABASE_URL (or <SERVICE>_DATABASE_URL) is set")
                    db = open_target_db(service, url, args.pg_namespace_prefix)
                    sql_jobs.append((service, src, db))
                    check_sql_empty(service, db, args.force)
            if "vectors" in parts:
                for s, f in QDRANT_FOLDERS.items():
                    if not (services_dir / f).is_dir():
                        print(f"vectors: {services_dir / f} not found, skipped")
                        continue
                    if args.dry_run:
                        for name, n in count_qdrant_folder(services_dir / f, tmp, s).items():
                            print(f"[dry-run] vectors {name}: {n} points -> Qdrant collection {name}")
                    else:
                        qdrant_jobs.append((s, services_dir / f))
                if qdrant_jobs:
                    target_q = open_target_qdrant(env)
                    for s, folder in qdrant_jobs:
                        check_qdrant_empty(target_q, list(count_qdrant_folder(folder, tmp, s)), args.force)
            if "files" in parts:
                files = local_files(source)
                if args.dry_run:
                    print(f"[dry-run] files: {len(files)} files, {sum(p.stat().st_size for p in files.values())} bytes "
                          f"from {source} ({', '.join(FILE_FOLDERS)}) -> bucket")
                else:
                    s3 = open_target_s3(env)
                    check_bucket_empty(s3, env, args.force)
            if args.dry_run:
                print("[dry-run] nothing was written.")
                return 0
            # 2. copy and verify
            for service, src, db in sql_jobs:
                copy_sql_service(service, src, db, report)
            for s, folder in qdrant_jobs:
                copy_qdrant_folder(s, folder, target_q, tmp, report, args.force)
            if s3 is not None:
                copy_files(source, s3, env, report)
        except Refused as e:
            print(f"refused: {e}")
            return 1
        finally:
            for _, src, db in sql_jobs:
                src.close()
                db.close()
            if target_q is not None:
                target_q.close()
    report.print()
    return 1 if report.failed else 0


def main(argv: list[str] | None = None, env: dict | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--source", default=None, help="library data dir (default: LIBRARY_DATA_DIR, else backend/data)")
    ap.add_argument("--services-dir", default=None, help="folder of user.db ... and the *_qdrant folders (default: <source>/services)")
    ap.add_argument("--only", default=",".join(PARTS), help="comma list of: sql, vectors, files (default: all)")
    ap.add_argument("--dry-run", action="store_true", help="print what would be copied; write nothing")
    ap.add_argument("--force", action="store_true", help="write into targets that already hold data")
    ap.add_argument("--pg-namespace-prefix", default="", help=argparse.SUPPRESS)   # tests: a throw-away schema name
    args = ap.parse_args(argv)
    env = load_env() if env is None else env
    args.source = args.source or env.get("LIBRARY_DATA_DIR") or str(ROOT / "backend" / "data")
    return run(args, env)


if __name__ == "__main__":
    sys.exit(main())
