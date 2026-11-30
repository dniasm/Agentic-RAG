"""The Conversation service through its real gRPC server (in this process, its own database in a temporary folder),
the orchestrator's wrappers over it."""
import json
import logging
import time

import grpc
import pytest

from agentic_rag_proto import conversation_pb2 as pb
from agentic_rag_proto import conversation_pb2_grpc as pb_grpc
from services.common.inprocess import RunningService
from services.common.log import REQUEST_ID_HEADER, get_request_id, request_id_scope
from services.conversation import db as store
from services.conversation.server import build_service



@pytest.fixture
def db(make_db):
    return make_db(store, "conversation")


@pytest.fixture
def running(db):
    service = RunningService(lambda: build_service(db)).start()
    yield service
    service.stop()


@pytest.fixture
def stub(running):
    with grpc.insecure_channel(running.address) as channel:
        yield pb_grpc.ConversationServiceStub(channel)


def new_chat(stub, user="u1", title="what is bm25?"):
    return stub.CreateConversation(pb.CreateConversationRequest(user_id=user, title=title), timeout=5)


def say(stub, conv_id, role="user", content="hi", tool=None, meta=None):
    request = pb.AddMessageRequest(conversation_id=conv_id, role=role, content=content, meta_json=json.dumps(meta or {}))
    if tool is not None:
        request.tool = tool
    return stub.AddMessage(request, timeout=5)


def code_of(call, *args):
    with pytest.raises(grpc.RpcError) as e:
        call(*args, timeout=5)
    return e.value.code()


def test_create_get_list_and_the_title_rules(stub):
    a = new_chat(stub, title="  " + "x" * 80)
    assert a.title == "x" * 60 and a.user_id == "u1" and a.created_at == a.updated_at
    assert new_chat(stub, title="   ").title == "New chat"
    b = new_chat(stub, title="second")
    got = stub.GetConversation(pb.ConversationRef(user_id="u1", conversation_id=a.id), timeout=5)
    assert got == a
    ids = [c.id for c in stub.ListConversations(pb.ListConversationsRequest(user_id="u1"), timeout=5).conversations]
    assert ids[0] == b.id and set(ids) >= {a.id, b.id}
    say(stub, a.id)   # activity moves a chat to the top
    ids = [c.id for c in stub.ListConversations(pb.ListConversationsRequest(user_id="u1"), timeout=5).conversations]
    assert ids[0] == a.id


def test_rename_keeps_updated_at_and_trims(stub):
    a = new_chat(stub)
    renamed = stub.RenameConversation(
        pb.RenameConversationRequest(user_id="u1", conversation_id=a.id, title="  BM25 notes  "), timeout=5)
    assert renamed.title == "BM25 notes" and renamed.updated_at == a.updated_at


def test_another_users_conversation_is_not_found_everywhere(stub):
    mine = new_chat(stub, user="alice", title="private")
    ref = pb.ConversationRef(user_id="mallory", conversation_id=mine.id)
    assert code_of(stub.GetConversation, ref) == grpc.StatusCode.NOT_FOUND
    assert code_of(stub.RenameConversation, pb.RenameConversationRequest(
        user_id="mallory", conversation_id=mine.id, title="mine")) == grpc.StatusCode.NOT_FOUND
    assert code_of(stub.DeleteConversation, ref) == grpc.StatusCode.NOT_FOUND
    assert code_of(stub.GetConversation, pb.ConversationRef(user_id="alice", conversation_id="nope")) \
        == grpc.StatusCode.NOT_FOUND
    assert not stub.ListConversations(pb.ListConversationsRequest(user_id="mallory"), timeout=5).conversations
    still = stub.GetConversation(pb.ConversationRef(user_id="alice", conversation_id=mine.id), timeout=5)
    assert still.title == "private"
    assert stub.GetStats(pb.GetStatsRequest(user_id="mallory"), timeout=5).conversations == 0


def test_delete_takes_the_messages_with_it(stub, db):
    a = new_chat(stub)
    say(stub, a.id)
    stub.DeleteConversation(pb.ConversationRef(user_id="u1", conversation_id=a.id), timeout=5)
    assert code_of(stub.GetConversation, pb.ConversationRef(user_id="u1", conversation_id=a.id)) \
        == grpc.StatusCode.NOT_FOUND
    assert not stub.ListMessages(pb.ListMessagesRequest(conversation_id=a.id), timeout=5).messages
    assert code_of(stub.DeleteConversation, pb.ConversationRef(user_id="u1", conversation_id=a.id)) \
        == grpc.StatusCode.NOT_FOUND
    with db.tx() as con:
        assert con.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_meta_round_trips_and_stat_columns_are_filled(stub):
    a = new_chat(stub)
    meta = {"sources": [{"title": "Ünïcode ✓", "page": 3}], "latency_ms": 1200, "rewritten_queries": ["q2"],
            "evaluation": {"sufficient": True}, "nested": {"a": [1, 2, {"b": None}]}}
    sent = say(stub, a.id, "assistant", "answer", "rag", meta)
    assert json.loads(sent.meta_json) == meta
    assert (sent.latency_ms, sent.rewritten, sent.sufficient, sent.tool) == (1200, True, True, "rag")
    plain = say(stub, a.id, "user", "question")
    assert not plain.HasField("tool") and not plain.HasField("latency_ms") and not plain.HasField("sufficient")
    assert plain.meta_json == "{}"
    got = stub.ListMessages(pb.ListMessagesRequest(conversation_id=a.id), timeout=5).messages
    assert [m.content for m in got] == ["answer", "question"]
    assert json.loads(got[0].meta_json) == meta


def test_list_messages_limit_keeps_the_last_ones_oldest_first(stub):
    a = new_chat(stub)
    for i in range(5):
        say(stub, a.id, "user", f"m{i}")
    last = stub.ListMessages(pb.ListMessagesRequest(conversation_id=a.id, limit=3), timeout=5).messages
    assert [m.content for m in last] == ["m2", "m3", "m4"]
    assert len(stub.ListMessages(pb.ListMessagesRequest(conversation_id=a.id), timeout=5).messages) == 5


def test_list_tool_messages(stub):
    a = new_chat(stub)
    say(stub, a.id, "assistant", "x", "manage_documents", {"actions": [1]})
    say(stub, a.id, "assistant", "y", "rag", {})
    say(stub, a.id, "assistant", "z", "manage_documents", {"actions": [2]})
    got = stub.ListToolMessages(pb.ListToolMessagesRequest(conversation_id=a.id, tool="manage_documents"),
                                timeout=5).messages
    assert [json.loads(m.meta_json) for m in got] == [{"actions": [1]}, {"actions": [2]}]


def test_bad_input_and_missing_conversation(stub):
    a = new_chat(stub)
    assert code_of(stub.AddMessage, pb.AddMessageRequest(
        conversation_id="ghost", role="user", content="x")) == grpc.StatusCode.NOT_FOUND
    assert code_of(stub.AddMessage, pb.AddMessageRequest(
        conversation_id=a.id, role="user", content="x", meta_json="not json")) == grpc.StatusCode.INVALID_ARGUMENT
    assert code_of(stub.AddMessage, pb.AddMessageRequest(
        conversation_id=a.id, role="user", content="x", meta_json="[1]")) == grpc.StatusCode.INVALID_ARGUMENT


def test_stats_count_only_the_users_answers(stub):
    a, other = new_chat(stub, user="s1"), new_chat(stub, user="s2")
    say(stub, a.id, "user", "q")
    say(stub, a.id, "assistant", "a1", "rag", {"latency_ms": 1000, "rewritten_queries": ["q"], "evaluation": {"sufficient": True}})
    say(stub, a.id, "assistant", "a2", "rag", {"latency_ms": 3000, "evaluation": {"sufficient": False}})
    say(stub, a.id, "assistant", "a3", None, {})
    say(stub, other.id, "assistant", "b", "rag", {"latency_ms": 9})
    s = stub.GetStats(pb.GetStatsRequest(user_id="s1"), timeout=5)
    assert (s.conversations, s.queries, dict(s.by_tool), s.queries_rewritten, s.answers_evaluated,
            s.answers_sufficient, s.avg_latency_ms) == (1, 3, {"rag": 2, "unknown": 1}, 1, 2, 1, 2000)


def test_the_request_id_reaches_the_services_log_lines(stub):
    seen = []

    class Capture(logging.Handler):
        def emit(self, record):   # runs in the logging call's own context: the id the service had at that moment
            seen.append((record.name, record.getMessage(), get_request_id()))

    handler, root = Capture(level=logging.DEBUG), logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        stub.CreateConversation(pb.CreateConversationRequest(user_id="u1", title="traced"), timeout=5,
                                metadata=((REQUEST_ID_HEADER, "trace-abc123"),))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not any("CreateConversation ->" in m for _, m, _ in seen):
            time.sleep(0.05)
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    lines = {m.split()[0].rsplit("/", 1)[-1]: rid for _, m, rid in seen}
    assert lines.get("conversation_created") == "trace-abc123"   # the audit line
    assert lines.get("CreateConversation") == "trace-abc123"     # the access line


def test_deleting_is_audited(stub):
    seen = []

    class Capture(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    handler = Capture(level=logging.INFO)
    audit_log = logging.getLogger("audit")
    old_level = audit_log.level
    audit_log.addHandler(handler)
    audit_log.setLevel(logging.INFO)
    try:
        a = new_chat(stub)
        stub.DeleteConversation(pb.ConversationRef(user_id="u1", conversation_id=a.id), timeout=5)
    finally:
        audit_log.removeHandler(handler)
        audit_log.setLevel(old_level)
    assert any(m.startswith("conversation_created") and a.id in m for m in seen)
    assert any(m.startswith("conversation_deleted") and a.id in m for m in seen)


# ---------------------------------------------------------------- the orchestrator's side (the session's service)
def test_orchestrator_functions_keep_their_shapes_and_none_for_not_found():
    from backend.models import database as db
    conv = db.create_conversation("shape-user", "hello there")
    assert set(conv) == {"id", "user_id", "title", "created_at", "updated_at"}
    assert db.get_conversation("shape-user", conv["id"]) == conv
    assert db.get_conversation("someone-else", conv["id"]) is None
    assert set(db.list_conversations("shape-user")[0]) == {"id", "title", "created_at", "updated_at"}
    msg = db.add_message(conv["id"], "assistant", "ans", "rag", {"latency_ms": 5})
    assert set(msg) == {"id", "conversation_id", "role", "content", "tool", "meta", "created_at"} and msg["meta"] == {"latency_ms": 5}
    row = db.list_messages(conv["id"])[0]
    assert set(row) == {"id", "conversation_id", "role", "content", "tool", "meta", "created_at", "latency_ms",
                        "rewritten", "sufficient", "version_count", "active_version", "edited", "regenerated", "regenerable"}
    assert (row["meta"], row["latency_ms"], row["rewritten"], row["sufficient"]) == ({"latency_ms": 5}, 5, 0, None)
    db.rename_conversation("someone-else", conv["id"], "hijacked")   # no-ops, as before
    db.delete_conversation("someone-else", conv["id"])
    assert db.get_conversation("shape-user", conv["id"])["title"] == "hello there"
    with pytest.raises(LookupError):
        db.add_message("ghost", "user", "x")
    db.delete_conversation("shape-user", conv["id"])
    assert db.get_conversation("shape-user", conv["id"]) is None


def test_orchestrator_calls_carry_the_request_id_to_the_service():
    from backend.models import database as db
    seen = []

    class Capture(logging.Handler):
        def emit(self, record):
            seen.append((record.getMessage(), get_request_id()))

    handler, root = Capture(level=logging.INFO), logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    try:
        with request_id_scope("orch-req-77"):
            conv = db.create_conversation("trace-user", "t")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not any(m.startswith("conversation_created") for m, _ in seen):
            time.sleep(0.05)
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    assert ("conversation_created" in " ".join(m for m, _ in seen))
    assert all(rid == "orch-req-77" for m, rid in seen if m.startswith("conversation_created") and conv["id"] in m)
    db.delete_conversation("trace-user", conv["id"])


def test_user_stats_split_keeps_the_documents_part_local():
    from backend.models import database as db
    uid = db.create_user("stats_split", "x")["id"]
    conv = db.create_conversation(uid, "c")
    db.add_message(conv["id"], "assistant", "a", "rag", {"latency_ms": 10})
    stats = db.user_stats(uid)
    assert set(stats) == {"documents", "chunks", "conversations", "queries", "by_tool", "queries_rewritten",
                          "answers_evaluated", "answers_sufficient", "avg_latency_ms"}
    assert (stats["documents"], stats["chunks"], stats["conversations"], stats["queries"], stats["by_tool"],
            stats["avg_latency_ms"]) == (0, 0, 1, 1, {"rag": 1}, 10)
