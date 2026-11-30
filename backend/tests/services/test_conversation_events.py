"""Service-to-service events: deleting a conversation records a "conversation.deleted" event in the Conversation
service's outbox (same transaction), and its relay pushes it to the Memory service, which drops the conversation's
episodes. SQLite always; Postgres too when TEST_DATABASE_URL is set (make_db)."""
import time
from concurrent import futures

import grpc
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentic_rag_proto import events_pb2 as ev
from agentic_rag_proto import events_pb2_grpc as ev_grpc
from agentic_rag_proto import memory_pb2 as pb
from agentic_rag_proto import memory_pb2_grpc as pb_grpc
from backend.api.dependencies import get_current_user
from backend.api.routes import chat
from services.common.inprocess import RunningService
from services.common.log import REQUEST_ID_HEADER, request_id_scope
from services.conversation import db as store
from services.conversation.outbox import EventRelay
from services.conversation.server import build_service as build_conversation
from services.memory import db as memory_store
from services.memory.server import build_service as build_memory
from services.memory.vectors import EpisodeStore


def wait_for(condition, seconds=10.0):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def row(db, event_id=None):
    with db.tx() as c:
        sql = "SELECT * FROM outbox" + (" WHERE id = ?" if event_id else " ORDER BY seq")
        return [dict(r) for r in c.execute(sql, (event_id,) if event_id else ())]


def free_port():
    import socket
    with socket.socket() as s:
        s.bind(("localhost", 0))
        return s.getsockname()[1]


@pytest.fixture
def db(make_db):
    return make_db(store, "conversation")


@pytest.fixture
def memory(tmp_path, make_db):
    service = RunningService(lambda: build_memory(make_db(memory_store, "memory"), EpisodeStore(tmp_path / "qdrant"))).start()
    yield service
    service.stop()


@pytest.fixture
def memory_stub(memory):
    with grpc.insecure_channel(memory.address) as channel:
        yield pb_grpc.MemoryServiceStub(channel)


def put_episode(stub, user, text, conversation):
    stub.StoreEpisode(pb.StoreEpisodeRequest(user_id=user, text=text, kind="episodic", conversation_id=conversation),
                      timeout=20)


def episodes(stub, user, query):
    return list(stub.SearchEpisodes(pb.SearchEpisodesRequest(user_id=user, query=query, limit=10), timeout=20).episodes)


class FakeSink(ev_grpc.EventSinkServicer):
    """A subscriber that records what it was sent (and the request ids that came with it)."""

    def __init__(self):
        self.events, self.request_ids = [], []

    def Deliver(self, request, context):
        self.events.append(request)
        self.request_ids.append(dict(context.invocation_metadata()).get(REQUEST_ID_HEADER))
        return ev.DeliverReply(handled=True)


def serve_sink(sink, port):
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
    ev_grpc.add_EventSinkServicer_to_server(sink, server)
    assert server.add_insecure_port(f"localhost:{port}") == port
    server.start()
    return server


# ------------------------------------------------------------------------------------------------------ the outbox
def test_a_delete_records_the_event_in_the_same_transaction(db):
    conv = store.create_conversation(db, "u1", "chat")
    with request_id_scope("req-123"):
        store.delete_conversation(db, "u1", conv["id"])
    (event,) = row(db)
    assert (event["type"], event["user_id"], event["conversation_id"]) == ("conversation.deleted", "u1", conv["id"])
    assert event["delivered_at"] is None and event["attempts"] == 0 and event["request_id"] == "req-123"
    assert store.pending_events(db)[0]["id"] == event["id"]


def test_a_delete_that_fails_records_no_event(db):
    conv = store.create_conversation(db, "u1", "chat")
    with pytest.raises(store.NotFound):
        store.delete_conversation(db, "someone-else", conv["id"])   # not theirs: nothing deleted, nothing announced
    assert row(db) == []
    assert store.get_conversation(db, "u1", conv["id"])["id"] == conv["id"]


def test_a_rolled_back_transaction_takes_its_event_with_it(db):
    conv = store.create_conversation(db, "u1", "chat")
    with pytest.raises(RuntimeError):
        with db.tx() as c:
            c.execute("DELETE FROM conversations WHERE id = ?", (conv["id"],))
            store._emit(c, store.EVENT_CONVERSATION_DELETED, "u1", conv["id"])
            raise RuntimeError("boom")
    assert row(db) == [] and store.get_conversation(db, "u1", conv["id"])["id"] == conv["id"]


# ------------------------------------------------------------------------------------------------------ delivery
def test_delivered_event_removes_the_conversations_episodes(db, memory, memory_stub):
    conv = store.create_conversation(db, "u1", "chat")
    put_episode(memory_stub, "u1", "alpha beta gamma", conv["id"])
    put_episode(memory_stub, "u1", "alpha beta other chat", "other-conv")
    put_episode(memory_stub, "u2", "alpha beta gamma", conv["id"])   # another person's, same conversation id
    relay = EventRelay(db, [memory.address])
    relay.start()
    try:
        store.delete_conversation(db, "u1", conv["id"])
        relay.notify()
        assert wait_for(lambda: row(db)[0]["delivered_at"] is not None)
    finally:
        relay.stop()
    assert [e.text for e in episodes(memory_stub, "u1", "alpha beta")] == ["alpha beta other chat"]
    assert len(episodes(memory_stub, "u2", "alpha beta")) == 1
    assert row(db)[0]["attempts"] == 1 and store.pending_events(db) == []


def test_memory_down_keeps_the_row_pending_and_it_is_delivered_when_it_returns(db):
    port = free_port()
    relay = EventRelay(db, [f"localhost:{port}"], timeout=0.5, backoff_start=0.05, backoff_cap=0.2)
    relay.start()
    conv = store.create_conversation(db, "u1", "chat")
    try:
        store.delete_conversation(db, "u1", conv["id"])
        relay.notify()
        assert wait_for(lambda: row(db)[0]["attempts"] >= 2)   # tried, failed, backed off, tried again
        assert row(db)[0]["delivered_at"] is None
        sink = FakeSink()
        server = serve_sink(sink, port)
        try:
            assert wait_for(lambda: row(db)[0]["delivered_at"] is not None)
            assert [e.conversation_id for e in sink.events] == [conv["id"]]
        finally:
            server.stop(0)
    finally:
        relay.stop()


def test_events_left_pending_by_an_earlier_run_are_delivered_at_start(db):
    conv = store.create_conversation(db, "u1", "chat")
    store.delete_conversation(db, "u1", conv["id"])   # committed, never pushed (the service stopped, say)
    sink, port = FakeSink(), free_port()
    server = serve_sink(sink, port)
    relay = EventRelay(db, [f"localhost:{port}"])
    try:
        relay.start()
        assert wait_for(lambda: row(db)[0]["delivered_at"] is not None)
        assert sink.events[0].type == "conversation.deleted"
    finally:
        relay.stop()
        server.stop(0)


def test_the_request_id_follows_the_event(db):
    sink, port = FakeSink(), free_port()
    server = serve_sink(sink, port)
    relay = EventRelay(db, [f"localhost:{port}"])
    relay.start()
    try:
        conv = store.create_conversation(db, "u1", "chat")
        with request_id_scope("trace-abc"):
            store.delete_conversation(db, "u1", conv["id"])
        relay.notify()
        assert wait_for(lambda: sink.events)
        assert sink.request_ids == ["trace-abc"]
    finally:
        relay.stop()
        server.stop(0)


def test_an_idle_relay_does_not_touch_the_database(db, monkeypatch):
    calls = []
    real = store.pending_events
    monkeypatch.setattr(store, "pending_events", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    sink, port = FakeSink(), free_port()
    server = serve_sink(sink, port)
    relay = EventRelay(db, [f"localhost:{port}"], backoff_start=0.01)
    relay.start()
    try:
        time.sleep(0.3)
        settled = len(calls)   # the start-up scan, and nothing after it
        assert settled == 1
        time.sleep(0.5)
        assert len(calls) == settled
    finally:
        relay.stop()
        server.stop(0)


def test_no_subscribers_means_the_events_just_stay_recorded(db):
    relay = EventRelay(db, [])
    relay.start()
    conv = store.create_conversation(db, "u1", "chat")
    store.delete_conversation(db, "u1", conv["id"])
    relay.notify()
    time.sleep(0.2)
    relay.stop()
    assert len(store.pending_events(db)) == 1


def test_delivered_events_are_pruned_after_a_week(db):
    conv = store.create_conversation(db, "u1", "chat")
    store.delete_conversation(db, "u1", conv["id"])
    (event,) = store.pending_events(db)
    store.mark_delivered(db, event["id"])
    assert store.prune_delivered(db, 0) == 0
    assert store.prune_delivered(db, int(time.time() * 1000) + 1000) == 1


# ------------------------------------------------------------------------------------------------- the subscriber
def test_memory_handles_a_repeated_event_and_ignores_unknown_types(memory, memory_stub):
    put_episode(memory_stub, "u1", "alpha beta gamma", "c1")
    with grpc.insecure_channel(memory.address) as channel:
        sink = ev_grpc.EventSinkStub(channel)
        event = ev.Event(id="e1", type="conversation.deleted", user_id="u1", conversation_id="c1", created_at=1)
        assert sink.Deliver(event, timeout=20).handled is True
        assert sink.Deliver(event, timeout=20).handled is True   # at-least-once: the second delivery changes nothing
        assert episodes(memory_stub, "u1", "alpha beta") == []
        other = ev.Event(id="e2", type="something.new", user_id="u1", conversation_id="c1")
        assert sink.Deliver(other, timeout=20).handled is False
        with pytest.raises(grpc.RpcError) as e:   # a known type with a missing field is the publisher's bug
            sink.Deliver(ev.Event(id="e3", type="conversation.deleted", user_id="u1"), timeout=20)
        assert e.value.code() == grpc.StatusCode.INVALID_ARGUMENT


def test_conversation_service_pushes_a_delete_to_memory_through_its_own_server(db, memory, memory_stub):
    """The wiring the product uses: build_service(db, [memory address]), a DeleteConversation call, nothing else."""
    from agentic_rag_proto import conversation_pb2 as cpb
    from agentic_rag_proto import conversation_pb2_grpc as cpb_grpc
    service = RunningService(lambda: build_conversation(db, [memory.address])).start()
    try:
        with grpc.insecure_channel(service.address) as channel:
            stub = cpb_grpc.ConversationServiceStub(channel)
            conv = stub.CreateConversation(cpb.CreateConversationRequest(user_id="u1", title="t"), timeout=5)
            put_episode(memory_stub, "u1", "alpha beta gamma", conv.id)
            stub.DeleteConversation(cpb.ConversationRef(user_id="u1", conversation_id=conv.id), timeout=5)
        assert wait_for(lambda: episodes(memory_stub, "u1", "alpha beta") == [])
        assert wait_for(lambda: row(db)[0]["delivered_at"] is not None)
    finally:
        service.stop()


# --------------------------------------------------------------------------------------------------- the REST route
def test_deleting_through_the_rest_route_removes_the_episodes_without_the_orchestrator_calling_memory(monkeypatch):
    from backend.memory import store as orchestrator_memory
    from backend.models import database as odb

    def never(*_a, **_k):
        raise AssertionError("the orchestrator must not call the Memory service to delete a conversation")
    monkeypatch.setattr(orchestrator_memory, "delete_conversation_memories", never)
    monkeypatch.setattr(chat, "delete_conversation_memories", never, raising=False)

    user = odb.create_user("event_route_user", "x")
    conv = odb.create_conversation(user["id"], "to delete")
    orchestrator_memory.save_memory(user["id"], "zebra quartz meadow", conversation_id=conv["id"])
    assert orchestrator_memory.search_memories(user["id"], "zebra quartz meadow")

    app = FastAPI()
    app.include_router(chat.router)
    app.dependency_overrides[get_current_user] = lambda: {"id": user["id"], "username": "event_route_user"}
    assert TestClient(app).delete(f"/conversations/{conv['id']}").status_code == 204
    assert odb.get_conversation(user["id"], conv["id"]) is None
    assert wait_for(lambda: not orchestrator_memory.search_memories(user["id"], "zebra quartz meadow"))
