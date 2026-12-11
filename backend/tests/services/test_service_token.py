"""The shared service token (services/common/auth.py): with SERVICE_TOKEN set, a call without it (or with a wrong one)
is refused whatever its kind, open_channel's calls carry it, the health check stays open, and a service won't listen
beyond localhost without a token."""
import grpc
import pytest
from grpc_health.v1 import health_pb2, health_pb2_grpc

from agentic_rag_proto import user_pb2 as pb
from agentic_rag_proto import user_pb2_grpc as pb_grpc
from backend.config.settings import settings
from services.common import auth
from services.common.clients import open_channel
from services.common.inprocess import RunningService
from services.common.server import Service
from services.user import db as user_store
from services.user.server import build_service

TOKEN = "a-long-random-test-token"


async def _unary(request, context):
    return request


async def _unary_stream(request, context):
    yield request
    yield request


async def _stream_unary(requests, context):
    return b"".join([r async for r in requests])


async def _stream_stream(requests, context):
    async for r in requests:
        yield r


def _echo() -> Service:
    service = Service("echo")
    service.server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler("t.Echo", {
        "U": grpc.unary_unary_rpc_method_handler(_unary),
        "US": grpc.unary_stream_rpc_method_handler(_unary_stream),
        "SU": grpc.stream_unary_rpc_method_handler(_stream_unary),
        "SS": grpc.stream_stream_rpc_method_handler(_stream_stream),
    }),))
    return service


def _calls(channel):
    """One call of each kind; each returns the bytes it got back."""
    return {
        "U": lambda: channel.unary_unary("/t.Echo/U")(b"a", timeout=5),
        "US": lambda: b"".join(channel.unary_stream("/t.Echo/US")(b"a", timeout=5)),
        "SU": lambda: channel.stream_unary("/t.Echo/SU")(iter([b"a", b"b"]), timeout=5),
        "SS": lambda: b"".join(channel.stream_stream("/t.Echo/SS")(iter([b"a", b"b"]), timeout=5)),
    }


@pytest.fixture
def echo(monkeypatch):
    monkeypatch.setattr(settings, "service_token", TOKEN)
    service = RunningService(_echo).start()
    yield service
    service.stop()


@pytest.mark.parametrize("kind", ["U", "US", "SU", "SS"])
def test_a_call_without_the_token_is_refused(echo, kind):
    with grpc.insecure_channel(echo.address) as channel:
        with pytest.raises(grpc.RpcError) as e:
            _calls(channel)[kind]()
    assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED


@pytest.mark.parametrize("kind", ["U", "US", "SU", "SS"])
def test_a_wrong_token_is_refused(echo, kind):
    with grpc.intercept_channel(grpc.insecure_channel(echo.address), auth.TokenClientInterceptor("wrong")) as channel:
        with pytest.raises(grpc.RpcError) as e:
            _calls(channel)[kind]()
    assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED


def test_open_channel_sends_the_token_on_every_kind_of_call(echo):
    with open_channel(echo.address) as channel:
        assert {kind: call() for kind, call in _calls(channel).items()} == \
            {"U": b"a", "US": b"aa", "SU": b"ab", "SS": b"ab"}


def test_the_health_check_stays_open(echo):
    with grpc.insecure_channel(echo.address) as channel:
        reply = health_pb2_grpc.HealthStub(channel).Check(health_pb2.HealthCheckRequest(), timeout=5)
    assert reply.status == health_pb2.HealthCheckResponse.SERVING


def test_without_a_token_nothing_is_asked_for(monkeypatch):
    monkeypatch.setattr(settings, "service_token", "")
    service = RunningService(_echo).start()
    try:
        with grpc.insecure_channel(service.address) as channel:
            assert _calls(channel)["U"]() == b"a"
    finally:
        service.stop()


@pytest.mark.parametrize("address", ["0.0.0.0:0", "[::]:0", "10.0.0.5:0", "user:50061"])
def test_a_service_wont_listen_beyond_localhost_without_a_token(monkeypatch, address):
    monkeypatch.setattr(settings, "service_token", "")
    with pytest.raises(RuntimeError, match="SERVICE_TOKEN"):
        auth.check_can_listen(address)
    monkeypatch.setattr(settings, "service_token", TOKEN)
    auth.check_can_listen(address)   # with one it may


@pytest.mark.parametrize("address", ["localhost:0", "127.0.0.1:50061", "[::1]:0"])
def test_localhost_needs_no_token(monkeypatch, address):
    monkeypatch.setattr(settings, "service_token", "")
    auth.check_can_listen(address)


def test_a_real_service_reads_nothing_without_the_token(monkeypatch, make_db):
    """The User service, as the orchestrator reaches it: refused without the token, served with it."""
    monkeypatch.setattr(settings, "service_token", TOKEN)
    db = make_db(user_store, "user")
    service = RunningService(lambda: build_service(db)).start()
    try:
        with grpc.insecure_channel(service.address) as channel:
            with pytest.raises(grpc.RpcError) as e:
                pb_grpc.UserServiceStub(channel).CountUsers(pb.CountUsersRequest(), timeout=5)
            assert e.value.code() == grpc.StatusCode.UNAUTHENTICATED
        with open_channel(service.address) as channel:
            pb_grpc.UserServiceStub(channel).CountUsers(pb.CountUsersRequest(), timeout=5)
    finally:
        service.stop()
