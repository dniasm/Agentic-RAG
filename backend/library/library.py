"""The document library: ingest through day7's pipeline, title, find by name or content, rename, delete.

Renaming a document changes it everywhere at once: its title in the catalog, the stored file's name in
data/library, and the "source"/"title" fields on its chunks in the vector store.
"""
import functools
import logging
import os
import copy
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from backend.library import catalog, config, file_checks, naming, storage, titles
from backend.library.logs import event
from backend.realtime.hub import hub
from services.common.log import in_context
from backend.documents import rag

log = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = rag.SUPPORTED_EXTENSIONS


class LibraryError(Exception):
    pass


# One change to stored files at a time: the chat and the queue worker run in different threads, and a rename that
# moves a file while an edit writes it (or two edits of one document) would leave the catalog and disk disagreeing.
WRITE_LOCK = threading.RLock()


LOCK_SLOW_SECONDS = 2.0   # held longer than this: one "lock_held" line in the audit log (everyone else waited)
_held = threading.local()   # how deep this thread is in the (re-entrant) lock: only the outermost hold is timed


def _exclusive(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with WRITE_LOCK:
            depth = getattr(_held, "depth", 0)
            _held.depth = depth + 1
            start = time.monotonic()
            try:
                return fn(*args, **kwargs)
            finally:
                _held.depth = depth
                held = time.monotonic() - start
                if depth == 0 and held > LOCK_SLOW_SECONDS:
                    event("lock_held", op=fn.__name__, seconds=round(held, 1))
    return wrapper


def _path(doc: dict) -> Path:
    return storage.local(doc["file_name"])   # fetched from the bucket if this machine doesn't have it


def _relocate(old: Path, new: Path) -> None:
    """Move a stored file on disk and in the bucket (the new copy is uploaded before the old one goes). If the bucket
    can't be written, the file goes back and the error is raised."""
    os.replace(old, new)
    try:
        storage.put(new)
    except Exception:
        os.replace(new, old)
        raise
    storage.remove(old)


def _set_chunk_fields(doc_id: str, owner: str, **fields) -> None:
    """Update metadata fields on every chunk of a document (no re-embedding). Chunks are found under their owner:
    each user's chunks carry their own user_id, which every search filters on."""
    rag.set_chunk_fields(owner, doc_id, fields)


def folder_of(owner: str) -> str:
    """Each user's files live in a folder of their own; the library from before accounts existed in the top folder."""
    return "" if owner == config.OWNER else owner


def stored_name(owner: str, title: str, ext: str, exclude_doc: dict | None = None) -> str:
    """A free file name for `title` in the owner's folder, as the path stored in the catalog ("<folder>/<name>").
    Taken: every catalog file in that folder and every file actually there (a leftover or half-finished file is never
    overwritten), except the excluded document's own. Call under WRITE_LOCK with the write or move that follows, so
    two files can't pick the same name."""
    folder = folder_of(owner)
    directory = config.LIBRARY_DIR / folder
    directory.mkdir(parents=True, exist_ok=True)
    in_folder = {rel.rsplit("/", 1)[-1] for rel in catalog.used_file_names(exclude_doc=(exclude_doc or {}).get("id"))
                 if (rel.rsplit("/", 1)[0] if "/" in rel else "") == folder.lower()}
    on_disk = {p.name.lower() for p in directory.iterdir() if p.is_file()}
    own = Path((exclude_doc or {}).get("file_name", "")).name.lower()
    name = naming.file_name_for(title, ext, (in_folder | on_disk) - {own})
    return f"{folder}/{name}" if folder else name


def _move_file(doc: dict, title: str) -> str:
    """Rename the stored file after `title`; returns the new file name. Call under WRITE_LOCK."""
    new_name = stored_name(doc["owner"], title, doc["ext"], exclude_doc=doc)
    if new_name != doc["file_name"]:
        old = _path(doc)
        if old.exists():
            _relocate(old, config.LIBRARY_DIR / new_name)
    return new_name


def _unique_title(title: str, exclude: str | None = None, owner: str = config.OWNER) -> str:
    """Ingest only: never give a new document a title another of the owner's documents already has."""
    taken = {naming.normalize(d["title"]) for d in catalog.list_documents(owner=owner) if d["id"] != exclude}
    candidate, n = title, 2
    while naming.normalize(candidate) in taken:
        candidate, n = f"{title} ({n})", n + 1
    return candidate


# ---------------------------------------------------------------- ingest
def add_file(original_name: str, data: bytes, owner: str = config.OWNER,
             conversation_id: str | None = None) -> tuple[dict, bool]:
    """Store an uploaded file. Returns (document, is_duplicate). Call process() next to index it."""
    original_name = Path(original_name or "").name or "document"
    ext = Path(original_name).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise LibraryError(f"Unsupported file type. Allowed: {', '.join(sorted(SUPPORTED_EXTENSIONS))}")
    if not data:
        raise LibraryError("The file is empty.")
    if len(data) > config.MAX_UPLOAD_MB * 1024 * 1024:
        raise LibraryError(f"The file is larger than {config.MAX_UPLOAD_MB} MB.")
    if ext in {".txt", ".md"}:
        data = file_checks.normalize_text(data)
    elif ext == ".docx":
        try:
            file_checks.check_docx(data)
        except file_checks.UnsafeFile as exc:
            raise LibraryError(str(exc)) from None

    digest = rag.file_sha256(data)
    existing = catalog.find_by_hash(digest, owner)
    if existing and existing["status"] != "failed":   # the same file, or the one it was before it was edited
        event("upload_duplicate", file=original_name, same_as=existing["title"], doc=existing["id"],
              edited_since=existing["sha256"] != digest)
        return existing, True
    if existing:  # an earlier attempt failed: start again
        delete(existing["id"])

    config.LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    provisional = titles.fallback_profile(original_name, "").title
    with WRITE_LOCK:
        file_name = stored_name(owner, provisional, ext)
        (config.LIBRARY_DIR / file_name).write_bytes(data)
        try:
            storage.put(config.LIBRARY_DIR / file_name)
        except Exception:
            (config.LIBRARY_DIR / file_name).unlink(missing_ok=True)
            raise
        doc = catalog.add_document(title=provisional, original_name=original_name, file_name=file_name, ext=ext,
                                   sha256=digest, size_bytes=len(data), owner=owner,
                                   conversation_id=conversation_id)
    event("upload", doc=doc["id"], file=original_name, bytes=len(data))
    return doc, False


# The one indexing queue (the library's uploads and day7's /api/documents): one file at a time, because the
# embedded Qdrant store is not safe for concurrent writers and Gemini's free tier allows 100 embedding requests
# a minute.
_queue = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ingest")


def queue(doc_id: str) -> None:
    """Index the document in the background (process())."""
    _queue.submit(in_context(process), doc_id)


def stop_queue() -> None:
    """On shutdown: files still waiting stay "processing" and are resumed at the next start."""
    _queue.shutdown(wait=False, cancel_futures=True)


def _push_doc(doc: dict, stage: str, **extra) -> None:
    """Tell the owner's open tabs where this file's indexing is (backend/realtime/schema.py library/document)."""
    hub.publish(doc["owner"], "library", "document", {"doc_id": doc["id"], "stage": stage, **extra})


def _progress(doc: dict, stage: str, done: int, total: int) -> None:
    """The service's Ingest / ReadPages progress, republished to the owner's open tabs: OCR page n of N, passages embedded."""
    if stage in ("ocr", "embedding"):
        _push_doc(doc, stage, done=done, total=total)


def process(doc_id: str, ask_title=None) -> dict:
    """Title the document, then index it with day7's ingestion pipeline (load, clean, chunk, embed, store)."""
    doc = catalog.get_document(doc_id)
    if doc is None:   # deleted while it waited in the queue
        return None
    _push_doc(doc, "reading")   # the read includes OCR of scanned pages
    try:
        pages, _ = rag.read_pages(_path(doc), on_progress=lambda stage, done, total: _progress(doc, stage, done, total))
        if not pages:
            raise rag.IngestionError("No extractable text found (the file may be scanned images).")
        opening = "\n\n".join(p["text"] for p in pages)[: config.TITLE_SOURCE_CHARS]
        others = [d["title"] for d in catalog.list_documents(owner=doc["owner"])
                  if d["id"] != doc_id and d["status"] != "failed"]
        profile, _ = titles.profile_document(doc["original_name"], opening, others, ask=ask_title)
        with WRITE_LOCK:   # choosing the title and the file name, and taking them, is one step for renames too
            title = _unique_title(profile.title, exclude=doc_id, owner=doc["owner"])
            file_name = _move_file(catalog.get_document(doc_id), title)
            catalog.update_document(doc_id, rename=(doc["original_name"], title, "titled"), title=title,
                                    file_name=file_name, summary=profile.summary, keywords=profile.keywords)

        result = rag.ingest(config.LIBRARY_DIR / file_name, user_id=doc["owner"], doc_id=doc_id, filename=title,
                            file_name=file_name,
                            on_progress=lambda stage, done, total: _progress(doc, stage, done, total))
        if catalog.get_document(doc_id) is None:   # deleted while it was being indexed
            rag.delete_document_vectors(doc["owner"], doc_id)
            return None
        from backend.library import export   # imported here: export imports editing, which imports this module
        pages = export.page_count(catalog.get_document(doc_id), result["pages"])
        catalog.update_document(doc_id, status="indexed", pages=pages, chunks=result["chunks"], error=None)
        event("indexed", doc=doc_id, title=title, chunks=result["chunks"], pages=pages)
        _push_doc(doc, "indexed", title=title)
    except Exception as e:
        log.exception("Ingesting %s failed", doc["original_name"])
        try:
            rag.delete_document_vectors(doc["owner"], doc_id)
        except Exception:
            pass
        catalog.update_document(doc_id, status="failed", error=str(e)[:300])
        event("index_failed", doc=doc_id, file=doc["original_name"], error=str(e)[:200])
        _push_doc(doc, "failed", error=str(e)[:200])
    return catalog.get_document(doc_id)


def ingest_path(path: Path, ask_title=None) -> tuple[dict, bool]:
    doc, duplicate = add_file(path.name, path.read_bytes())
    return (doc, True) if duplicate else (process(doc["id"], ask_title=ask_title), False)


@_exclusive
def delete(doc_id: str) -> None:
    doc = catalog.get_document(doc_id)
    if not doc:
        raise LibraryError("Document not found.")
    rag.delete_document_vectors(doc["owner"], doc_id)
    (config.LIBRARY_DIR / doc["file_name"]).unlink(missing_ok=True)
    shutil.rmtree(config.DATA_DIR / "versions" / doc_id, ignore_errors=True)
    storage.remove(config.LIBRARY_DIR / doc["file_name"])
    storage.remove_versions(doc_id)
    catalog.delete_document(doc_id)
    event("deleted", doc=doc_id, title=doc["title"])


# ---------------------------------------------------------------- rename
def name_conflicts(new_title: str, exclude: str) -> list[dict]:
    """The other documents of the same owner that already have this name."""
    doc = catalog.get_document(exclude)
    owner = doc["owner"] if doc else config.OWNER
    return [d for d in catalog.list_documents(owner=owner)
            if d["id"] != exclude and naming.same_name(d["title"], new_title)]


@_exclusive
def rename(doc_id: str, new_title: str) -> dict:
    """Rename now (the agent's guard decides beforehand whether it may). Returns {old_title, new_title, file_name}."""
    doc = catalog.get_document(doc_id)
    if not doc:
        raise LibraryError("Document not found.")
    title = naming.clean_title(new_title)
    file_name = _move_file(doc, title)
    try:
        if doc["status"] == "indexed":
            _set_chunk_fields(doc_id, doc["owner"], source=title, title=title, file_name=file_name)
    except Exception:
        if file_name != doc["file_name"]:  # put the file back so the catalog and disk still agree
            _relocate(config.LIBRARY_DIR / file_name, config.LIBRARY_DIR / doc["file_name"])
        raise
    catalog.update_document(doc_id, rename=(doc["title"], title, "user"), title=title, file_name=file_name)
    event("rename", doc=doc_id, old=doc["title"], new=title, file=file_name)
    return {"old_title": doc["title"], "new_title": title, "file_name": file_name}


# ---------------------------------------------------------------- find
def profile_text(doc: dict) -> str:
    parts = [f"Title: {doc['title']}", f"File: {doc['original_name']}"]
    if doc["summary"]:
        parts.append(f"Summary: {doc['summary']}")
    if doc["keywords"]:
        parts.append("Keywords: " + ", ".join(doc["keywords"]))
    return "\n".join(parts)


def _name_score(description: str, doc: dict, history: list[dict]) -> float:
    names = [(doc["title"], 1.0), (doc["original_name"], 1.0)]
    names += [(h["old_title"], 0.97) for h in history]  # names it used to have
    return max(naming.name_similarity(description, n) * w for n, w in names)


def _content_scores(description: str, docs: list[dict], owner: str) -> tuple[dict[str, float], dict[str, str], str]:
    """Best relevance per document from its chunks and its profile. Returns (scores, evidence, scorer).
    Only the owner's chunks are searched."""
    try:
        hits = rag.search([description], owner, k=12, min_score=0.0)["passages"]
    except Exception as e:
        log.warning("Content search failed: %s", str(e)[:200])
        hits = []
    known = {d["id"] for d in docs}
    hits = [h for h in hits if h.get("doc_id") in known]
    items = hits + [{"content": profile_text(d), "doc_id": d["id"], "profile": True} for d in docs]

    # day7's Voyage limiter, below answer reranking: when no slot is free, None at once and cosine scores below
    try:
        relevance = rag.rerank_texts(description, [i["content"] for i in items], priority="find")
    except Exception as e:
        log.warning("Reranking failed: %s", str(e)[:200])
        relevance = None
    scored = None
    if relevance is not None:
        for item, r in zip(items, relevance):
            item["relevance"] = r
        scored = sorted(items, key=lambda i: i["relevance"], reverse=True)
    scores: dict[str, float] = {}
    evidence: dict[str, str] = {}
    if scored is not None:
        scorer = "voyage"
        for item in scored:  # best first
            doc_id = item["doc_id"]
            if doc_id not in scores:
                scores[doc_id] = item["relevance"]
            if doc_id not in evidence and not item.get("profile"):
                evidence[doc_id] = item["content"]
        return scores, evidence, scorer

    for h in sorted(hits, key=lambda h: h["score"], reverse=True):  # no reranker: cosine similarity of chunks
        scores.setdefault(h["doc_id"], h["score"])
        evidence.setdefault(h["doc_id"], h["content"])
    return scores, evidence, "cosine"


def _thresholds(scorer: str) -> tuple[float, float, float]:
    if scorer == "cosine":
        return config.COSINE_HIGH, config.COSINE_LOW, config.COSINE_MARGIN
    if scorer == "voyage":
        return config.MATCH_HIGH, config.MATCH_LOW, config.MATCH_MARGIN
    return config.MATCH_HIGH, config.MATCH_LOW, config.MATCH_MARGIN


def snippet(text: str, limit: int = 180) -> str:
    """One line of at most `limit` characters, cut at a word."""
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


_FIND_CACHE: dict = {}   # (description, catalog version) -> (time, result)


def find(description: str, owner: str = config.OWNER) -> dict:
    """find_documents, reused while nothing in the library has changed: the agent often looks the same document up
    again in a follow-up message, and each search costs a Gemini embedding and a Voyage rerank call."""
    key = (owner, " ".join(description.lower().split()), catalog.version())
    hit = _FIND_CACHE.get(key)
    if hit and time.monotonic() - hit[0] < config.FIND_CACHE_SECONDS:
        return copy.deepcopy(hit[1])
    result = _find(description, owner)
    if len(_FIND_CACHE) > 200:
        _FIND_CACHE.clear()
    _FIND_CACHE[key] = (time.monotonic(), result)
    return copy.deepcopy(result)


def _find(description: str, owner: str = config.OWNER) -> dict:
    """Which document does `description` mean? It can be a name, part of one, or what the document is about.

    decision:
        unique     one document clearly matches
        ambiguous  several match about equally (same or similar names, or similar content)
        uncertain  only a weak match: confirm with the user first
        none       nothing matches
    """
    docs = catalog.list_documents(status="indexed", owner=owner)
    if not docs:
        return {"decision": "none", "reason": "empty_library", "candidates": []}

    histories = catalog.rename_histories()
    names = {d["id"]: _name_score(description, d, histories.get(d["id"], [])) for d in docs}
    best_name = max(names.values())
    named = [d for d in docs if names[d["id"]] >= config.NAME_EXACT and names[d["id"]] >= best_name - 0.05]

    content, evidence, scorer = ({}, {}, "name") if len(named) == 1 else _content_scores(description, docs, owner)
    high, low, margin = _thresholds(scorer if scorer != "name" else "voyage")

    def combined(doc_id: str) -> float:
        name = names[doc_id]
        from_name = low + (name - 0.6) * (high - low) / 0.3 if name >= 0.6 else 0.0  # 0.6 -> low, 0.9 -> high
        return round(max(content.get(doc_id, 0.0), from_name), 4)

    if len(named) == 1:
        decision, reason, ranked = "unique", "name", [(named[0], 1.0)]
    elif len(named) > 1:
        decision, reason = "ambiguous", "same_name"
        ranked = [(d, combined(d["id"])) for d in named]
    else:
        ranked = sorted(((d, combined(d["id"])) for d in docs), key=lambda x: x[1], reverse=True)
        top = ranked[0][1]
        close = [r for r in ranked if r[1] >= low and top - r[1] <= margin]
        if top < low:
            decision, reason = "none", "no_match"
        elif len(close) > 1:
            decision, reason, ranked = "ambiguous", "similar_content", close + [r for r in ranked if r not in close]
        elif top < high:
            decision, reason = "uncertain", "weak_match"
        else:
            decision, reason = "unique", "content"

    if decision == "unique":
        keep = ranked[:1]
    elif decision == "none":
        keep = ranked[:3]  # the nearest documents, so the agent can offer them
    else:
        keep = [r for r in ranked if r[1] >= low] or ranked[:3]
    return {
        "decision": decision,
        "reason": reason,
        "scorer": scorer,
        "candidates": [{
            "doc_id": d["id"], "title": d["title"], "original_name": d["original_name"],
            "summary": snippet(d["summary"], 220), "score": score, "name_match": names[d["id"]],
            **({"evidence": snippet(evidence[d["id"]])} if d["id"] in evidence else {}),
        } for d, score in keep[:5]],
    }


# ---------------------------------------------------------------- accounts
@_exclusive
def give_legacy_library_to(user_id: str) -> int:
    """The first account takes the library from before accounts existed: each document becomes the user's, its file
    moves into the user's folder and its chunks carry the user's id. Returns how many documents moved."""
    moved = 0
    for doc in catalog.list_documents(owner=config.OWNER):
        new_name = stored_name(user_id, Path(doc["file_name"]).stem, doc["ext"])
        old = _path(doc)
        if old.exists():
            _relocate(old, config.LIBRARY_DIR / new_name)
        if doc["status"] == "indexed":
            _set_chunk_fields(doc["id"], config.OWNER, user_id=user_id, file_name=new_name)
        catalog.update_document(doc["id"], owner=user_id, file_name=new_name)
        moved += 1
    return moved
