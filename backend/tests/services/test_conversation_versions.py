"""Versions of an exchange in the Conversation service: edit / regenerate keep every version, the messages rows hold the
active one, later messages never move. SQLite always; Postgres too when TEST_DATABASE_URL is set (make_db)."""
import json
import os
import uuid

import grpc
import pytest

from agentic_rag_proto import conversation_pb2 as pb
from agentic_rag_proto import conversation_pb2_grpc as pb_grpc
from services.common.db import ServiceDB
from services.common.inprocess import RunningService
from services.conversation import db as store
from services.conversation.server import build_service


@pytest.fixture
def db(make_db):
    return make_db(store, "conversation")


@pytest.fixture
def stub(db):
    service = RunningService(lambda: build_service(db)).start()
    with grpc.insecure_channel(service.address) as channel:
        yield pb_grpc.ConversationServiceStub(channel)
    service.stop()


def say(stub, conv_id, role, content, tool=None, meta=None):
    request = pb.AddMessageRequest(conversation_id=conv_id, role=role, content=content, meta_json=json.dumps(meta or {}))
    if tool is not None:
        request.tool = tool
    return stub.AddMessage(request, timeout=5)


def chat_with_two_exchanges(stub, user="u1"):
    conv = stub.CreateConversation(pb.CreateConversationRequest(user_id=user, title="t"), timeout=5)
    u1 = say(stub, conv.id, "user", "first question")
    a1 = say(stub, conv.id, "assistant", "first answer", "rag", {"latency_ms": 100})
    u2 = say(stub, conv.id, "user", "second question")
    a2 = say(stub, conv.id, "assistant", "second answer", "direct")
    return conv, u1, a1, u2, a2


def commit(stub, conv, uid, kind, user_content="", answer="new answer", tool="rag", meta=None, user="u1", reply_id=""):
    request = pb.CommitVersionRequest(user_id=user, conversation_id=conv.id, user_message_id=uid, kind=kind,
                                      user_content=user_content, assistant_content=answer, tool=tool,
                                      meta_json=json.dumps(meta or {}), assistant_message_id=reply_id)
    return stub.CommitVersion(request, timeout=5)


def messages(stub, conv):
    return stub.ListMessages(pb.ListMessagesRequest(conversation_id=conv.id), timeout=5).messages


def code_of(call, request):
    with pytest.raises(grpc.RpcError) as e:
        call(request, timeout=5)
    return e.value.code()


def test_a_message_never_edited_is_version_one_of_one(stub):
    conv, u1, a1, *_ = chat_with_two_exchanges(stub)
    for m in messages(stub, conv):
        assert (m.version_count, m.active_version, m.edited, m.regenerated) == (1, 1, False, False)
    assert (u1.version_count, a1.active_version) == (1, 1)


def test_an_edit_replaces_only_its_exchange_and_keeps_the_old_version(stub, db):
    conv, u1, a1, u2, a2 = chat_with_two_exchanges(stub)
    reply = commit(stub, conv, u1.id, "edit", "better first question", "better answer", "direct", {"latency_ms": 5})
    assert reply.user_message.content == "better first question" and reply.user_message.edited
    assert reply.assistant_message.id == a1.id and reply.assistant_message.content == "better answer"
    assert (reply.user_message.version_count, reply.user_message.active_version) == (2, 2)
    assert (reply.assistant_message.version_count, reply.assistant_message.active_version) == (2, 2)
    assert reply.assistant_message.latency_ms == 5 and not reply.assistant_message.regenerated
    got = messages(stub, conv)
    assert [m.id for m in got] == [u1.id, a1.id, u2.id, a2.id]   # nothing moved
    assert [m.content for m in got] == ["better first question", "better answer", "second question", "second answer"]
    assert (got[2].version_count, got[3].version_count, got[2].edited) == (1, 1, False)   # the later exchange is untouched
    with db.tx() as c:
        rows = [dict(r) for r in c.execute("SELECT version_no, kind, user_content, assistant_content, assistant_tool, "
                                           "active FROM message_versions ORDER BY version_no")]
    assert [(r["version_no"], r["kind"], r["active"]) for r in rows] == [(1, "original", 0), (2, "edit", 1)]
    assert (rows[0]["user_content"], rows[0]["assistant_content"], rows[0]["assistant_tool"]) \
        == ("first question", "first answer", "rag")


def test_regenerate_keeps_the_question_and_flags_the_reply(stub):
    conv, u1, a1, *_ = chat_with_two_exchanges(stub)
    reply = commit(stub, conv, u1.id, "regenerate", "ignored", "another answer")
    assert reply.user_message.content == "first question" and not reply.user_message.edited
    assert reply.assistant_message.regenerated and reply.assistant_message.content == "another answer"
    commit(stub, conv, u1.id, "edit", "edited again", "third answer")
    commit(stub, conv, u1.id, "regenerate", "", "fourth answer")   # regenerating an edited question
    last = commit(stub, conv, u1.id, "regenerate", "", "fifth answer")
    assert (last.user_message.version_count, last.user_message.active_version) == (5, 5)
    assert last.user_message.content == "edited again" and last.user_message.edited   # still reads as edited
    assert last.assistant_message.regenerated


def test_flipping_between_versions_copies_them_into_the_rows(stub):
    conv, u1, a1, u2, a2 = chat_with_two_exchanges(stub)
    commit(stub, conv, u1.id, "edit", "edited", "answer to edited", "direct", {"latency_ms": 7})
    commit(stub, conv, u1.id, "regenerate", "", "regenerated")
    flip = lambda n: stub.SetVersion(pb.SetVersionRequest(user_id="u1", conversation_id=conv.id,
                                                          user_message_id=u1.id, version=n), timeout=5)
    one = flip(1)
    assert (one.user_message.content, one.assistant_message.content, one.assistant_message.tool) \
        == ("first question", "first answer", "rag")
    assert one.user_message.active_version == 1 and not one.user_message.edited
    assert one.assistant_message.latency_ms == 100 and one.user_message.version_count == 3
    two = flip(2)
    assert (two.user_message.content, two.assistant_message.content, two.assistant_message.latency_ms) \
        == ("edited", "answer to edited", 7)
    assert two.user_message.edited and not two.assistant_message.regenerated
    assert flip(3).assistant_message.regenerated
    got = messages(stub, conv)
    assert [m.content for m in got] == ["edited", "regenerated", "second question", "second answer"]
    assert [m.id for m in got] == [u1.id, a1.id, u2.id, a2.id]
    assert code_of(stub.SetVersion, pb.SetVersionRequest(user_id="u1", conversation_id=conv.id, user_message_id=u1.id,
                                                          version=4)) == grpc.StatusCode.INVALID_ARGUMENT
    assert code_of(stub.SetVersion, pb.SetVersionRequest(user_id="u1", conversation_id=conv.id, user_message_id=u1.id,
                                                          version=0)) == grpc.StatusCode.INVALID_ARGUMENT
    # a message never edited: version 1 is itself, version 2 doesn't exist
    ok = stub.SetVersion(pb.SetVersionRequest(user_id="u1", conversation_id=conv.id, user_message_id=u2.id, version=1),
                         timeout=5)
    assert ok.user_message.content == "second question" and ok.assistant_message.content == "second answer"
    assert code_of(stub.SetVersion, pb.SetVersionRequest(user_id="u1", conversation_id=conv.id, user_message_id=u2.id,
                                                          version=2)) == grpc.StatusCode.INVALID_ARGUMENT


def test_the_stats_count_the_active_answers_only(stub):
    conv, u1, *_ = chat_with_two_exchanges(stub)
    before = stub.GetStats(pb.GetStatsRequest(user_id="u1"), timeout=5)
    commit(stub, conv, u1.id, "regenerate", "", "x", "direct", {"latency_ms": 10})
    commit(stub, conv, u1.id, "regenerate", "", "y", "direct", {"latency_ms": 20})
    after = stub.GetStats(pb.GetStatsRequest(user_id="u1"), timeout=5)
    assert after.queries == before.queries == 2
    assert dict(after.by_tool) == {"direct": 2}


def test_an_exchange_whose_turn_failed_gets_its_reply_created_in_place(stub):
    conv = stub.CreateConversation(pb.CreateConversationRequest(user_id="u1", title="t"), timeout=5)
    u1 = say(stub, conv.id, "user", "unanswered")
    u2 = say(stub, conv.id, "user", "next")
    a2 = say(stub, conv.id, "assistant", "next answer")
    new_id = uuid.uuid4().hex
    done = commit(stub, conv, u1.id, "regenerate", "", "late answer", reply_id=new_id)
    assert done.assistant_message.id == new_id and done.assistant_message.content == "late answer"
    assert [(m.role, m.content) for m in messages(stub, conv)] \
        == [("user", "unanswered"), ("assistant", "late answer"), ("user", "next"), ("assistant", "next answer")]
    # back to version 1, which had no reply: the reply row goes; forward again: it is back with its id
    one = stub.SetVersion(pb.SetVersionRequest(user_id="u1", conversation_id=conv.id, user_message_id=u1.id, version=1),
                          timeout=5)
    assert not one.HasField("assistant_message")
    assert [m.content for m in messages(stub, conv)] == ["unanswered", "next", "next answer"]
    two = stub.SetVersion(pb.SetVersionRequest(user_id="u1", conversation_id=conv.id, user_message_id=u1.id, version=2),
                          timeout=5)
    assert two.assistant_message.id == new_id
    assert [m.id for m in messages(stub, conv)][-2:] == [u2.id, a2.id] and messages(stub, conv)[1].id == new_id


def test_errors_unknown_foreign_and_not_a_user_message(stub):
    conv, u1, a1, *_ = chat_with_two_exchanges(stub, user="alice")
    nf, bad = grpc.StatusCode.NOT_FOUND, grpc.StatusCode.INVALID_ARGUMENT

    def req(**kw):
        return pb.CommitVersionRequest(**{"user_id": "alice", "conversation_id": conv.id, "user_message_id": u1.id,
                                          "kind": "edit", "user_content": "x", "assistant_content": "y", **kw})
    assert code_of(stub.CommitVersion, req(user_id="mallory")) == nf
    assert code_of(stub.CommitVersion, req(user_message_id="nope")) == nf
    assert code_of(stub.CommitVersion, req(conversation_id="nope")) == nf
    assert code_of(stub.CommitVersion, req(user_message_id=a1.id)) == bad
    assert code_of(stub.CommitVersion, req(user_content="   ")) == bad
    assert code_of(stub.CommitVersion, req(kind="rewrite")) == bad
    assert code_of(stub.CommitVersion, req(meta_json="[1]")) == bad
    assert code_of(stub.SetVersion, pb.SetVersionRequest(user_id="mallory", conversation_id=conv.id,
                                                          user_message_id=u1.id, version=1)) == nf
    assert [m.content for m in messages(stub, conv)][0] == "first question"   # nothing was written


def test_deleting_the_conversation_takes_its_versions(stub, db):
    conv, u1, *_ = chat_with_two_exchanges(stub)
    commit(stub, conv, u1.id, "regenerate", "", "x")
    stub.DeleteConversation(pb.ConversationRef(user_id="u1", conversation_id=conv.id), timeout=5)
    with db.tx() as c:
        assert c.execute("SELECT COUNT(*) FROM message_versions").fetchone()[0] == 0


def test_a_database_made_before_versions_gets_the_table_and_keeps_its_data(tmp_path):
    """The schema the service had before this feature: opening the new one adds the table, nothing else changes."""
    old = """
    CREATE TABLE IF NOT EXISTS conversations (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS messages (id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE, role TEXT NOT NULL,
        content TEXT NOT NULL, tool TEXT, meta TEXT, created_at TEXT NOT NULL, latency_ms INTEGER,
        rewritten INTEGER NOT NULL DEFAULT 0, sufficient INTEGER);
    """
    old_pg = old.replace("updated_at TEXT NOT NULL);", "updated_at TEXT NOT NULL, seq BIGSERIAL);").replace(
        "sufficient INTEGER);", "sufficient INTEGER, seq BIGSERIAL);")   # as the Postgres schema had them
    pg_url = os.environ.get("TEST_DATABASE_URL") or None
    namespace = f"t_old_{uuid.uuid4().hex[:10]}"
    options = {"url": pg_url, "namespace": namespace} if pg_url else {}
    path = None if pg_url else tmp_path / "conversation.db"
    first = ServiceDB("conversation", old, path, pg_schema=old_pg, **options)
    with first.tx() as c:
        c.execute("INSERT INTO conversations VALUES ('c1', 'u1', 'old chat', '2026-01-01', '2026-01-01')")
        c.execute("INSERT INTO messages (id, conversation_id, role, content, created_at) "
                  "VALUES ('m1', 'c1', 'user', 'hello', '2026-01-01T00:00:01')")
        c.execute("INSERT INTO messages (id, conversation_id, role, content, created_at) "
                  "VALUES ('m2', 'c1', 'assistant', 'hi', '2026-01-01T00:00:02')")
    first.close()
    new = store.open_db(path, **options)
    try:
        with new.tx() as c:
            c.execute("SELECT 1 FROM message_versions").fetchall()   # exists now
        assert [(m["content"], m["version_count"]) for m in store.list_messages(new, "c1")] == [("hello", 1), ("hi", 1)]
        user, reply = store.commit_version(new, "u1", "c1", "m1", "edit", "hello again", "hi again", None, "{}")
        assert (user["version_count"], reply["content"]) == (2, "hi again")
        assert [m["content"] for m in store.list_messages(new, "c1")] == ["hello again", "hi again"]
    finally:
        new.close()
        if pg_url:
            new.drop_namespace()
