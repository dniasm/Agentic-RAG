"""The Conversation service's event relay: pushes outbox rows (services/conversation/db.py) to the subscribers.

    relay = EventRelay(db, ["localhost:50063"])
    relay.start()      # scans for rows left pending by an earlier run, then waits
    relay.notify()     # a change committed an event: deliver it now
    relay.stop()

A delete commits its event with the change; notify() then wakes the relay thread, which calls EventSink.Deliver on every
subscriber with a short deadline. A row is marked delivered only after every subscriber acknowledged it; on a failure
it stays pending and the relay tries again after a growing delay (1 s, 2 s, ... capped at 60 s), oldest event first.
Delivery is therefore at least once, and subscribers handle repeats.

Nothing polls: with nothing pending the thread sleeps on an in-process flag and never touches the database, so a
serverless Postgres (Neon) can autosuspend. The one scan is at start. With no subscribers the events just stay recorded.
"""
import logging
import threading
import time

import grpc

from agentic_rag_proto import events_pb2 as pb
from agentic_rag_proto import events_pb2_grpc as pb_grpc
from services.common.clients import call, open_channel
from services.common.db import ServiceDB
from services.common.log import request_id_scope
from services.conversation import db as store

log = logging.getLogger(__name__)

DELIVER_TIMEOUT_SECONDS = 3.0
BACKOFF_START_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 60.0
KEEP_DELIVERED_DAYS = 7


class EventRelay:
    def __init__(self, db: ServiceDB, subscribers: list[str], *, timeout: float = DELIVER_TIMEOUT_SECONDS,
                 backoff_start: float = BACKOFF_START_SECONDS, backoff_cap: float = BACKOFF_CAP_SECONDS):
        self.db = db
        self.subscribers = list(subscribers)
        self.timeout = timeout
        self.backoff_start = backoff_start
        self.backoff_cap = backoff_cap
        self._wake = threading.Event()      # "there may be something pending"
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._channels = []
        self._stubs: list[tuple[str, pb_grpc.EventSinkStub]] = []

    def start(self) -> None:
        if self._thread is not None or not self.subscribers:
            return
        for address in self.subscribers:
            channel = open_channel(address)
            self._channels.append(channel)
            self._stubs.append((address, pb_grpc.EventSinkStub(channel)))
        self._wake.set()   # the start-up scan: whatever an earlier run left pending is delivered first
        self._thread = threading.Thread(target=self._run, name="event-relay", daemon=True)
        self._thread.start()

    def notify(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stopping.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=self.timeout + 5)
            self._thread = None
        for channel in self._channels:
            channel.close()
        self._channels, self._stubs = [], []

    # ------------------------------------------------------------------------------------------------------ thread
    def _run(self) -> None:
        try:
            store.prune_delivered(self.db, int((time.time() - KEEP_DELIVERED_DAYS * 86400) * 1000))
        except Exception as e:
            log.warning("could not prune delivered events: %s", str(e)[:200])
        while not self._stopping.is_set():
            self._wake.wait()
            self._wake.clear()
            if self._stopping.is_set():
                return
            self._drain()

    def _drain(self) -> None:
        delay = self.backoff_start
        while not self._stopping.is_set():
            try:
                batch = store.pending_events(self.db)
                if not batch:
                    return   # nothing pending: sleep until the next notify()
                done = all(self._deliver(event) for event in batch)   # stops at the first failure, keeping order
            except Exception as e:   # the database itself was unreachable
                log.warning("event relay could not read the outbox: %s", str(e)[:200])
                done = False
            if done:
                delay = self.backoff_start
                continue
            if self._stopping.wait(delay):
                return
            delay = min(delay * 2, self.backoff_cap)

    def _deliver(self, row: dict) -> bool:
        """Push one event to every subscriber; True once all acknowledged it (and the row is marked delivered)."""
        event = pb.Event(id=row["id"], type=row["type"], user_id=row["user_id"],
                         conversation_id=row["conversation_id"], created_at=row["created_at"])
        with request_id_scope(row["request_id"] or None):
            for address, stub in self._stubs:
                try:
                    call(stub.Deliver, event, self.timeout)
                except grpc.RpcError as e:
                    code = e.code().name if hasattr(e, "code") else "ERROR"
                    log.warning("event %s %s not delivered to %s (%s); will retry", row["type"], row["id"], address, code)
                    store.mark_failed(self.db, row["id"])
                    return False
            store.mark_delivered(self.db, row["id"])
            log.info("event %s %s delivered to %d subscriber(s)", row["type"], row["id"], len(self._stubs))
        return True
