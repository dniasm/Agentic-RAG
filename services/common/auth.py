"""The shared service token: what stops anything that can reach a service's port from reading every user's data.

The services take the user id they are given on trust, so the port itself must be closed to anyone but the
orchestrator and the other services. Every client channel (services/common/clients.py) sends SERVICE_TOKEN as
x-service-token metadata, and every server (services/common/server.py) refuses a call without it (UNAUTHENTICATED).
The grpc.health.v1 service stays open: it only says whether the service is up, and container health checks use it.

Without a token a service only listens on a loopback address: binding 0.0.0.0 (a container, another host) with no
token is refused at startup, so "safe because it's localhost" can't quietly stop being true.
"""
import hmac
import ipaddress

import grpc

from backend.config.settings import settings

TOKEN_HEADER = "x-service-token"
OPEN_PREFIX = "/grpc.health.v1.Health/"


def token() -> str:
    return settings.service_token.strip()


def is_loopback(address: str) -> bool:
    """Is the host of "host:port" (or "[v6]:port") a loopback address?"""
    host = address.rsplit(":", 1)[0].strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_can_listen(address: str) -> None:
    if not token() and not is_loopback(address):
        raise RuntimeError(f"SERVICE_TOKEN must be set to listen on {address}: without it the service only "
                           f"listens on localhost")


def valid(metadata) -> bool:
    expected = token()
    if not expected:
        return True
    given = next((v for k, v in (metadata or ()) if k == TOKEN_HEADER and isinstance(v, str)), "")
    return hmac.compare_digest(given.encode(), expected.encode())


class TokenServerInterceptor(grpc.aio.ServerInterceptor):
    """Refuse a call without the service token (when one is set); the health service stays open."""

    async def intercept_service(self, continuation, handler_call_details):
        handler = await continuation(handler_call_details)
        if (handler is None or handler_call_details.method.startswith(OPEN_PREFIX)
                or valid(handler_call_details.invocation_metadata)):
            return handler

        async def deny(context):
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "missing or wrong service token")

        async def unary(request, context):
            await deny(context)

        async def stream(request, context):
            await deny(context)
            yield  # pragma: no cover  (makes this an async generator, as a streaming handler must be)

        if handler.response_streaming:
            make = grpc.stream_stream_rpc_method_handler if handler.request_streaming else grpc.unary_stream_rpc_method_handler
            return make(stream, handler.request_deserializer, handler.response_serializer)
        make = grpc.stream_unary_rpc_method_handler if handler.request_streaming else grpc.unary_unary_rpc_method_handler
        return make(unary, handler.request_deserializer, handler.response_serializer)


class _Details(grpc.ClientCallDetails):
    def __init__(self, details, metadata):
        self.method = details.method
        self.timeout = details.timeout
        self.metadata = metadata
        self.credentials = details.credentials
        self.wait_for_ready = getattr(details, "wait_for_ready", None)
        self.compression = getattr(details, "compression", None)


class TokenClientInterceptor(grpc.UnaryUnaryClientInterceptor, grpc.UnaryStreamClientInterceptor,
                             grpc.StreamUnaryClientInterceptor, grpc.StreamStreamClientInterceptor):
    """Add the service token to every call on a channel, whatever kind it is."""

    def __init__(self, value: str):
        self.value = value

    def _with_token(self, details):
        return _Details(details, (*(details.metadata or ()), (TOKEN_HEADER, self.value)))

    def intercept_unary_unary(self, continuation, details, request):
        return continuation(self._with_token(details), request)

    def intercept_unary_stream(self, continuation, details, request):
        return continuation(self._with_token(details), request)

    def intercept_stream_unary(self, continuation, details, request_iterator):
        return continuation(self._with_token(details), request_iterator)

    def intercept_stream_stream(self, continuation, details, request_iterator):
        return continuation(self._with_token(details), request_iterator)
