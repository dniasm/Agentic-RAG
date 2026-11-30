"""The Conversation service: saved chats over gRPC (protos/agentic_rag_proto/conversation.proto).

    python -m services.conversation        # listens on CONVERSATION_SERVICE_ADDR (default localhost:50062)
"""
import asyncio
import json
import logging

import grpc

from agentic_rag_proto import conversation_pb2 as pb
from agentic_rag_proto import conversation_pb2_grpc as pb_grpc
from services.common import config
from services.common.log import audit
from services.common.server import Service, serve
from services.common.db import ServiceDB
from services.conversation import db as store
from services.conversation.outbox import EventRelay

log = logging.getLogger(__name__)
NAME = "conversation"
GRPC_NAME = "agentic_rag.v1.ConversationService"


def _conversation(row: dict) -> pb.Conversation:
    return pb.Conversation(id=row["id"], user_id=row["user_id"], title=row["title"],
                           created_at=row["created_at"], updated_at=row["updated_at"])


def _message(row: dict) -> pb.Message:
    msg = pb.Message(id=row["id"], conversation_id=row.get("conversation_id", ""), role=row.get("role", ""),
                     content=row.get("content", ""), meta_json=row.get("meta") or "{}", created_at=row["created_at"],
                     rewritten=bool(row.get("rewritten")), version_count=row.get("version_count", 1),
                     active_version=row.get("active_version", 1), edited=bool(row.get("edited")),
                     regenerated=bool(row.get("regenerated")))
    if row.get("tool") is not None:
        msg.tool = row["tool"]
    if row.get("latency_ms") is not None:
        msg.latency_ms = row["latency_ms"]
    if row.get("sufficient") is not None:
        msg.sufficient = bool(row["sufficient"])
    return msg


def _row(m: pb.Message) -> dict:
    """An imported message as a row; the stat columns are the message's own, else read from its meta."""
    try:
        meta = json.loads(m.meta_json or "{}")
    except ValueError:
        meta = {}
    stats = store.stats_from_meta(meta if isinstance(meta, dict) else {})
    return {"id": m.id, "conversation_id": m.conversation_id, "role": m.role, "content": m.content,
            "tool": m.tool if m.HasField("tool") else None, "meta": m.meta_json or "{}", "created_at": m.created_at,
            "latency_ms": m.latency_ms if m.HasField("latency_ms") else stats["latency_ms"],
            "rewritten": int(m.rewritten or stats["rewritten"]),
            "sufficient": int(m.sufficient) if m.HasField("sufficient") else stats["sufficient"]}


class ConversationServicer(pb_grpc.ConversationServiceServicer):
    def __init__(self, db: ServiceDB, relay: EventRelay | None = None):
        self.db = db
        self.relay = relay

    async def _run(self, context, fn, *args):
        """Run a blocking store call off the event loop; NOT_FOUND and bad input become gRPC statuses."""
        try:
            return await asyncio.to_thread(fn, self.db, *args)
        except store.NotFound:
            await context.abort(grpc.StatusCode.NOT_FOUND, "not found")
        except ValueError as e:   # includes json.JSONDecodeError
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e)[:200])

    async def CreateConversation(self, request, context):
        conv = await self._run(context, store.create_conversation, request.user_id, request.title)
        audit("conversation_created", conversation=conv["id"], user=request.user_id)
        return _conversation(conv)

    async def GetConversation(self, request, context):
        return _conversation(await self._run(context, store.get_conversation, request.user_id, request.conversation_id))

    async def ListConversations(self, request, context):
        rows = await self._run(context, store.list_conversations, request.user_id)
        return pb.ListConversationsReply(conversations=[_conversation(r) for r in rows])

    async def RenameConversation(self, request, context):
        return _conversation(await self._run(context, store.rename_conversation, request.user_id,
                                             request.conversation_id, request.title))

    async def DeleteConversation(self, request, context):
        gone = await self._run(context, store.delete_conversation, request.user_id, request.conversation_id)
        audit("conversation_deleted", conversation=request.conversation_id, user=request.user_id, messages=gone)
        if self.relay:
            self.relay.notify()   # the event committed with the delete: push it to the subscribers (Memory)
        return pb.DeleteConversationReply()

    async def AddMessage(self, request, context):
        tool = request.tool if request.HasField("tool") else None
        return _message(await self._run(context, store.add_message, request.conversation_id, request.role,
                                        request.content, tool, request.meta_json))

    async def ListMessages(self, request, context):
        rows = await self._run(context, store.list_messages, request.conversation_id, request.limit)
        return pb.ListMessagesReply(messages=[_message(r) for r in rows])

    async def ListToolMessages(self, request, context):
        rows = await self._run(context, store.list_tool_messages, request.conversation_id, request.tool)
        return pb.ListMessagesReply(messages=[_message(r) for r in rows])

    @staticmethod
    def _version_reply(pair) -> pb.VersionReply:
        user, reply = pair
        return pb.VersionReply(user_message=_message(user), assistant_message=_message(reply) if reply else None)

    async def CommitVersion(self, request, context):
        tool = request.tool if request.HasField("tool") else None
        pair = await self._run(context, store.commit_version, request.user_id, request.conversation_id,
                               request.user_message_id, request.kind, request.user_content, request.assistant_content,
                               tool, request.meta_json, request.assistant_message_id)
        audit("message_version_added", conversation=request.conversation_id, user=request.user_id, kind=request.kind)
        return self._version_reply(pair)

    async def SetVersion(self, request, context):
        return self._version_reply(await self._run(context, store.set_version, request.user_id,
                                                   request.conversation_id, request.user_message_id, request.version))

    async def GetStats(self, request, context):
        return pb.Stats(**await self._run(context, store.user_stats, request.user_id))

    async def ImportConversation(self, request, context):
        c = request.conversation
        conv = {"id": c.id, "user_id": c.user_id, "title": c.title, "created_at": c.created_at,
                "updated_at": c.updated_at}
        created, n = await self._run(context, store.import_conversation, conv, [_row(m) for m in request.messages])
        return pb.ImportConversationReply(conversation_created=created, messages_created=n)


def build_service(db: ServiceDB | None = None, subscribers: list[str] | None = None) -> Service:
    """The service ready to bind and start; tests pass a database in a temporary folder. `subscribers` are the
    addresses its events are pushed to (none by default: the events stay recorded; main() passes the configured ones)."""
    db = db or store.open_db()
    relay = EventRelay(db, subscribers or [])
    service = Service(NAME)
    service.register(pb_grpc.add_ConversationServiceServicer_to_server, ConversationServicer(db, relay), GRPC_NAME)

    async def run_relay() -> None:   # runs from start() to stop(): the relay thread lives exactly that long
        relay.start()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.to_thread(relay.stop)

    service.run_in_background(run_relay)
    service.add_closer(db.close)
    return service


def main() -> None:
    serve(NAME, lambda: build_service(subscribers=config.event_subscribers()))
