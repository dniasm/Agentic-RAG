"""Where the library's files live for good: an S3-compatible bucket when S3_BUCKET is set, else only local disk.

The local folder (config.DATA_DIR) stays the working copy that the rest of the code reads and writes (it needs real
paths); with a bucket it is a cache. Keys are the path under DATA_DIR ("library/<user>/<file>", "versions/<doc>/<file>"),
under the optional S3_PREFIX. Reads go through local() / ensure() (a missing file is downloaded first); writes call
put(), remove(), remove_tree() or sync_versions(). Logs and the font caches are not stored in the bucket.
"""
import functools
import logging
import threading
from pathlib import Path

from backend.config.settings import settings
from backend.library import catalog, config

log = logging.getLogger(__name__)

_client = None
_client_lock = threading.Lock()


def enabled() -> bool:
    return bool(settings.s3_bucket)


def _s3():
    global _client
    with _client_lock:
        if _client is None:
            import boto3
            from botocore.config import Config
            _client = boto3.client(
                "s3", endpoint_url=settings.s3_endpoint_url or None, region_name=settings.s3_region or None,
                aws_access_key_id=settings.s3_access_key_id or None,
                aws_secret_access_key=settings.s3_secret_access_key or None,
                config=Config(s3={"addressing_style": "path"}, retries={"max_attempts": 4, "mode": "standard"}))
        return _client


def reset_client() -> None:
    """Forget the client (a test changes the settings)."""
    global _client
    with _client_lock:
        _client = None


def _key(path: Path) -> str:
    rel = Path(path).resolve().relative_to(config.DATA_DIR).as_posix()
    prefix = settings.s3_prefix.strip("/")
    return f"{prefix}/{rel}" if prefix else rel


def _is_missing(e: Exception) -> bool:
    code = str(getattr(e, "response", {}).get("Error", {}).get("Code", ""))
    return code in ("404", "NoSuchKey", "NotFound")


def ensure(path: Path) -> Path:
    """The file at `path`, downloaded from the bucket first if it isn't on disk (and is in the bucket)."""
    if not enabled() or path.exists():
        return path
    try:
        key = _key(path)
    except ValueError:   # not under the data folder
        return path
    tmp = path.with_name(path.name + ".part")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _s3().download_file(settings.s3_bucket, key, str(tmp))
        tmp.replace(path)
    except Exception as e:
        tmp.unlink(missing_ok=True)
        if not _is_missing(e):
            log.warning("Couldn't fetch %s from the bucket", key, exc_info=True)
    return path


def local(file_name: str) -> Path:
    """The path of a stored library file (a name relative to LIBRARY_DIR), fetched from the bucket if need be."""
    return ensure(config.LIBRARY_DIR / file_name)


def put(path: Path) -> None:
    """Upload the file at `path`. Raises if the bucket can't be written (the caller decides whether that is fatal)."""
    if enabled() and path.is_file():
        _s3().upload_file(str(path), settings.s3_bucket, _key(path))


def remove(path: Path) -> None:
    """Delete the object for `path` (the local copy is the caller's)."""
    if enabled():
        _s3().delete_object(Bucket=settings.s3_bucket, Key=_key(path))


def _keys_under(prefix: str) -> dict[str, int]:
    found: dict[str, int] = {}
    for page in _s3().get_paginator("list_objects_v2").paginate(Bucket=settings.s3_bucket, Prefix=prefix):
        for o in page.get("Contents", []):
            found[o["Key"]] = o["Size"]
    return found


def _versions(doc_id: str) -> tuple[Path, str]:
    folder = config.DATA_DIR / "versions" / doc_id
    return folder, _key(folder) + "/"


def remove_versions(doc_id: str) -> None:
    if not enabled():
        return
    for key in _keys_under(_versions(doc_id)[1]):
        _s3().delete_object(Bucket=settings.s3_bucket, Key=key)


def ensure_versions(doc_id: str) -> bool:
    """Download the document's saved versions that aren't on disk. False if some couldn't be fetched."""
    if not enabled():
        return True
    folder, prefix = _versions(doc_id)
    try:
        return all(ensure(folder / key[len(prefix):]).exists() for key in _keys_under(prefix))
    except Exception:
        log.warning("Couldn't list the saved versions of %s", doc_id, exc_info=True)
        return False


def sync_versions(doc_id: str, delete: bool = True) -> None:
    """Make the bucket's saved versions of the document match the folder on disk (call after ensure_versions;
    delete=False only uploads, for when that couldn't fetch everything)."""
    if not enabled():
        return
    folder, prefix = _versions(doc_id)
    have = _keys_under(prefix)
    on_disk = {f"{prefix}{p.name}": p for p in folder.iterdir() if p.is_file()} if folder.is_dir() else {}
    for key, p in on_disk.items():
        if have.get(key) != p.stat().st_size:
            put(p)
    for key in (set(have) - set(on_disk) if delete else ()):
        _s3().delete_object(Bucket=settings.s3_bucket, Key=key)


def sync_file(file_name: str, delete: bool = True) -> None:
    """The bucket's copy of a library file follows the disk: uploaded if there, deleted if not (and delete)."""
    path = config.LIBRARY_DIR / file_name
    if path.is_file():
        put(path)
    elif delete:
        remove(path)


def synced(fn):
    """For an operation on a document (first argument: its id): fetch what it reads first; afterwards make the bucket
    match the disk for the file (under its old and its new name) and the saved versions. A bucket error after the
    operation is logged, not raised: the disk copy is uploaded again by the next operation on the document.
    Nothing is deleted from the bucket if the fetch before the operation was incomplete."""
    @functools.wraps(fn)
    def wrapper(doc_id, *args, **kwargs):
        if not enabled():
            return fn(doc_id, *args, **kwargs)
        before = catalog.get_document(doc_id)
        complete = True
        if before:
            complete = local(before["file_name"]).exists() and ensure_versions(doc_id)
        try:
            return fn(doc_id, *args, **kwargs)
        finally:
            try:
                for name in {d["file_name"] for d in (before, catalog.get_document(doc_id)) if d}:
                    sync_file(name, delete=complete)
                sync_versions(doc_id, delete=complete)
            except Exception:
                log.exception("Couldn't update the bucket after %s on %s", fn.__name__, doc_id)
    return wrapper
