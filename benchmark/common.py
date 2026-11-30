"""Shared benchmark helpers: the benchmark user, corpus ingestion, and relevance matching.

The benchmark indexes the test corpus for a dedicated user ("benchmark_bot") through the app's real
ingestion pipeline, so results reflect what users get. Run with the backend STOPPED: the embedded Qdrant
store can only be opened by one process at a time.
"""
import json
import re
import secrets
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services.document import catalog, vectorstore  # noqa: E402
from services.document.ingestion import file_sha256, ingest_file  # noqa: E402
from services.user import db as user_store  # noqa: E402

BENCH_DIR = Path(__file__).resolve().parent
BENCH_USER = "benchmark_bot"
CORPUS = ROOT / "benchmark" / "corpus"
CORPUS_FILES = [CORPUS / "CCS_using_SVM.pdf", CORPUS / "nlp_research_gate.pdf", CORPUS / "nlp.pdf",
                *sorted((BENCH_DIR / "corpus" / "wikipedia").glob("*.md")),
                # Added 2026-10-02: other subjects and document types (law, finance/tables, health, .docx)
                CORPUS / "CELEX_32016R0679_EN_TXT.pdf", CORPUS / "World Bank Annual Report 2024.pdf",
                CORPUS / "9789240061262-eng.pdf", CORPUS / "claude_wiki.docx"]


def load_questions() -> list[dict]:
    return json.loads((BENCH_DIR / "questions.json").read_text(encoding="utf-8"))["questions"]


def bench_user() -> dict:
    """The benchmark's own account in the User service's database (opened in-process, like the corpus below)."""
    users = user_store.open_db()
    try:
        user = next((u for u in user_store.list_users(users) if u["username"] == BENCH_USER), None)
        if not user:  # random password: this account is never logged into
            user, _, _ = user_store.sign_up(users, BENCH_USER, secrets.token_urlsafe(24))
    finally:
        users.close()
    return {"id": user["id"], "username": user["username"]}


def ensure_corpus(user: dict, reindex: bool = False) -> list[str]:
    """Index every corpus file for the benchmark user (skips files already indexed unless reindex=True)."""
    names = []
    for path in CORPUS_FILES:
        data = path.read_bytes()
        digest = file_sha256(data)
        existing = catalog.find_by_hash(digest, owner=user["id"])
        if existing and existing["status"] == "indexed" and not reindex:
            names.append(existing["original_name"])
            continue
        if existing:
            vectorstore.delete_document_vectors(user["id"], existing["id"])
            catalog.delete_document(existing["id"])
        doc = catalog.add_document(title=path.stem, original_name=path.name, file_name=path.name,
                                   ext=path.suffix.lower(), sha256=digest, size_bytes=len(data), owner=user["id"])
        for attempt in range(4):  # the free embedding tier rate-limits big batches: back off and retry
            try:
                result = ingest_file(path, user_id=user["id"], doc_id=doc["id"], filename=path.name)
                break
            except Exception as e:
                if attempt == 3:
                    raise
                print(f"   ingest {path.name} failed ({str(e)[:80]}), retrying in 60s")
                time.sleep(60)
        catalog.update_document(doc["id"], {"status": "indexed", "pages": result["pages"], "chunks": result["chunks"]})
        print(f"   indexed {path.name}: {result['chunks']} chunks")
        names.append(path.name)
    return names


def all_chunks(user: dict) -> list[dict]:
    """Every indexed chunk of the benchmark user, as {"source", "content", "page"}."""
    client = vectorstore.get_client()
    out, offset = [], None
    while True:
        points, offset = client.scroll(vectorstore.settings.collection_name,
                                       scroll_filter=vectorstore.user_filter(user["id"]),
                                       limit=256, offset=offset, with_payload=True)
        for p in points:
            meta = p.payload.get("metadata", {})
            out.append({"source": meta.get("source"), "content": p.payload.get("page_content", ""),
                        "page": meta.get("page")})
        if offset is None:
            return out


_ws = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _ws.sub(" ", text).lower()


def is_relevant(hit: dict, q: dict) -> bool:
    if hit.get("source") not in q["sources"]:
        return False
    if not q["gold"]:
        return True
    text = _norm(hit.get("content", ""))
    return any(_norm(g) in text for g in q["gold"])
