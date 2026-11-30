"""Conversation service SQL: conversations and messages, every read of a conversation scoped by its user id (a
conversation that is not yours is simply not found). Plain sync functions; the servicer runs them on a thread.

conversation.db is this service's own file (services.common.db; the `conversation` schema on Postgres). `user_id` is the User service's id kept as
a plain value: there is no foreign key to a table that lives in another service.
"""
import json
import uuid
from datetime import datetime, timezone

from services.common.db import ServiceDB, to_pg_schema
from services.common.log import get_request_id

# Every version of an exchange (a user message and the reply right after it). The messages rows hold the ACTIVE
# version's text, so every read, the stats and the history keep working; version 1 ('original') is recorded from
# them when the exchange is first edited or regenerated. CREATE IF NOT EXISTS: an existing database gets the table
# when the service next opens it, on SQLite and Postgres alike.
VERSIONS_SQL = """
CREATE TABLE IF NOT EXISTS message_versions (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    user_message_id TEXT NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL,
    kind TEXT NOT NULL,                 -- original | edit | regenerate
    user_content TEXT NOT NULL,
    assistant_message_id TEXT,          -- NULL when the exchange had no reply in this version
    assistant_content TEXT,
    assistant_tool TEXT,
    assistant_meta TEXT,
    active INTEGER NOT NULL DEFAULT 0,  -- 1 on exactly one version of an exchange
    created_at TEXT NOT NULL,
    UNIQUE (user_message_id, version_no)
);
CREATE INDEX IF NOT EXISTS idx_versions_conv ON message_versions(conversation_id, user_message_id);
"""

# The transactional outbox: an event row is written in the same transaction as the change it announces, so the change
# and its event are both there or neither is. The relay (services/conversation/outbox.py) pushes pending rows
# (delivered_at IS NULL) to the subscribers. CREATE IF NOT EXISTS: an existing database gets the table when the service
# next opens it. created_at and delivered_at are milliseconds since the epoch.
OUTBOX_SQL = """
CREATE TABLE IF NOT EXISTS outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,   -- delivery order
    id TEXT NOT NULL UNIQUE,
    type TEXT NOT NULL,
    user_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    request_id TEXT NOT NULL DEFAULT '',     -- the trace the change happened in: the delivery logs under it
    created_at BIGINT NOT NULL,
    delivered_at BIGINT,
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_outbox_pending ON outbox(delivered_at, seq);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tool TEXT,
    meta TEXT,
    created_at TEXT NOT NULL,
    -- Copied out of meta for the stats, which would otherwise parse every message's JSON (see stats_from_meta).
    latency_ms INTEGER,
    rewritten INTEGER NOT NULL DEFAULT 0,
    sufficient INTEGER
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, updated_at);
""" + VERSIONS_SQL + OUTBOX_SQL

PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    seq BIGSERIAL                  -- insertion order (SQLite's rowid)
);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tool TEXT,
    meta TEXT,
    created_at TEXT NOT NULL,
    latency_ms INTEGER,
    rewritten INTEGER NOT NULL DEFAULT 0,
    sufficient INTEGER,
    seq BIGSERIAL
);
CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id, created_at);
CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, updated_at);
""" + VERSIONS_SQL + to_pg_schema(OUTBOX_SQL)

# Both dialects return these only (Postgres' `seq` stays inside).
CONV_COLS = "id, user_id, title, created_at, updated_at"
MSG_COLS = "id, conversation_id, role, content, tool, meta, created_at, latency_ms, rewritten, sufficient"

TITLE_MAX = 60
EVENT_CONVERSATION_DELETED = "conversation.deleted"
VERSION_KINDS = ("edit", "regenerate")


class NotFound(Exception):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def stats_from_meta(meta: dict) -> dict:
    """latency_ms; rewritten (0/1: the question was reworded to search); sufficient (None if the answer wasn't
    evaluated, else 0/1)."""
    evaluation = meta.get("evaluation")
    return {
        "latency_ms": meta.get("latency_ms") or None,
        "rewritten": 1 if meta.get("rewritten_queries") else 0,
        "sufficient": None if not evaluation else int(bool(evaluation.get("sufficient"))),
    }


def open_db(path=None, **options) -> ServiceDB:
    return ServiceDB("conversation", SCHEMA, path, pg_schema=PG_SCHEMA, **options)


def _row(cur) -> dict | None:
    row = cur.fetchone()
    return dict(row) if row else None


def create_conversation(db: ServiceDB, user_id: str, title: str) -> dict:
    now = _now()
    conv = {"id": uuid.uuid4().hex, "user_id": user_id, "title": (title.strip()[:TITLE_MAX] or "New chat"),
            "created_at": now, "updated_at": now}
    with db.tx() as c:
        c.execute("INSERT INTO conversations (id, user_id, title, created_at, updated_at) "
                  "VALUES (:id, :user_id, :title, :created_at, :updated_at)", conv)
    return conv


def get_conversation(db: ServiceDB, user_id: str, conv_id: str) -> dict:
    with db.tx() as c:
        conv = _row(c.execute(f"SELECT {CONV_COLS} FROM conversations WHERE id = ? AND user_id = ?", (conv_id, user_id)))
    if conv is None:
        raise NotFound(conv_id)
    return conv


def list_conversations(db: ServiceDB, user_id: str) -> list[dict]:
    with db.tx() as c:
        return [dict(r) for r in c.execute(
            f"SELECT {CONV_COLS} FROM conversations WHERE user_id = ? "
            f"ORDER BY updated_at DESC, {db.rowid} DESC", (user_id,))]


def rename_conversation(db: ServiceDB, user_id: str, conv_id: str, title: str) -> dict:
    """Title only: updated_at is left alone, so a renamed chat keeps its place in the list."""
    with db.tx() as c:
        c.execute("UPDATE conversations SET title = ? WHERE id = ? AND user_id = ?",
                  (title.strip()[:TITLE_MAX], conv_id, user_id))
        conv = _row(c.execute(f"SELECT {CONV_COLS} FROM conversations WHERE id = ? AND user_id = ?",
                              (conv_id, user_id)))
    if conv is None:
        raise NotFound(conv_id)
    return conv


def _now_ms() -> int:
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def _emit(c, event_type: str, user_id: str, conv_id: str) -> None:
    """Record an event in the caller's transaction (the outbox)."""
    rid = get_request_id()
    c.execute("INSERT INTO outbox (id, type, user_id, conversation_id, request_id, created_at) VALUES (?, ?, ?, ?, ?, ?)",
              (uuid.uuid4().hex, event_type, user_id, conv_id, "" if rid == "-" else rid, _now_ms()))


def delete_conversation(db: ServiceDB, user_id: str, conv_id: str) -> int:
    """Returns how many messages went with it. The "conversation.deleted" event is recorded in the same transaction."""
    with db.tx() as c:
        gone = c.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = ? AND EXISTS "
                         "(SELECT 1 FROM conversations WHERE id = ? AND user_id = ?)",
                         (conv_id, conv_id, user_id)).fetchone()[0]
        if c.execute("DELETE FROM conversations WHERE id = ? AND user_id = ?", (conv_id, user_id)).rowcount == 0:
            raise NotFound(conv_id)
        _emit(c, EVENT_CONVERSATION_DELETED, user_id, conv_id)
    return gone


# ----------------------------------------------------------------------------------------------------------- outbox
def pending_events(db: ServiceDB, limit: int = 50) -> list[dict]:
    """Events not yet delivered to every subscriber, oldest first."""
    with db.tx() as c:
        return [dict(r) for r in c.execute(
            "SELECT id, type, user_id, conversation_id, request_id, created_at, attempts FROM outbox "
            "WHERE delivered_at IS NULL ORDER BY seq LIMIT ?", (limit,))]


def mark_delivered(db: ServiceDB, event_id: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE outbox SET delivered_at = ?, attempts = attempts + 1 WHERE id = ?", (_now_ms(), event_id))


def mark_failed(db: ServiceDB, event_id: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE outbox SET attempts = attempts + 1 WHERE id = ?", (event_id,))


def prune_delivered(db: ServiceDB, older_than_ms: int) -> int:
    """Forget events delivered before the cutoff (a delivered row is only a record)."""
    with db.tx() as c:
        return c.execute("DELETE FROM outbox WHERE delivered_at IS NOT NULL AND delivered_at < ?",
                         (older_than_ms,)).rowcount


def add_message(db: ServiceDB, conv_id: str, role: str, content: str, tool: str | None, meta_json: str) -> dict:
    meta = json.loads(meta_json or "{}")   # invalid JSON is the caller's error (a ValueError)
    if not isinstance(meta, dict):
        raise ValueError("meta must be a JSON object")
    msg = {"id": uuid.uuid4().hex, "conversation_id": conv_id, "role": role, "content": content, "tool": tool,
           "meta": json.dumps(meta), "created_at": _now()}
    with db.tx() as c:
        if c.execute("SELECT 1 FROM conversations WHERE id = ?", (conv_id,)).fetchone() is None:
            raise NotFound(conv_id)
        c.execute(
            "INSERT INTO messages (id, conversation_id, role, content, tool, meta, created_at, latency_ms, rewritten, "
            "sufficient) VALUES (:id, :conversation_id, :role, :content, :tool, :meta, :created_at, :latency_ms, "
            ":rewritten, :sufficient)", {**msg, **stats_from_meta(meta)})
        c.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (msg["created_at"], conv_id))
        return dict(c.execute(f"SELECT {MSG_COLS} FROM messages WHERE id = ?", (msg["id"],)).fetchone())


def _with_versions(c, conv_id: str, rows: list[dict]) -> list[dict]:
    """The rows plus version_count, active_version, edited, regenerated (1, 1, False, False for a message that was
    never edited or regenerated). Both messages of an exchange get the same two numbers."""
    by_user: dict[str, dict] = {}
    by_reply: dict[str, str] = {}
    for v in c.execute("SELECT user_message_id, assistant_message_id, version_no, kind, user_content, active "
                       "FROM message_versions WHERE conversation_id = ? ORDER BY version_no", (conv_id,)):
        info = by_user.setdefault(v["user_message_id"], {"count": 0, "active": None, "first_text": v["user_content"]})
        info["count"] += 1
        if v["active"]:
            info["active"] = dict(v)
        if v["assistant_message_id"]:
            by_reply[v["assistant_message_id"]] = v["user_message_id"]
    out = []
    for r in rows:
        info = by_user.get(r["id"]) or by_user.get(by_reply.get(r["id"], ""))
        r = dict(r)
        if info is None or info["active"] is None:
            r.update(version_count=1, active_version=1, edited=False, regenerated=False)
        else:
            a = info["active"]
            r.update(version_count=info["count"], active_version=a["version_no"],
                     edited=r["role"] == "user" and (a["kind"] == "edit" or a["user_content"] != info["first_text"]),
                     regenerated=r["role"] == "assistant" and a["kind"] == "regenerate")
        out.append(r)
    return out


def list_messages(db: ServiceDB, conv_id: str, limit: int = 0) -> list[dict]:
    with db.tx() as c:
        if limit > 0:
            cur = c.execute(f"SELECT {MSG_COLS} FROM (SELECT {db.rowid} AS _r, * FROM messages WHERE conversation_id = ? "
                            f"ORDER BY created_at DESC, {db.rowid} DESC LIMIT ?) AS recent ORDER BY created_at, _r",
                            (conv_id, limit))
        else:
            cur = c.execute(f"SELECT {MSG_COLS} FROM messages WHERE conversation_id = ? ORDER BY created_at, {db.rowid}",
                            (conv_id,))
        return _with_versions(c, conv_id, [dict(r) for r in cur])


def list_tool_messages(db: ServiceDB, conv_id: str, tool: str) -> list[dict]:
    with db.tx() as c:
        return [dict(r) for r in c.execute(
            "SELECT id, meta, created_at FROM messages WHERE conversation_id = ? AND tool = ? "
            f"ORDER BY created_at, {db.rowid}", (conv_id, tool))]


def user_stats(db: ServiceDB, user_id: str) -> dict:
    with db.tx() as c:
        convs = c.execute("SELECT COUNT(*) FROM conversations WHERE user_id = ?", (user_id,)).fetchone()[0]
        a = c.execute(
            "SELECT COUNT(*) n, SUM(m.rewritten) rewritten, COUNT(m.sufficient) evaluated, "
            "COALESCE(SUM(m.sufficient), 0) sufficient, AVG(m.latency_ms) latency "
            "FROM messages m JOIN conversations c ON c.id = m.conversation_id "
            "WHERE c.user_id = ? AND m.role = 'assistant'", (user_id,)).fetchone()
        by_tool = {r["tool"]: r["n"] for r in c.execute(
            "SELECT COALESCE(m.tool, 'unknown') tool, COUNT(*) n FROM messages m "
            "JOIN conversations c ON c.id = m.conversation_id "
            "WHERE c.user_id = ? AND m.role = 'assistant' GROUP BY 1", (user_id,))}
    return {"conversations": convs, "queries": a["n"], "by_tool": by_tool, "queries_rewritten": a["rewritten"] or 0,
            "answers_evaluated": a["evaluated"], "answers_sufficient": a["sufficient"],
            "avg_latency_ms": int(a["latency"] or 0)}


def import_conversation(db: ServiceDB, conv: dict, messages: list[dict]) -> tuple[bool, int]:
    """Copy a conversation and its messages as they are (ids, timestamps); rows already there are left alone, so a
    second run copies nothing. Returns (conversation created, messages created)."""
    with db.tx() as c:
        created = c.execute("INSERT INTO conversations (id, user_id, title, created_at, updated_at) "
                            "VALUES (:id, :user_id, :title, :created_at, :updated_at) ON CONFLICT DO NOTHING",
                            conv).rowcount
        n = 0
        for m in messages:
            n += c.execute(
                "INSERT INTO messages (id, conversation_id, role, content, tool, meta, created_at, "
                "latency_ms, rewritten, sufficient) VALUES (:id, :conversation_id, :role, :content, :tool, :meta, "
                ":created_at, :latency_ms, :rewritten, :sufficient) ON CONFLICT DO NOTHING", m).rowcount
    return bool(created), n


# ---------------------------------------------------------------- versions of an exchange
def _message(c, msg_id: str) -> dict | None:
    return _row(c.execute(f"SELECT {MSG_COLS} FROM messages WHERE id = ?", (msg_id,)))


def _exchange(c, db: ServiceDB, user_id: str, conv_id: str, uid: str) -> tuple[dict, dict | None]:
    """(the user message, the assistant message right after it or None). NotFound when the conversation isn't the
    user's or has no such message; ValueError when the message isn't a user message."""
    if c.execute("SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", (conv_id, user_id)).fetchone() is None:
        raise NotFound(conv_id)
    order = [(r["id"], r["role"]) for r in c.execute(
        f"SELECT id, role FROM messages WHERE conversation_id = ? ORDER BY created_at, {db.rowid}", (conv_id,))]
    at = next((i for i, (mid, _) in enumerate(order) if mid == uid), None)
    if at is None:
        raise NotFound(uid)
    if order[at][1] != "user":
        raise ValueError("not a user message")
    reply = order[at + 1][0] if at + 1 < len(order) and order[at + 1][1] == "assistant" else None
    return _message(c, uid), (_message(c, reply) if reply else None)


def _insert_version(c, u: dict, no: int, kind: str, user_content: str, reply_id: str | None, reply: dict | None,
                    active: int, now: str) -> None:
    c.execute(
        "INSERT INTO message_versions (id, conversation_id, user_message_id, version_no, kind, user_content, "
        "assistant_message_id, assistant_content, assistant_tool, assistant_meta, active, created_at) VALUES "
        "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uuid.uuid4().hex, u["conversation_id"], u["id"], no, kind, user_content, reply_id,
         reply["content"] if reply else None, reply["tool"] if reply else None, reply["meta"] if reply else None,
         active, now))


def _put_reply(c, reply: dict | None, reply_id: str, u: dict, content: str, tool: str | None, meta_json: str) -> None:
    """Make the exchange's reply row hold this content: update it, or (re)create it right after the user message."""
    stats = stats_from_meta(json.loads(meta_json or "{}"))
    if reply is not None:
        c.execute("UPDATE messages SET content = ?, tool = ?, meta = ?, latency_ms = ?, rewritten = ?, sufficient = ? "
                  "WHERE id = ?", (content, tool, meta_json, stats["latency_ms"], stats["rewritten"],
                                   stats["sufficient"], reply["id"]))
    else:   # same timestamp as the question: it sorts after it (later insert) and before everything that came later
        c.execute(
            "INSERT INTO messages (id, conversation_id, role, content, tool, meta, created_at, latency_ms, rewritten, "
            "sufficient) VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, ?, ?)",
            (reply_id, u["conversation_id"], content, tool, meta_json, u["created_at"], stats["latency_ms"],
             stats["rewritten"], stats["sufficient"]))


def _exchange_now(c, db: ServiceDB, user_id: str, conv_id: str, uid: str) -> tuple[dict, dict | None]:
    """The exchange as it is now, both messages with their version info (the reply None when there is none)."""
    u, reply = _exchange(c, db, user_id, conv_id, uid)
    rows = _with_versions(c, conv_id, [u] + ([reply] if reply else []))
    return rows[0], (rows[1] if reply else None)


def commit_version(db: ServiceDB, user_id: str, conv_id: str, uid: str, kind: str, user_content: str,
                   assistant_content: str, tool: str | None, meta_json: str, assistant_id: str = "") -> tuple[dict, dict]:
    """Save a new version of the exchange of user message `uid` and make it the active one: the two message rows now
    hold it. The exchange as it was is kept as version 1 the first time. Returns (user message, assistant message)."""
    if kind not in VERSION_KINDS:
        raise ValueError(f"kind must be one of {', '.join(VERSION_KINDS)}")
    if kind == "edit" and not user_content.strip():
        raise ValueError("an edited message can't be empty")
    meta = json.loads(meta_json or "{}")
    if not isinstance(meta, dict):
        raise ValueError("meta must be a JSON object")
    meta_json = json.dumps(meta)
    now = _now()
    with db.tx() as c:
        u, reply = _exchange(c, db, user_id, conv_id, uid)
        reply_id = reply["id"] if reply else (assistant_id or uuid.uuid4().hex)
        if c.execute("SELECT 1 FROM message_versions WHERE user_message_id = ?", (uid,)).fetchone() is None:
            _insert_version(c, u, 1, "original", u["content"], reply["id"] if reply else None, reply, 1, now)
        no = c.execute("SELECT MAX(version_no) FROM message_versions WHERE user_message_id = ?", (uid,)).fetchone()[0] + 1
        text = user_content if kind == "edit" else u["content"]
        c.execute("UPDATE message_versions SET active = 0 WHERE user_message_id = ?", (uid,))
        _insert_version(c, u, no, kind, text, reply_id,
                        {"content": assistant_content, "tool": tool, "meta": meta_json}, 1, now)
        c.execute("UPDATE messages SET content = ? WHERE id = ?", (text, uid))
        _put_reply(c, reply, reply_id, u, assistant_content, tool, meta_json)
        c.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conv_id))
        return _exchange_now(c, db, user_id, conv_id, uid)


def set_version(db: ServiceDB, user_id: str, conv_id: str, uid: str, version: int) -> tuple[dict, dict | None]:
    """Make version `version` (1-based) of the exchange the active one by copying it into the two message rows.
    Returns (user message, assistant message, None when that version had no reply)."""
    with db.tx() as c:
        u, reply = _exchange(c, db, user_id, conv_id, uid)
        v = _row(c.execute("SELECT * FROM message_versions WHERE user_message_id = ? AND version_no = ?", (uid, version)))
        if v is None:
            never_edited = c.execute("SELECT 1 FROM message_versions WHERE user_message_id = ?", (uid,)).fetchone() is None
            if version == 1 and never_edited:
                return _exchange_now(c, db, user_id, conv_id, uid)   # version 1 is what is there
            raise ValueError(f"no version {version}")
        c.execute("UPDATE message_versions SET active = CASE WHEN version_no = ? THEN 1 ELSE 0 END "
                  "WHERE user_message_id = ?", (version, uid))
        c.execute("UPDATE messages SET content = ? WHERE id = ?", (v["user_content"], uid))
        if v["assistant_content"] is None:   # that version had no reply (its turn failed): the reply row goes
            if reply is not None:
                c.execute("DELETE FROM messages WHERE id = ?", (reply["id"],))
        else:
            _put_reply(c, reply, v["assistant_message_id"], u, v["assistant_content"], v["assistant_tool"],
                       v["assistant_meta"] or "{}")
        return _exchange_now(c, db, user_id, conv_id, uid)
