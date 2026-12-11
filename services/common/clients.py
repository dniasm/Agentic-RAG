"""Shared gRPC client helpers: a channel to an address, and a unary call that carries the current request id.

The orchestrator (backend/clients.py) and a service that calls another one (the Conversation service pushing events
to the Memory service) use the same pieces, so the request id follows the work across every hop:

    channel = open_channel("localhost:50063")
    call(stub.Deliver, request, timeout=3.0)        # x-request-id metadata added when a request is being traced
"""
import grpc

from services.common import auth
from services.common.log import REQUEST_ID_HEADER, get_request_id


def open_channel(address: str) -> grpc.Channel:
    """A sync channel; it connects lazily, so no service needs to be running yet. Every call on it carries the
    service token when one is set (services/common/auth.py)."""
    channel = grpc.insecure_channel(address)
    value = auth.token()
    return grpc.intercept_channel(channel, auth.TokenClientInterceptor(value)) if value else channel


def with_request_id(metadata: tuple | None = None) -> tuple | None:
    """`metadata` plus the current request id ("-" is no request, a background job: the callee starts its own trace)."""
    rid = get_request_id()
    if rid != "-":
        return (*(metadata or ()), (REQUEST_ID_HEADER, rid))
    return metadata


def call(rpc, request, timeout: float | None, metadata: tuple | None = None):
    """Run one unary RPC with a deadline and the current request id. gRPC errors propagate as grpc.RpcError."""
    return rpc(request, timeout=timeout, metadata=with_request_id(metadata))
