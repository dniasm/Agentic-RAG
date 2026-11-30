"""Library files in an S3-compatible bucket (moto stands in for it): uploads and edit versions are stored there, a
machine with an empty disk reads them back, and deleting removes them. With no bucket set nothing is uploaded."""
import shutil

import boto3
import pytest
from moto import mock_aws

from backend.config.settings import settings
from backend.library import catalog, config, editing, library, storage

BUCKET = "library-test"


@pytest.fixture
def bucket():
    fields = dict(s3_endpoint_url="", s3_bucket=BUCKET, s3_access_key_id="k", s3_secret_access_key="s",
                  s3_region="us-east-1", s3_prefix="demo")
    saved = {name: getattr(settings, name) for name in fields}
    with mock_aws():
        for name, value in fields.items():
            setattr(settings, name, value)
        storage.reset_client()
        s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")
        s3.create_bucket(Bucket=BUCKET)
        try:
            yield s3
        finally:
            for d in catalog.list_documents():   # while the bucket still exists (the autouse cleanup runs later)
                library.delete(d["id"])
            for name, value in saved.items():
                setattr(settings, name, value)
            storage.reset_client()


def keys(s3) -> set[str]:
    return {o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET, Prefix="demo/").get("Contents", [])}


def restart() -> None:
    """A new container: the disk cache is empty."""
    shutil.rmtree(config.DATA_DIR / "versions", ignore_errors=True)
    shutil.rmtree(config.LIBRARY_DIR, ignore_errors=True)


def add(tmp_path, text="Alpha beta gamma. Support vector machines draw margins."):
    path = tmp_path / "svm.txt"
    path.write_text(text, encoding="utf-8")
    doc, duplicate = library.ingest_path(path)
    assert doc["status"] == "indexed", doc["error"]
    return doc


def test_an_upload_is_stored_in_the_bucket(bucket, tmp_path):
    doc = add(tmp_path)
    doc = catalog.get_document(doc["id"])
    assert f"demo/library/{doc['file_name']}" in keys(bucket)
    body = bucket.get_object(Bucket=BUCKET, Key=f"demo/library/{doc['file_name']}")["Body"].read()
    assert body.decode().startswith("Alpha beta")


def test_a_fresh_disk_reads_the_file_from_the_bucket(bucket, tmp_path):
    doc = catalog.get_document(add(tmp_path)["id"])
    restart()
    assert not (config.LIBRARY_DIR / doc["file_name"]).exists()
    assert "Support vector" in editing.document_text(doc)             # cache miss: pulled from the bucket
    assert (config.LIBRARY_DIR / doc["file_name"]).exists()


def test_edit_and_undo_work_after_a_restart(bucket, tmp_path):
    doc = add(tmp_path)
    editing.edit(doc["id"], "append", text="A line added.")
    name = catalog.get_document(doc["id"])["file_name"]
    assert any(k.startswith(f"demo/versions/{doc['id']}/") for k in keys(bucket))
    restart()
    result = editing.undo(doc["id"])                                   # needs the saved version from the bucket
    assert result["status"] == "undone"
    assert "A line added." not in (config.LIBRARY_DIR / name).read_text(encoding="utf-8")
    restart()
    assert editing.redo(doc["id"])["status"] == "redone"               # the edited copy was kept in the bucket too
    assert "A line added." in (config.LIBRARY_DIR / name).read_text(encoding="utf-8")
    body = bucket.get_object(Bucket=BUCKET, Key=f"demo/library/{name}")["Body"].read()
    assert b"A line added." in body                                    # the bucket holds the edited file


def test_a_new_edit_drops_redo_versions_from_the_bucket(bucket, tmp_path):
    doc = add(tmp_path)
    editing.edit(doc["id"], "append", text="First.")
    editing.undo(doc["id"])
    assert any("redo-" in k for k in keys(bucket))
    editing.edit(doc["id"], "append", text="Second.")
    assert not any("redo-" in k for k in keys(bucket))


def test_rename_moves_the_object(bucket, tmp_path):
    doc = add(tmp_path)
    old = catalog.get_document(doc["id"])["file_name"]
    library.rename(doc["id"], "Renamed Notes")
    new = catalog.get_document(doc["id"])["file_name"]
    assert new != old
    assert f"demo/library/{new}" in keys(bucket) and f"demo/library/{old}" not in keys(bucket)


def test_delete_removes_the_objects(bucket, tmp_path):
    doc = add(tmp_path)
    editing.edit(doc["id"], "append", text="More.")
    assert keys(bucket)
    library.delete(doc["id"])
    assert keys(bucket) == set()


def test_nothing_is_uploaded_without_a_bucket(monkeypatch, tmp_path):
    with mock_aws():
        monkeypatch.setattr(settings, "s3_bucket", "")
        storage.reset_client()
        s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="k", aws_secret_access_key="s")
        s3.create_bucket(Bucket=BUCKET)
        doc = add(tmp_path)
        editing.edit(doc["id"], "append", text="x")
        assert not storage.enabled()
        assert s3.list_objects_v2(Bucket=BUCKET).get("KeyCount") == 0
