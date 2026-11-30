"""scripts/copy_to_cloud.py end to end on small fixture data: SQLite -> Postgres (needs TEST_DATABASE_URL), a local
Qdrant folder -> a second local Qdrant folder, library files -> a moto S3 bucket. Verification passes, the source is
untouched, and a second run without --force refuses."""
import hashlib
import importlib.util
import os
import sys
import uuid
from pathlib import Path

import boto3
import pytest
from moto import mock_aws
from qdrant_client import QdrantClient, models

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("copy_to_cloud", ROOT / "scripts" / "copy_to_cloud.py")
cc = importlib.util.module_from_spec(spec)
sys.modules["copy_to_cloud"] = cc
spec.loader.exec_module(cc)

PG_URL = os.environ.get("TEST_DATABASE_URL") or None
BUCKET = "copy-test"


def tree_state(root: Path) -> dict[str, tuple[int, str]]:
    """(size, sha256) of every file under root: the source must come out the way it went in."""
    return {p.relative_to(root).as_posix(): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture
def source(tmp_path):
    """A data dir: services/{user,conversation,memory,document}.db, two Qdrant folders, library/ and versions/."""
    from services.conversation import db as conversation
    from services.document import db as document
    from services.memory import db as memory
    from services.user import db as user

    data = tmp_path / "data"
    services = data / "services"
    for name, store in (("user", user), ("conversation", conversation), ("memory", memory), ("document", document)):
        db = store.open_db(services / f"{name}.db")
        with db.tx() as c:
            if name == "user":
                c.executemany("INSERT INTO users (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
                              [("u2", "zoe", "h2", "2026-01-02"), ("u1", "Amy", "h1", "2026-01-01")])   # not id order
                c.execute("INSERT INTO auth_tokens VALUES ('t1', 'u1', '2026-01-01', '2027-01-01')")
                c.execute("INSERT INTO embed_usage VALUES ('2026-01-01', 'u1', 7)")
                c.executemany("INSERT INTO chat_messages (id, user_id, sent_at) VALUES (?, ?, ?)",
                              [(10, "u1", 1.5), (4, "u1", 2.5), (42, "u2", 3.5)])   # ids with gaps, out of order
                c.execute("INSERT INTO api_usage VALUES ('h', 'gemini', 0, 'm', 3, 90, 1)")
            elif name == "conversation":
                c.execute("INSERT INTO conversations VALUES ('c1', 'u1', 'Hello', '2026-01-01', '2026-01-02')")
                c.executemany("INSERT INTO messages (id, conversation_id, role, content, created_at, rewritten, sufficient) "
                              "VALUES (?, 'c1', 'user', ?, '2026-01-01', ?, ?)",
                              [("m-b", "second\x00 with a NUL", 1, 0), ("m-a", "first", 0, None)])   # inserted b, then a
            elif name == "memory":
                c.execute("INSERT INTO user_facts VALUES ('f1', 'u1', 'pet', 'Cat', '2026-01-01', '2026-01-01')")
            else:
                c.execute("INSERT INTO documents (id, title, original_name, file_name, ext, sha256, size_bytes, status, "
                          "created_at, updated_at) VALUES ('d1', 'T', 'o.txt', 'u1/T.txt', 'txt', 'x', 5, 'indexed', 'a', 'b')")
                c.executemany("INSERT INTO renames (id, doc_id, old_title, new_title, reason, at) VALUES (?, 'd1', 'a', 'b', 'user', 'x')",
                              [(5,), (9,)])
                c.execute("INSERT INTO page_text VALUES ('k', 'page')")
        db.close()
    mem = QdrantClient(path=str(services / "memory_qdrant"))
    mem.create_collection("user_memories", vectors_config=models.VectorParams(size=4, distance=models.Distance.COSINE))
    mem.upsert("user_memories", points=[
        models.PointStruct(id=str(uuid.uuid4()), vector=[1, 0, 0, 0], payload={"user_id": "u1", "text": "a"}),
        models.PointStruct(id=str(uuid.uuid4()), vector=[0, 1, 0, 0], payload={"user_id": "u1", "text": "b"})])
    mem.close()
    doc = QdrantClient(path=str(services / "document_qdrant"))
    doc.create_collection("docs", vectors_config={"dense": models.VectorParams(size=3, distance=models.Distance.COSINE)},
                          sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)})
    doc.upsert("docs", points=[models.PointStruct(
        id=i, vector={"dense": [1, 0, i], "bm25": models.SparseVector(indices=[1, 3], values=[0.5, float(i)])},
        payload={"metadata": {"user_id": "u1", "doc_id": "d1"}, "text": f"chunk {i}"}) for i in (1, 2, 3)])
    doc.close()
    (data / "library" / "u1").mkdir(parents=True)
    (data / "library" / "u1" / "T.txt").write_bytes(b"hello")
    (data / "versions" / "d1").mkdir(parents=True)
    (data / "versions" / "d1" / "v1.txt").write_bytes(b"older")
    (data / "logs").mkdir()
    (data / "logs" / "skipped.log").write_text("not copied")
    return data


@pytest.fixture
def cloud(tmp_path):
    """Target settings: a second local Qdrant folder, a moto bucket and (with TEST_DATABASE_URL) a throw-away set of
    Postgres schemas."""
    prefix = f"cc_{uuid.uuid4().hex[:8]}_"
    env = {"QDRANT_URL": str(tmp_path / "target_qdrant"), "S3_BUCKET": BUCKET, "S3_REGION": "us-east-1",
           "S3_ACCESS_KEY_ID": "k", "S3_SECRET_ACCESS_KEY": "s", "S3_PREFIX": "demo"}
    if PG_URL:
        env["DATABASE_URL"] = PG_URL
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")
        s3.create_bucket(Bucket=BUCKET)
        yield env, prefix, s3
    if PG_URL:
        for service in cc.SERVICES:
            cc.open_target_db(service, PG_URL, prefix).drop_namespace()


def run(source, env, prefix, *flags) -> int:
    return cc.main(["--source", str(source), "--pg-namespace-prefix", prefix, *flags], env=env)


def test_vectors_and_files_copy_verify_and_refuse_a_second_run(source, cloud, capsys):
    env, prefix, s3 = cloud
    before = tree_state(source)
    assert run(source, env, prefix, "--only", "vectors,files") == 0
    out = capsys.readouterr().out
    assert "MISMATCH" not in out and "vectors: docs" in out and "vectors: user_memories" in out

    keys = {o["Key"]: o["Size"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"]}
    assert keys == {"demo/library/u1/T.txt": 5, "demo/versions/d1/v1.txt": 5}   # logs/ is not copied

    target = QdrantClient(path=env["QDRANT_URL"])
    point = target.retrieve("docs", ids=[2], with_vectors=True, with_payload=True)[0]
    assert point.payload == {"metadata": {"user_id": "u1", "doc_id": "d1"}, "text": "chunk 2"}
    assert point.vector["dense"] == [1, 0, 2] and point.vector["bm25"].values == [0.5, 2.0]
    assert target.count("user_memories", exact=True).count == 2
    target.close()

    assert tree_state(source) == before   # the source is exactly as it was

    assert run(source, env, prefix, "--only", "vectors,files") == 1   # targets hold data now
    assert "refused" in capsys.readouterr().out
    assert run(source, env, prefix, "--only", "vectors,files", "--force") == 0
    assert tree_state(source) == before


def test_dry_run_writes_nothing_and_needs_no_target(source, capsys):
    before = tree_state(source)
    assert cc.main(["--source", str(source), "--dry-run"], env={}) == 0
    out = capsys.readouterr().out
    assert "[dry-run] sql user.users: 2 rows" in out and "vectors docs: 3 points" in out and "files: 2 files, 10 bytes" in out
    assert tree_state(source) == before


def test_a_mismatch_fails_the_run(source, cloud, capsys, monkeypatch):
    env, prefix, _ = cloud
    monkeypatch.setattr(cc, "copy_files", lambda data_dir, s3, env, report: report.add("files", "objects", 2, 1))
    assert run(source, env, prefix, "--only", "files") == 1
    assert "MISMATCH" in capsys.readouterr().out


@pytest.mark.skipif(PG_URL is None, reason="TEST_DATABASE_URL is not set")
def test_everything_to_postgres(source, cloud, capsys):
    env, prefix, _ = cloud
    before = tree_state(source)
    assert run(source, env, prefix) == 0
    out = capsys.readouterr().out
    assert "MISMATCH" not in out and "sql: user.users" in out
    assert tree_state(source) == before

    udb = cc.open_target_db("user", PG_URL, prefix)
    cdb = cc.open_target_db("conversation", PG_URL, prefix)
    ddb = cc.open_target_db("document", PG_URL, prefix)
    try:
        with udb.tx() as c:
            assert [r[0] for r in c.execute("SELECT id FROM users ORDER BY seq")] == ["u2", "u1"]   # insertion order kept
            assert [r[0] for r in c.execute("SELECT id FROM chat_messages ORDER BY sent_at")] == [10, 4, 42]
            assert c.execute("SELECT limited FROM api_usage").fetchone()[0] == 1
            nxt = c.execute("INSERT INTO chat_messages (user_id, sent_at) VALUES ('u1', 9) RETURNING id").fetchone()[0]
            assert nxt == 43   # the id counter moved past the copied ids
        with cdb.tx() as c:
            rows = c.execute("SELECT id, content, rewritten, sufficient FROM messages ORDER BY seq").fetchall()
            assert [r[0] for r in rows] == ["m-b", "m-a"]
            assert rows[0][1] == "second with a NUL" and rows[0][2] == 1 and rows[1][3] is None
        with ddb.tx() as c:
            assert [r[0] for r in c.execute("SELECT id FROM renames ORDER BY id")] == [5, 9]
            assert c.execute("INSERT INTO renames (doc_id, old_title, new_title, reason, at) "
                             "VALUES ('d1', 'a', 'b', 'user', 'x') RETURNING id").fetchone()[0] == 10
            assert c.execute("SELECT count(*) FROM document_uploads").fetchone()[0] == 0
    finally:
        for db in (udb, cdb, ddb):
            db.close()

    assert run(source, env, prefix) == 1   # everything is there already
    assert "refused" in capsys.readouterr().out
    assert run(source, env, prefix, "--force") == 0   # --force empties the tables and copies again
    assert tree_state(source) == before
