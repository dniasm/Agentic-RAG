"""Edit a message / regenerate a reply / flip between versions, through the chat routes (agent stubbed; the Conversation
service is the real in-process one from conftest.py). No API calls.

    python -m pytest backend/tests/test_message_versions.py
"""
import threading
import uuid
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import chat_limits
from backend.api.routes import chat, ws
from backend.library import auth
from backend.models import database as db
from backend.realtime.hub import Hub

USERS = {"tok-a": {"id": "", "username": "a"}, "tok-b": {"id": "", "username": "b"}}


class Clock:
    def __call__(self):
        return 1000.0


@pytest.fixture
def env(monkeypatch):
    USERS["tok-a"]["id"], USERS["tok-b"]["id"] = f"ua-{uuid.uuid4().hex[:8]}", f"ub-{uuid.uuid4().hex[:8]}"
    hub = Hub()
    monkeypatch.setattr(chat, "hub", hub)
    monkeypatch.setattr(ws, "hub", hub)
    monkeypatch.setattr(auth, "user_for", lambda token: USERS.get(token))
    monkeypatch.setattr(auth, "public", lambda user: dict(user))
    monkeypatch.setattr(chat.usage_limits, "is_unlimited", lambda uid: False)
    allowance = chat_limits.Allowance(windows=[(300, 50, False)], clock=Clock())
    monkeypatch.setattr(chat_limits, "allowance", allowance)
    runs = []   # what the agent was asked: (message, history)

    def agent(message, user, history, *args, **kwargs):
        runs.append((message, history))
        yield "status", {"node": "router", "label": "Thinking"}
        yield "draft", {"node": "direct", "text": "ans"}
        yield "final", {"answer": f"answer to: {message}", "tool": "direct", "intent": "direct", "trace": []}

    remembered = []
    fake_worker = mock.Mock()
    fake_worker.submit.side_effect = lambda fn, *a, **k: remembered.append(a)
    monkeypatch.setattr(chat, "_memory_worker", fake_worker)
    monkeypatch.setattr(chat, "stream_agent", agent)
    app = FastAPI()
    app.include_router(chat.router)
    app.include_router(ws.router)
    client = TestClient(app, headers={"cookie": f"{auth.COOKIE}=tok-a"})
    yield client, runs, remembered, allowance
    for t in threading.enumerate():
        if t.name.startswith("chat-"):
            t.join(5)


def make_chat(user_id, exchanges=3):
    conv = db.create_conversation(user_id, "a chat")
    ids = []
    for i in range(1, exchanges + 1):
        u = db.add_message(conv["id"], "user", f"question {i}")
        a = db.add_message(conv["id"], "assistant", f"answer {i}", "rag", {"latency_ms": i})
        ids.append((u["id"], a["id"]))
    return conv, ids


def run(client, path, body):
    """POST, then read the socket until the final (or fatal error); the run's thread is done when this returns."""
    with client.websocket_connect("/ws") as sock:
        assert sock.receive_json()["type"] == "hello"
        r = client.post(path, json=body)
        if r.status_code != 202:
            return r, []
        events = []
        while not events or not (events[-1]["type"] == "final" or events[-1]["data"].get("fatal")):
            events.append(sock.receive_json())
    for t in threading.enumerate():
        if t.name.startswith("chat-"):
            t.join(5)
    return r, events


def texts(client, conv_id):
    return [(m["role"], m["content"]) for m in client.get(f"/conversations/{conv_id}/messages").json()]


def test_an_edit_changes_only_its_exchange_and_the_agent_sees_only_what_came_before(env):
    client, runs, remembered, allowance = env
    conv, ((u1, a1), (u2, a2), (u3, a3)) = make_chat(USERS["tok-a"]["id"])
    before = [m["id"] for m in client.get(f"/conversations/{conv['id']}/messages").json()]

    r, events = run(client, f"/conversations/{conv['id']}/messages/{u2}/edit",
                    {"message": "question 2, better", "turn_id": "turn-edit-0001"})
    assert r.status_code == 202
    assert r.json() == {"conversation_id": conv["id"], "turn_id": "turn-edit-0001", "user_message_id": u2,
                        "assistant_message_id": a2}
    assert runs == [("question 2, better", [{"role": "user", "content": "question 1"},
                                            {"role": "assistant", "content": "answer 1"}])]   # nothing from 2 onwards
    assert [e["type"] for e in events] == ["meta", "status", "draft", "final"]
    assert all(e["channel"] == "chat" and e["data"]["turn_id"] == "turn-edit-0001" for e in events)
    replaces = {"user_message_id": u2, "assistant_message_id": a2, "version": 2}
    assert events[0]["data"]["replaces"] == replaces
    assert events[-1]["data"]["replaces"] == replaces and events[-1]["data"]["user_content"] == "question 2, better"
    assert events[-1]["data"]["answer"] == "answer to: question 2, better" and events[-1]["data"]["message_id"] == a2

    got = client.get(f"/conversations/{conv['id']}/messages").json()
    assert [m["id"] for m in got] == before                       # same messages, same places
    assert [m["content"] for m in got] == ["question 1", "answer 1", "question 2, better",
                                           "answer to: question 2, better", "question 3", "answer 3"]
    assert [(m["version_count"], m["active_version"], m["edited"]) for m in got] \
        == [(1, 1, False)] * 2 + [(2, 2, True), (2, 2, False)] + [(1, 1, False)] * 2
    assert allowance.status(USERS["tok-a"]["id"])[0]["used"] == 1   # counted like a message
    assert remembered[0][2] == "question 2, better" and remembered[0][-1] is True   # facts queued for the new text


def test_regenerate_answers_the_same_question_again_and_flipping_brings_the_old_reply_back(env):
    client, runs, remembered, allowance = env
    conv, ((u1, a1), (u2, a2), (u3, a3)) = make_chat(USERS["tok-a"]["id"])
    r, events = run(client, f"/conversations/{conv['id']}/messages/{u3}/regenerate", {"turn_id": "turn-regen-001"})
    assert r.status_code == 202 and r.json()["assistant_message_id"] == a3
    assert runs[0][0] == "question 3" and len(runs[0][1]) == 4      # the four messages before it
    assert events[-1]["data"]["replaces"]["version"] == 2
    assert remembered[0][-1] is False                                # no second fact extraction for the same text
    got = client.get(f"/conversations/{conv['id']}/messages").json()
    assert got[-1]["content"] == "answer to: question 3" and got[-1]["regenerated"] and not got[-2]["edited"]

    flip = client.put(f"/conversations/{conv['id']}/messages/{u3}/version", json={"version": 1})
    assert flip.status_code == 200
    body = flip.json()
    assert (body["user_message"]["content"], body["assistant_message"]["content"]) == ("question 3", "answer 3")
    assert (body["assistant_message"]["active_version"], body["assistant_message"]["version_count"]) == (1, 2)
    assert body["assistant_message"]["meta"]["latency_ms"] == 3 and not body["assistant_message"]["regenerated"]
    assert texts(client, conv["id"])[-1] == ("assistant", "answer 3")
    again = client.put(f"/conversations/{conv['id']}/messages/{u3}/version", json={"version": 2}).json()
    assert again["assistant_message"]["content"] == "answer to: question 3" and again["assistant_message"]["regenerated"]
    assert client.put(f"/conversations/{conv['id']}/messages/{u3}/version", json={"version": 3}).status_code == 400
    assert client.put(f"/conversations/{conv['id']}/messages/{u3}/version", json={"version": 0}).status_code == 400


def test_editing_the_first_message_gives_the_agent_no_history_and_a_second_edit_adds_a_version(env):
    client, runs, *_ = env
    conv, ((u1, a1), *_rest) = make_chat(USERS["tok-a"]["id"])
    run(client, f"/conversations/{conv['id']}/messages/{u1}/edit", {"message": "one", "turn_id": "turn-first-01"})
    r, events = run(client, f"/conversations/{conv['id']}/messages/{u1}/edit", {"message": "two", "turn_id": "turn-first-02"})
    assert [h for _, h in runs] == [[], []]
    assert events[-1]["data"]["replaces"]["version"] == 3
    first = client.get(f"/conversations/{conv['id']}/messages").json()[0]
    assert (first["content"], first["version_count"], first["edited"]) == ("two", 3, True)
    old = client.put(f"/conversations/{conv['id']}/messages/{u1}/version", json={"version": 2}).json()
    assert old["user_message"]["content"] == "one"


def test_a_message_without_a_reply_gets_one_in_place(env):
    client, runs, *_ = env
    uid = USERS["tok-a"]["id"]
    conv = db.create_conversation(uid, "c")
    lonely = db.add_message(conv["id"], "user", "unanswered")["id"]
    db.add_message(conv["id"], "user", "later")
    db.add_message(conv["id"], "assistant", "later answer")
    r, events = run(client, f"/conversations/{conv['id']}/messages/{lonely}/regenerate", {})
    assert r.status_code == 202 and len(r.json()["turn_id"]) == 32
    assert events[-1]["data"]["message_id"] == r.json()["assistant_message_id"]
    assert texts(client, conv["id"]) == [("user", "unanswered"), ("assistant", "answer to: unanswered"),
                                         ("user", "later"), ("assistant", "later answer")]


def test_a_library_action_reply_cant_be_regenerated_but_its_message_can_be_edited(env):
    client, runs, remembered, allowance = env
    uid = USERS["tok-a"]["id"]
    conv = db.create_conversation(uid, "c")
    u = db.add_message(conv["id"], "user", "rename the CV")["id"]
    db.add_message(conv["id"], "assistant", "Renamed.", "manage_documents", {})
    msgs = client.get(f"/conversations/{conv['id']}/messages").json()
    assert [m["regenerable"] for m in msgs] == [True, False]
    r = client.post(f"/conversations/{conv['id']}/messages/{u}/regenerate", json={})
    assert r.status_code == 400 and r.json()["detail"] == (
        "This reply carried out a library action; edit the message to give a new instruction instead.")
    assert runs == [] and allowance.status(uid)[0]["used"] == 0
    r, events = run(client, f"/conversations/{conv['id']}/messages/{u}/edit", {"message": "rename it to Resume"})
    assert r.status_code == 202 and events[-1]["data"]["replaces"]["version"] == 2
    assert client.get(f"/conversations/{conv['id']}/messages").json()[1]["regenerable"] is True   # new reply is plain


def test_refusals(env):
    client, runs, remembered, allowance = env
    uid = USERS["tok-a"]["id"]
    conv, ((u1, a1), *_rest) = make_chat(uid)
    theirs, ((tu, ta), *_r) = make_chat(USERS["tok-b"]["id"], 1)
    base = f"/conversations/{conv['id']}/messages"
    edit = lambda path, **kw: client.post(path, json={"message": "x", "turn_id": "turn-refuse-1", **kw})
    assert edit(f"/conversations/nope/messages/{u1}/edit").status_code == 404
    assert edit(f"/conversations/{theirs['id']}/messages/{tu}/edit").status_code == 404        # not yours
    assert edit(f"{base}/{tu}/edit").status_code == 404                                         # another chat's message
    assert edit(f"{base}/nope/edit").status_code == 404
    assert edit(f"{base}/{a1}/edit").status_code == 400                                         # an assistant message
    assert client.post(f"{base}/{a1}/regenerate", json={}).status_code == 400
    assert client.post(f"{base}/{u1}/regenerate", json={"turn_id": "no spaces!"}).status_code == 422
    assert edit(f"{base}/{u1}/edit", message="   ").status_code == 400
    assert client.put(f"{base}/{a1}/version", json={"version": 1}).status_code == 400
    assert client.put(f"{base}/nope/version", json={"version": 1}).status_code == 404
    assert client.put(f"/conversations/{theirs['id']}/messages/{tu}/version", json={"version": 1}).status_code == 404
    assert runs == [] and texts(client, conv["id"])[0] == ("user", "question 1")
    assert allowance.status(uid)[0]["used"] == 0                                                # refusals cost nothing


def test_a_busy_chat_is_a_409_and_gives_the_message_back(env):
    client, runs, remembered, allowance = env
    uid = USERS["tok-a"]["id"]
    conv, ((u1, a1), *_rest) = make_chat(uid)
    lock = chat._conversation_lock(conv["id"])
    lock.acquire()
    try:
        with mock.patch.object(chat, "BUSY_WAIT_SECONDS", 0.05):
            assert client.post(f"/conversations/{conv['id']}/messages/{u1}/edit",
                               json={"message": "x", "turn_id": "turn-busy-001"}).status_code == 409
            assert client.post(f"/conversations/{conv['id']}/messages/{u1}/regenerate", json={}).status_code == 409
            assert client.put(f"/conversations/{conv['id']}/messages/{u1}/version", json={"version": 1}).status_code == 409
    finally:
        lock.release()
    assert allowance.status(uid)[0]["used"] == 0 and runs == []
    assert client.post(f"/conversations/{conv['id']}/messages/{u1}/regenerate", json={}).status_code == 202


def test_a_second_request_right_after_an_edit_is_a_409_not_a_wait(env, monkeypatch):
    client, runs, remembered, allowance = env
    uid = USERS["tok-a"]["id"]
    conv, ((u1, a1), *_rest) = make_chat(uid)
    release = threading.Event()

    def slow(message, user, history, *args, **kwargs):
        release.wait(10)   # the first run is still generating
        yield "final", {"answer": "done", "tool": "direct", "intent": "direct", "trace": []}
    monkeypatch.setattr(chat, "stream_agent", slow)
    base = f"/conversations/{conv['id']}/messages/{u1}"
    try:
        assert client.post(f"{base}/edit", json={"message": "new", "turn_id": "turn-race-001"}).status_code == 202
        assert client.post(f"{base}/regenerate", json={}).status_code == 409   # at once: no 2 s wait for the first
        assert client.post(f"{base}/edit", json={"message": "again"}).status_code == 409
        assert client.put(f"{base}/version", json={"version": 1}).status_code == 409
        assert allowance.status(uid)[0]["used"] == 1   # only the edit that started was counted
    finally:
        release.set()
    for t in threading.enumerate():
        if t.name.startswith("chat-"):
            t.join(5)
    assert client.post(f"{base}/regenerate", json={}).status_code == 202


def test_the_usage_limit_applies(env, monkeypatch):
    client, runs, remembered, _ = env
    monkeypatch.setattr(chat_limits, "allowance", chat_limits.Allowance(windows=[(300, 1, False)], clock=Clock()))
    conv, ((u1, a1), *_rest) = make_chat(USERS["tok-a"]["id"])
    r, _events = run(client, f"/conversations/{conv['id']}/messages/{u1}/regenerate", {})
    assert r.status_code == 202
    assert client.post(f"/conversations/{conv['id']}/messages/{u1}/regenerate", json={}).status_code == 429


def test_a_failing_agent_still_saves_its_error_answer_as_a_version(env, monkeypatch):
    client, *_ = env

    def broken(*args, **kwargs):
        raise RuntimeError("boom")
        yield   # noqa: unreachable, makes this a generator
    monkeypatch.setattr(chat, "stream_agent", broken)
    conv, ((u1, a1), *_rest) = make_chat(USERS["tok-a"]["id"])
    r, events = run(client, f"/conversations/{conv['id']}/messages/{u1}/regenerate", {"turn_id": "turn-boom-001"})
    assert [e["type"] for e in events][-1] == "final" and "error" in [e["type"] for e in events]
    assert events[-1]["data"]["replaces"]["version"] == 2
    assert client.put(f"/conversations/{conv['id']}/messages/{u1}/version", json={"version": 1}).json()[
        "assistant_message"]["content"] == "answer 1"
