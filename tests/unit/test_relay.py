# ---------------------------------------------------------------------------
# Unit tests for the gRPC socket relay (_SocketRelay)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

from dataclasses import dataclass
import time
from typing import Any, Callable

import pytest
from conftest import FakeTunnel, RelayContext, Requests

from mtda.grpc import mtda_pb2

OWNER = 'owner'


@dataclass(frozen=True)
class RelaySpec:
    rpc: str
    agent_method: str
    message_cls: Any
    control_cls: Any
    open_msg: Callable[[], Any]
    data_msg: Callable[[bytes], Any]
    expected_open: list
    patch_open: Callable[[list, FakeTunnel], Any]


SPECS = {
    'nbd': RelaySpec(
        rpc='StorageNbd',
        agent_method='storage_export',
        message_cls=mtda_pb2.NbdMessage,
        control_cls=mtda_pb2.NbdControl,
        open_msg=lambda: mtda_pb2.NbdMessage(
            open=mtda_pb2.NbdOpen(name='data', readonly=True)),
        data_msg=lambda data: mtda_pb2.NbdMessage(data=data),
        expected_open=[(True, OWNER, 'data')],
        patch_open=lambda opened, tunnel: (
            lambda readonly, session=None, name=None:
            opened.append((readonly, session, name)) or tunnel),
    ),
    'video': RelaySpec(
        rpc='VideoTunnel',
        agent_method='video_tunnel',
        message_cls=mtda_pb2.VideoTunnelMessage,
        control_cls=mtda_pb2.VideoControl,
        open_msg=lambda: mtda_pb2.VideoTunnelMessage(
            open=mtda_pb2.VideoOpen()),
        data_msg=lambda data: mtda_pb2.VideoTunnelMessage(data=data),
        expected_open=[OWNER],
        patch_open=lambda opened, tunnel: (
            lambda session=None: opened.append(session) or tunnel),
    ),
}


@pytest.fixture(params=list(SPECS))
def spec(request):
    return SPECS[request.param]


@pytest.fixture
def relay(spec, make_server, monkeypatch):
    """Bidirectional tunnel call of OWNER relayed through a FakeTunnel."""
    from mtda.grpc.servicer import MtdaServicer
    s = make_server()
    tunnel = FakeTunnel()
    opened = []
    monkeypatch.setattr(s, spec.agent_method, spec.patch_open(opened, tunnel))
    requests = Requests(spec.open_msg())
    context = RelayContext()
    responses = getattr(MtdaServicer(s), spec.rpc)(requests, context)
    try:
        first = next(responses)
        assert first.control.type == spec.control_cls.READY
        assert opened == spec.expected_open
        yield spec, tunnel, requests, context, responses
    finally:
        context.cancel()
        requests.end()
        responses.close()
        tunnel.close()
        tunnel.peer.close()


def test_relay_data(relay):
    spec, tunnel, requests, context, responses = relay
    requests.put(spec.data_msg(b'request'))
    assert tunnel.peer.recv(100) == b'request'
    tunnel.peer.sendall(b'reply')
    msg = next(responses)
    assert isinstance(msg, spec.message_cls)
    assert msg.data == b'reply'


def test_relay_queue_bounded(spec, make_server, monkeypatch):
    """The agent socket is not read faster than the client gets its data."""
    from mtda.grpc import servicer
    monkeypatch.setattr(servicer._SocketRelay, 'QUEUE_SIZE', 2)
    relays = []
    init = servicer._SocketRelay.__init__

    def capture(self, *args, **kwargs):
        init(self, *args, **kwargs)
        relays.append(self)

    monkeypatch.setattr(servicer._SocketRelay, '__init__', capture)
    s = make_server()
    tunnel = FakeTunnel()
    monkeypatch.setattr(s, spec.agent_method, spec.patch_open([], tunnel))
    requests = Requests(spec.open_msg())
    context = RelayContext()
    responses = getattr(servicer.MtdaServicer(s), spec.rpc)(requests, context)
    try:
        assert next(responses).control.type == spec.control_cls.READY
        queued = relays[0].queue

        def wait_queued(count):
            deadline = time.monotonic() + 5
            while queued.qsize() < count and time.monotonic() < deadline:
                time.sleep(0.01)
            return queued.qsize()

        for i in range(2):
            tunnel.peer.sendall(bytes([i]) * 4)
            assert wait_queued(i + 1) == i + 1
        tunnel.peer.sendall(b'\x02' * 4)
        time.sleep(0.2)
        tunnel.peer.sendall(b'\x03' * 4)
        time.sleep(0.2)
        assert queued.qsize() == 2
        assert [next(responses).data for _ in range(4)] == \
            [bytes([i]) * 4 for i in range(4)]
    finally:
        context.cancel()
        requests.end()
        responses.close()
        tunnel.close()
        tunnel.peer.close()


@pytest.mark.parametrize('spec', ['video'], indirect=True)
def test_relay_release_request(relay):
    spec, tunnel, requests, context, responses = relay
    tunnel.release('agent stopped')
    msg = next(responses)
    assert msg.control.type == spec.control_cls.RELEASE_REQUESTED
    assert msg.control.message == 'agent stopped'


@pytest.mark.parametrize('spec', ['video'], indirect=True)
def test_relay_release_request_before_end(relay):
    """A tunnel closed at once: the request to release it is sent before
    the stream ends (only the video tunnel is asked to be released)."""
    spec, tunnel, requests, context, responses = relay
    tunnel.release('agent stopped')
    tunnel.peer.close()
    messages = list(responses)
    assert [(m.control.type, m.control.message) for m in messages] == [
        (spec.control_cls.RELEASE_REQUESTED, 'agent stopped')]
    assert tunnel.closed.is_set()


@pytest.mark.parametrize('spec', ['video'], indirect=True)
def test_relay_release_request_after_socket_closed(relay):
    spec, tunnel, requests, context, responses = relay
    tunnel.peer.close()
    time.sleep(0.2)
    tunnel.release('agent stopped')
    messages = list(responses)
    assert [m.control.message for m in messages] == ['agent stopped']


def test_relay_ends_with_client(relay):
    spec, tunnel, requests, context, responses = relay
    requests.end()
    assert tunnel.peer.recv(100) == b''
    tunnel.peer.close()
    assert list(responses) == []
    assert tunnel.closed.is_set()


def test_relay_ends_when_cancelled(relay):
    spec, tunnel, requests, context, responses = relay
    context.cancel()
    assert list(responses) == []
    assert tunnel.closed.is_set()


def test_relay_pings_session(relay, monkeypatch):
    from mtda.grpc import servicer
    spec, tunnel, requests, context, responses = relay
    monkeypatch.setattr(servicer._SocketRelay, 'PING_INTERVAL', -1)
    tunnel.peer.sendall(b'x')
    next(responses)
    assert tunnel.pings > 0


def test_relay_requires_open(spec, make_server):
    from mtda.grpc.servicer import MtdaServicer
    responses = getattr(MtdaServicer(make_server()), spec.rpc)(
        Requests(spec.data_msg(b'x')), RelayContext())
    try:
        with pytest.raises(RuntimeError, match='opened first'):
            next(responses)
    finally:
        responses.close()
