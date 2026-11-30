from contextlib import contextmanager
import logging
import re
import time
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from backend import chat_limits, usage_limits
from backend.api.dependencies import get_current_user
from backend.config.settings import settings
from backend.config.usage import UsageTracker, record as record_usage
from backend.graph.workflow import run_agent, stream_agent
from backend.memory.store import (
    save_memory,
    search_memories,
)
from backend.library import activity, agent, catalog
from backend.models import conversations as convs
from backend.models import database as db
from backend.models.schemas import (
    ChatRequest,
    ChatResponse,
    ConversationOut,
    ConversationRename,
    MessageOut,
)
from backend.memory.batching import MemoryBatcher
from backend.realtime.hub import hub
from services.common.log import in_context
from backend.tools.memory import extract_and_save_batch, summarize_exchange

log = logging.getLogger(__name__)

router = APIRouter(tags=["Chat"])

EPISODE_LIMIT = 3          # past-conversation memories added to each request
EPISODE_MAX_CHARS = 800    # characters kept from each (summaries are shorter; older episodes may not be)
EPISODE_RAW_MAX_CHARS = 400  # exchanges up to this long (question + answer) are saved as they are, not summarised

# Memory work (fact extraction, episode summary) runs after the reply is sent, one job at a time, so it
# adds no wait for the user and two quick messages can't update the same memory keys at once.
_memory_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="memory")
# Storing an episode can wait up to VOYAGE_SAVE_MAX_WAIT for a Voyage request slot (config/voyage.py), so it has its
# own worker: waiting on _memory_worker would hold up fact extraction, which the user's next message may wait for.
_episode_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="episodes")
MEMORY_FLUSH_WAIT_SECONDS = 30  # longest a new conversation waits for the user's pending facts to be saved


def _extract_batch(user_id: str, turns: list[dict]) -> None:
    """Runs on the memory worker. Batched extraction happens after the messages' own usage lines were logged,
    so its tokens get a line of their own."""
    tracker = UsageTracker()
    extract_and_save_batch(user_id, turns, callbacks=[tracker])
    if tracker.summary()["total"]["input"]:
        record_usage(tracker, tool="memory_batch", intent="memory", message=f"{len(turns)} message(s)",
                     batched_messages=len(turns))


_memory_batcher = MemoryBatcher(
    _extract_batch,
    idle_seconds=settings.memory_batch_idle_seconds,
    max_pending=settings.memory_batch_max,
    # The answer writer sees the last history_turns messages; flush before a waiting fact leaves that window
    # (one exchange early, since memory work runs after the reply).
    max_age=max(1, settings.history_turns // 2 - 1),
    schedule=lambda flush, user_id: _memory_worker.submit(in_context(flush), user_id),
)

# user_id -> conversation ids whose memory work is still queued or running on the worker
_queued_memory: dict[str, list[str]] = {}
_queued_lock = threading.Lock()


def _wait_for_memory(user_id: str, conversation_id: str) -> None:
    """Before a request in another conversation reads the user's memories, save the facts still waiting from
    the previous one. Within one conversation the history covers them, so nothing waits there."""
    with _queued_lock:
        queued_elsewhere = any(c != conversation_id for c in _queued_memory.get(user_id, []))
    if not (queued_elsewhere or _memory_batcher.has_pending(user_id, other_than_conversation=conversation_id)):
        return
    try:
        # FIFO worker: the queued memory jobs run first, then the flush.
        _memory_worker.submit(_memory_batcher.flush_user, user_id).result(timeout=MEMORY_FLUSH_WAIT_SECONDS)
    except Exception:
        log.exception("Waiting for pending memory extraction failed")


def flush_pending_memory(timeout: float = 60) -> None:
    """On shutdown: extract every user's pending messages."""
    try:
        _memory_worker.submit(_memory_batcher.flush_all).result(timeout=timeout)
    except Exception:
        log.exception("Flushing pending memory on shutdown failed")


# ----------------------------------------------------------------
# Helpers

def _prepare(
    req: ChatRequest,
    user: dict,
) -> tuple[dict, list[dict], list[dict], list[str], dict]:
    if req.conversation_id:
        conv = db.get_conversation(user["id"], req.conversation_id)
        if not conv:
            raise HTTPException(
                status_code=404,
                detail="Conversation not found",
            )
    else:
        conv = db.create_conversation(user["id"], req.message)

    recent = db.list_messages(conv["id"], limit=settings.history_turns)
    history, memories, doc_names, context = _context_for(user, conv["id"], req.message, recent)
    db.add_message(conv["id"], "user", req.message)
    return conv, history, memories, doc_names, context


def _context_for(user: dict, conv_id: str, message: str, recent: list[dict]) -> tuple[list[dict], list[dict], list[str], dict]:
    """What the agent gets with `message`: the history (`recent`: the messages before it), the user's memories (facts
    and relevant past conversations), their document titles and the routing context."""
    history = [{"role": m["role"], "content": m["content"]} for m in recent]
    last_answer = next((m for m in reversed(recent) if m["role"] == "assistant"), None)
    context = {
        "conversation_id": conv_id,
        # the document agent waits for an answer to its question: the router is skipped
        "agent_pending": bool(last_answer) and last_answer.get("tool") == "manage_documents"
                         and agent.has_open_question(conv_id),
        # "rename that one": the documents the previous answer was based on
        "cited_doc_ids": [src["doc_id"] for src in (last_answer or {}).get("meta", {}).get("sources", [])
                          if src.get("doc_id")],
        # what the document agent's previous answer changed: "regenerate it", "udno" continue that work
        "agent_changed": _changes_in(last_answer),
        # a draft another part of the chat wrote, which the document agent never saw ("yup use that")
        "other_answer": last_answer["content"] if last_answer and last_answer.get("tool") != "manage_documents"
                        else None,
    }

    # Exact facts and preferences from SQLite.
    _wait_for_memory(user["id"], conv_id)
    memories = db.list_memories(user["id"])

    # Relevant past conversations from semantic memory.
    try:
        # Each episode is up to ~4,000 characters and goes into several prompts (router, knowledge gate,
        # answer), so only the closest few are used, shortened.
        semantic_memories = search_memories(
            user["id"],
            message,
            limit=EPISODE_LIMIT,
        )

        for memory in semantic_memories:
            score = float(memory.get("score", 0.0))

            if score < 0.45:
                continue

            text = memory["text"]
            if len(text) > EPISODE_MAX_CHARS:
                text = text[:EPISODE_MAX_CHARS].rstrip() + " …"

            memories.append({
                "memory_key": (
                    f"past_conversation_{memory.get('kind', 'episodic')}"
                ),
                "memory_value": text,
                "memory_source": "semantic",
                "memory_score": score,
                "conversation_id": memory.get("conversation_id"),
            })

    except Exception:
        log.exception("Semantic memory retrieval failed")

    doc_names = catalog.indexed_titles(user["id"])
    return history, memories, doc_names, context


def _persist(
    conv: dict,
    state: dict,
    started: float,
    user_id: str,
    user_message: str,
    history: list[dict],
    tracker: UsageTracker,
    memory_count: int,
    turn_id: str | None = None,
    exchange: dict | None = None,
) -> dict:
    """Save the answer and queue the memory work. `exchange` (an edit or regenerate run): {user_message_id,
    assistant_message_id, kind} - the answer becomes a new version of that exchange instead of a new message."""
    latency_ms = int((time.perf_counter() - started) * 1000)

    meta = {
        "intent": state.get("intent"),
        "sources": state.get("sources", []),
        "notices": state.get("notices", []),
        "rewritten_queries": state.get("rewritten_queries", []),
        "evaluation": state.get("evaluation"),
        "trace": state.get("trace", []),
        "actions": state.get("actions", []),   # document changes: Preview / Undo buttons, also after a reload
        "latency_ms": latency_ms,
        "usage": tracker.summary(),  # the answer's tokens; memory extraction runs after this is saved
    }
    if turn_id:   # lets a tab whose socket dropped find this answer among the saved messages
        meta["turn_id"] = turn_id

    replaces = None
    if exchange:
        user_msg, msg = convs.commit_version(
            user_id, conv["id"], exchange["user_message_id"], exchange["kind"],
            user_message if exchange["kind"] == "edit" else "", state.get("answer", ""), state.get("tool"), meta,
            exchange["assistant_message_id"])
        replaces = {"user_message_id": user_msg["id"], "assistant_message_id": msg["id"],
                    "version": msg["active_version"]}
    else:
        msg = db.add_message(
            conv["id"],
            "assistant",
            state.get("answer", ""),
            tool=state.get("tool"),
            meta=meta,
        )

    usage_context = dict(
        conversation_id=conv["id"],
        tool=state.get("tool"),
        intent=state.get("intent"),
        # Routing, so misroutes can be found and costed: what the router chose and the path taken.
        message=user_message[:200],
        source_preference=state.get("source_preference"),
        route_reason=state.get("route_reason"),
        path=[step.get("node") for step in state.get("trace", [])],
        message_chars=len(user_message),
        history_messages=len(history),
        memories=memory_count,
        latency_ms=latency_ms,
    )
    with _queued_lock:
        _queued_memory.setdefault(user_id, []).append(conv["id"])
    # A regenerated reply has the same question as before: its facts were queued then, only the new episode is saved.
    # (An edit or regenerate leaves the old version's episode in memory: it stays a past conversation.)
    extract = not (exchange and exchange["kind"] == "regenerate")
    _memory_worker.submit(in_context(_remember), user_id, conv["id"], user_message, history, dict(state), tracker,
                          usage_context, extract)

    out = {
        "conversation_id": conv["id"],
        "message_id": msg["id"],
        "answer": state.get("answer", ""),
        "tool": state.get("tool", "direct"),
        **meta,
    }
    if replaces:
        out["replaces"] = replaces
        out["user_content"] = user_msg["content"]   # the user message as it reads in this version
    return out


def _remember(user_id: str, conv_id: str, user_message: str, history: list[dict], state: dict,
              tracker: UsageTracker, usage_context: dict, extract: bool = True) -> None:
    """Background: queue the message for batched fact extraction, save the exchange as an episode, then log
    the request's tokens. Failures are logged; the answer has already been saved and sent."""
    try:
        _remember_exchange(user_id, conv_id, user_message, history, state, tracker, usage_context, extract)
    finally:
        with _queued_lock:
            queued = _queued_memory.get(user_id, [])
            if conv_id in queued:
                queued.remove(conv_id)
            if not queued:
                _queued_memory.pop(user_id, None)


def _remember_exchange(user_id: str, conv_id: str, user_message: str, history: list[dict], state: dict,
                       tracker: UsageTracker, usage_context: dict, extract: bool = True) -> None:
    try:
        # Facts are extracted in batches (see _memory_batcher); this only queues the message.
        if extract:
            _memory_batcher.add(user_id, conv_id, user_message, history)
    except Exception:
        log.exception("Queueing the message for memory extraction failed")

    answer = (state.get("answer") or "").strip()
    question = (state.get("standalone_query") or user_message).strip()
    if (
        answer
        and len(question) >= 20
        and state.get("tool") not in ("greeting", "no_results", "manage_documents")
        and state.get("intent") != "error"
    ):
        try:
            raw = f"User asked: {question[:500]}\nAssistant answered: {answer[:800]}"
            # A short exchange stored as it is is about the size of its summary, so the memory call is skipped
            # (measured 2026-11-14: 116 of 281 stored exchanges were this short).
            short = len(question) + len(answer) <= EPISODE_RAW_MAX_CHARS
            summary = None if short else summarize_exchange(question, answer, callbacks=[tracker])
            episode = summary or raw
            _episode_worker.submit(in_context(_save_episode), user_id, episode, conv_id)
        except Exception:
            log.exception("Semantic memory persistence failed")

    record_usage(tracker, **usage_context)


def _save_episode(user_id: str, episode: str, conv_id: str) -> None:
    try:
        save_memory(user_id, episode, kind="episodic", conversation_id=conv_id)
    except Exception:
        log.exception("Saving the conversation episode failed")


def _error_state(e: Exception) -> dict:
    log.exception("Agent failed")
    text = str(e)

    if "rate_limit_exceeded" in text or "Rate limit reached" in text:
        match = re.search(r"try again in ([\dhms.]+)", text)

        wait = (
            re.sub(r"\.\d+", "", match.group(1)).rstrip(".")
            if match
            else None
        )

        daily = "per day" in text
        model = re.search(r"for model `([^`]+)`", text)

        which = (
            " (the main model and its lighter backup are both out)"
            if model and model.group(1) == settings.fast_llm_model
            else f" for `{model.group(1)}`"
            if model
            else ""
        )

        answer = (
            "The AI service's free usage limit has been reached"
            + (" for today" if daily else " for the moment")
            + which
            + ", so I can't answer right now. "
            + (
                ("Capacity frees up gradually; " if daily else "Please ")
                + f"try again in about {wait}."
                if wait
                else "Please try again shortly."
            )
        )

        return {
            "answer": answer,
            "tool": "no_results",
            "intent": "error",
            "trace": [{
                "node": "error",
                "detail": f"Groq rate limit reached{which}.",
                "data": {},
            }],
        }

    return {
        "answer": (
            "Sorry — something went wrong while processing your request. "
            "Please try again."
        ),
        "tool": "direct",
        "intent": "error",
        "trace": [{
            "node": "error",
            "detail": str(e)[:300],
            "data": {},
        }],
    }


# ----------------------------------------------------------------
# Chat

_conversation_locks: dict[str, threading.Lock] = {}
_conversation_locks_guard = threading.Lock()


def _conversation_lock(conv_id: str | None) -> threading.Lock:
    """One message at a time per conversation, on every route: two quick messages must not race on its
    history or on the document agent's session. A new conversation has no id yet and needs none."""
    if not conv_id:
        return threading.Lock()
    with _conversation_locks_guard:
        return _conversation_locks.setdefault(conv_id, threading.Lock())

BUSY_WAIT_SECONDS = 2.0   # a second message waits this long for the first, then gets a 409


def _take(lock: threading.Lock, wait: float | None = None) -> None:
    """Claim the conversation (synchronously, before any 202): a chat message waits BUSY_WAIT_SECONDS for the run
    before it, an edit / regenerate / version flip (wait=0) is refused at once."""
    if not lock.acquire(timeout=BUSY_WAIT_SECONDS if wait is None else wait):
        raise HTTPException(status_code=409, detail="Still working on your previous message in this chat.")


def _changes_in(answer: dict | None) -> list[str]:
    """What a document agent's answer changed, in words ('edited "CV"'); empty for any other answer."""
    if not answer or answer.get("tool") != "manage_documents":
        return []
    words = {"edit": "edited", "rename": "renamed", "undo": "undid an edit to", "redo": "redid an edit to"}
    out = []
    for a in (answer.get("meta") or {}).get("actions") or []:
        title = a.get("new_title") or a.get("title")
        if a.get("type") in words and title:
            out.append(f'{words[a["type"]]} "{title}"')
    return out


def _allow(user_id: str) -> float:
    """One message from the account's allowance (backend/chat_limits.py), before anything starts: 429 when over it."""
    if usage_limits.is_unlimited(user_id):
        return -1.0     # an admin account: not limited, not counted (refunding this token is a no-op)
    try:
        return chat_limits.allowance.reserve(user_id)
    except chat_limits.ChatLimited as e:
        raise HTTPException(status_code=429, detail=e.message(), headers={"Retry-After": str(e.retry_after)}) from None


@contextmanager
def _turn(conv_id: str | None, user_id: str):
    token = _allow(user_id)
    lock = _conversation_lock(conv_id)
    try:
        _take(lock)
    except BaseException:
        chat_limits.allowance.refund(user_id, token)   # another message is still running here: this one didn't start
        raise
    try:
        yield token
    finally:
        lock.release()


@router.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, user: dict = Depends(get_current_user)):
    with _turn(req.conversation_id, user["id"]) as token:
        try:
            conv, history, memories, doc_names, context = _prepare(req, user)
        except BaseException:
            chat_limits.allowance.refund(user["id"], token)   # refused before a run started
            raise
        started = time.perf_counter()
        tracker = UsageTracker()

        try:
            state = run_agent(
                req.message,
                user,
                history,
                memories,
                doc_names,
                callbacks=[tracker],
                context=context,
            )
        except Exception as e:
            state = _error_state(e)

        return _persist(conv, state, started, user["id"], req.message, history, tracker, len(memories))


TURN_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
MAX_MESSAGE_CHARS = 4000   # as ChatRequest.message


@router.post("/chat/stream", status_code=202)
def chat_stream(req: ChatRequest, user: dict = Depends(get_current_user)):
    """Start an answer and return at once: 202 {conversation_id, title, turn_id}. The answer's events (meta, status,
    step, draft, final, error) are pushed to the account's WebSocket (backend/api/routes/ws.py), each tagged with
    the conversation and the turn_id (the browser's own, else one made here). A tab that wasn't connected, or
    dropped, gets them replayed when it reconnects; the saved answer is also in the conversation's messages."""
    turn_id = req.turn_id or uuid.uuid4().hex
    if not TURN_ID.fullmatch(turn_id):
        raise HTTPException(status_code=422, detail="turn_id must be 8-64 letters, digits, - or _.")
    token = _allow(user["id"])   # before anything starts and before the chat's lock
    lock = _conversation_lock(req.conversation_id)
    try:
        _take(lock)   # released by the worker thread when the answer is saved
    except BaseException:
        chat_limits.allowance.refund(user["id"], token)
        raise
    try:
        conv, history, memories, doc_names, context = _prepare(req, user)
    except BaseException:
        lock.release()
        chat_limits.allowance.refund(user["id"], token)
        raise
    _launch(user, conv, req.message, history, memories, doc_names, context, turn_id, lock)
    return {"conversation_id": conv["id"], "title": conv["title"], "turn_id": turn_id}


def _launch(user: dict, conv: dict, message: str, history: list[dict], memories: list[dict], doc_names: list[str],
            context: dict, turn_id: str, lock: threading.Lock, exchange: dict | None = None) -> None:
    """Run the agent on `message` in its own thread, pushing its events and saving the answer; the thread releases
    `lock` when done. `exchange` (an edit or regenerate): see _persist; its events carry "replaces"."""
    started = time.perf_counter()
    tracker = UsageTracker()
    tag = {"conversation_id": conv["id"], "turn_id": turn_id}
    replaces = ({"user_message_id": exchange["user_message_id"], "assistant_message_id": exchange["assistant_message_id"],
                 "version": exchange["version"]} if exchange else None)

    def push(type_: str, data: dict) -> None:
        hub.publish(user["id"], "chat", type_, {**data, **tag})

    # The agent runs in its own thread and always finishes and saves its answer, whoever is listening: a closed tab
    # loses the live view, not the answer (it is in the conversation when the chat is opened again).
    def produce():
        final = None
        try:
            push("meta", {"title": conv["title"], **({"replaces": replaces} if replaces else {})})
            for kind, payload in stream_agent(
                message,
                user,
                history,
                memories,
                doc_names,
                callbacks=[tracker],
                context=context,
            ):
                if kind == "final":
                    final = payload
                else:
                    push(kind, payload)

        except Exception as e:
            final = _error_state(e)
            push("error", {"message": str(e)[:300]})
            push("step", final["trace"][0])

        if final is None:
            final = {
                "answer": (
                    "Sorry — the agent finished without returning a result. "
                    "Please try again."
                ),
                "tool": "no_results",
                "intent": "error",
                "trace": [{
                    "node": "error",
                    "detail": "Stream ended without a final state.",
                    "data": {},
                }],
            }

        try:
            push("final", _persist(
                conv,
                final,
                started,
                user["id"],
                message,
                history,
                tracker,
                len(memories),
                turn_id,
                **({"exchange": exchange} if exchange else {}),
            ))
        except Exception as e:
            log.exception("Saving the answer failed")
            push("error", {"message": f"Couldn't save the answer: {str(e)[:200]}", "fatal": True})
        finally:
            lock.release()

    threading.Thread(target=in_context(produce), name=f"chat-{conv['id'][:8]}", daemon=True).start()


# ----------------------------------------------------------------
# Edit a message / regenerate a reply / flip between versions

class EditBody(BaseModel):
    message: str
    turn_id: str | None = None


class RegenerateBody(BaseModel):
    turn_id: str | None = None


class VersionBody(BaseModel):
    version: int


class ExchangeOut(BaseModel):
    user_message: MessageOut
    assistant_message: MessageOut | None = None


def _start_exchange(conv_id: str, uid: str, user: dict, turn_id: str | None, new_text: str | None) -> dict:
    """Edit (new_text) or regenerate (None) the exchange of user message `uid`: only that exchange gets a new version,
    everything after it stays. The agent sees the conversation before the exchange and nothing later. 202 shape."""
    edit = new_text is not None
    if edit and not new_text.strip():
        raise HTTPException(status_code=400, detail="The message can't be empty.")
    if edit and len(new_text) > MAX_MESSAGE_CHARS:
        raise HTTPException(status_code=400, detail=f"The message is over {MAX_MESSAGE_CHARS} characters.")
    turn_id = turn_id or uuid.uuid4().hex
    if not TURN_ID.fullmatch(turn_id):
        raise HTTPException(status_code=422, detail="turn_id must be 8-64 letters, digits, - or _.")
    conv = db.get_conversation(user["id"], conv_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    token = _allow(user["id"])
    lock = _conversation_lock(conv_id)
    try:
        _take(lock, wait=0)
    except BaseException:
        chat_limits.allowance.refund(user["id"], token)
        raise
    try:
        msgs = db.list_messages(conv_id)
        at = next((i for i, m in enumerate(msgs) if m["id"] == uid), None)
        if at is None:
            raise HTTPException(status_code=404, detail="Message not found")
        target = msgs[at]
        if target["role"] != "user":
            raise HTTPException(status_code=400, detail="Only a message you sent can be edited or regenerated.")
        reply = msgs[at + 1] if at + 1 < len(msgs) and msgs[at + 1]["role"] == "assistant" else None
        if not edit and reply and not reply["regenerable"]:
            raise HTTPException(status_code=400, detail="This reply carried out a library action; edit the message "
                                                        "to give a new instruction instead.")
        message = new_text if edit else target["content"]
        before = msgs[:at]
        if settings.history_turns > 0:
            before = before[-settings.history_turns:]
        history, memories, doc_names, context = _context_for(user, conv_id, message, before)
    except BaseException:
        lock.release()
        chat_limits.allowance.refund(user["id"], token)
        raise
    exchange = {"user_message_id": uid, "assistant_message_id": reply["id"] if reply else uuid.uuid4().hex,
                "kind": "edit" if edit else "regenerate", "version": target["version_count"] + 1}
    _launch(user, conv, message, history, memories, doc_names, context, turn_id, lock, exchange)
    return {"conversation_id": conv_id, "turn_id": turn_id, "user_message_id": uid,
            "assistant_message_id": exchange["assistant_message_id"]}


@router.post("/conversations/{conv_id}/messages/{uid}/edit", status_code=202)
def edit_message(conv_id: str, uid: str, body: EditBody, user: dict = Depends(get_current_user)):
    """Replace the text of one of your messages and get a new reply to it: 202 like /chat/stream (events on the
    socket, carrying "replaces"). The old text and reply stay as the previous version."""
    return _start_exchange(conv_id, uid, user, body.turn_id, body.message)


@router.post("/conversations/{conv_id}/messages/{uid}/regenerate", status_code=202)
def regenerate_message(conv_id: str, uid: str, body: RegenerateBody = RegenerateBody(),
                       user: dict = Depends(get_current_user)):
    """Answer one of your messages again (`uid` is the user message): a new version of its reply."""
    return _start_exchange(conv_id, uid, user, body.turn_id, None)


@router.put("/conversations/{conv_id}/messages/{uid}/version", response_model=ExchangeOut)
def set_message_version(conv_id: str, uid: str, body: VersionBody, user: dict = Depends(get_current_user)):
    """Show another version (1-based) of an exchange; waits like a message does while an answer is being generated."""
    if not db.get_conversation(user["id"], conv_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    lock = _conversation_lock(conv_id)
    _take(lock, wait=0)
    try:
        user_msg, reply = convs.set_version(user["id"], conv_id, uid, body.version)
    except LookupError:
        raise HTTPException(status_code=404, detail="Message not found") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    finally:
        lock.release()
    return {"user_message": user_msg, "assistant_message": reply}


# ----------------------------------------------------------------
# Conversations

@router.get("/conversations", response_model=list[ConversationOut])
def conversations(user: dict = Depends(get_current_user)):
    return db.list_conversations(user["id"])


@router.get(
    "/conversations/{conv_id}/messages",
    response_model=list[MessageOut],
)
def conversation_messages(
    conv_id: str,
    user: dict = Depends(get_current_user),
):
    if not db.get_conversation(user["id"], conv_id):
        raise HTTPException(
            status_code=404,
            detail="Conversation not found",
        )

    return db.list_messages(conv_id)


@router.get("/conversations/{conv_id}/documents")
def conversation_documents(conv_id: str, user: dict = Depends(get_current_user)):
    """The documents this conversation renamed, edited or undid, newest first (the chat's side panel)."""
    if not db.get_conversation(user["id"], conv_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return activity.documents_changed_in(db.list_tool_messages(conv_id, "manage_documents"), user["id"],
                                         catalog.tasks_run_for(conv_id))


@router.get("/conversations/{conv_id}/pending")
def conversation_pending(conv_id: str, user: dict = Depends(get_current_user)):
    """How many tasks this conversation queued are still to run: the side panel looks again while any are."""
    if not db.get_conversation(user["id"], conv_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"tasks": catalog.pending_tasks_for(conv_id)}


@router.patch("/conversations/{conv_id}", response_model=ConversationOut)
def rename_conversation(
    conv_id: str,
    body: ConversationRename,
    user: dict = Depends(get_current_user),
):
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="Title can't be empty")
    if not db.get_conversation(user["id"], conv_id):
        raise HTTPException(status_code=404, detail="Conversation not found")
    db.rename_conversation(user["id"], conv_id, title)
    return db.get_conversation(user["id"], conv_id)


@router.delete("/conversations/{conv_id}", status_code=204)
def delete_conversation(
    conv_id: str,
    user: dict = Depends(get_current_user),
):
    if not db.get_conversation(user["id"], conv_id):
        raise HTTPException(
            status_code=404,
            detail="Conversation not found",
        )

    # Only the Conversation service is called: it records a "conversation.deleted" event in the same transaction, and
    # pushes it to the Memory service, which drops the conversation's episodes (services/conversation/outbox.py).
    db.delete_conversation(user["id"], conv_id)


@router.get("/stats")
def stats(user: dict = Depends(get_current_user)):
    return db.user_stats(user["id"])
