# ---------------------------------------------------------------------------
# Unit tests for the central gRPC GateInterceptor and CallRegistry
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import concurrent.futures
import time
import grpc
import pytest

import mtda.constants as CONSTS
from mtda.grpc import mtda_pb2, mtda_pb2_grpc
from mtda.grpc.gate import CallRegistry, GateInterceptor
from mtda.grpc.servicer import MtdaServicer


@pytest.fixture
def grpc_gate(running_server):
    s = running_server
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    server = grpc.server(executor, interceptors=[GateInterceptor(s)])
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(s), server)
    port = server.add_insecure_port('127.0.0.1:0')
    server.start()
    channel = grpc.insecure_channel(f'127.0.0.1:{port}')
    stub = mtda_pb2_grpc.MtdaServiceStub(channel)
    yield s, stub, channel
    channel.close()
    server.stop(grace=0)
    executor.shutdown(wait=False)


def test_gate_rejects_missing_metadata(grpc_gate):
    s, stub, _ = grpc_gate
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetStatus(mtda_pb2.Empty())
    assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert exc.value.details() == "missing session token"


def test_gate_rejects_missing_token_separator(grpc_gate):
    s, stub, _ = grpc_gate
    meta = [('mtda-session', 'alice')]
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetStatus(mtda_pb2.Empty(), metadata=meta)
    assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert exc.value.details() == "missing session token"


def test_gate_rejects_empty_token(grpc_gate):
    s, stub, _ = grpc_gate
    meta = [('mtda-session', 'alice#')]
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetStatus(mtda_pb2.Empty(), metadata=meta)
    assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert exc.value.details() == "missing session token"


def test_gate_accepts_valid_token_when_unlocked(grpc_gate):
    s, stub, _ = grpc_gate
    meta = [('mtda-session', 'alice#key-alice')]
    resp = stub.TargetStatus(mtda_pb2.Empty(), metadata=meta, timeout=5)
    assert resp.status == CONSTS.POWER.OFF


def test_gate_lock_enforcement_and_permission_denied(grpc_gate):
    s, stub, _ = grpc_gate
    alice_meta = [('mtda-session', 'alice#key-alice')]
    bob_meta = [('mtda-session', 'bob#key-bob')]

    # Alice locks target with duration
    lock_resp = stub.TargetLock(mtda_pb2.TargetLockRequest(duration=10),
                                metadata=alice_meta)
    assert lock_resp.value is True

    # Check lock owner
    owner_resp = stub.TargetOwner(mtda_pb2.Empty(), metadata=alice_meta)
    assert owner_resp.has_owner is True
    assert owner_resp.owner == 'alice'
    assert 590 <= owner_resp.remaining <= 600

    # Alice with same key is allowed
    assert stub.TargetOn(mtda_pb2.Empty(), metadata=alice_meta).value is True

    # Same key with different display name is allowed
    alt_alice_meta = [('mtda-session', 'admin@host#key-alice')]
    assert stub.TargetOn(mtda_pb2.Empty(), metadata=alt_alice_meta).value is True

    # Bob with different key is rejected with PERMISSION_DENIED
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetOn(mtda_pb2.Empty(), metadata=bob_meta)
    assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert "target is locked by alice until" in exc.value.details()


def test_gate_lock_with_reason(grpc_gate):
    s, stub, _ = grpc_gate
    alice_meta = [('mtda-session', 'alice#key-alice')]
    bob_meta = [('mtda-session', 'bob#key-bob')]

    # Alice locks with duration and reason
    lock_resp = stub.TargetLock(
        mtda_pb2.TargetLockRequest(duration=15, reason='debugging test'),
        metadata=alice_meta)
    assert lock_resp.value is True

    # TargetOwner returns reason
    owner_resp = stub.TargetOwner(mtda_pb2.Empty(), metadata=alice_meta)
    assert owner_resp.has_owner is True
    assert owner_resp.owner == 'alice'
    assert owner_resp.reason == 'debugging test'

    # TargetStatus returns reason
    status_resp = stub.TargetStatus(mtda_pb2.Empty(), metadata=alice_meta)
    assert status_resp.owner == 'alice'
    assert status_resp.reason == 'debugging test'

    # Bob's denied call includes the reason in error details
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetOn(mtda_pb2.Empty(), metadata=bob_meta)
    assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert "(reason: debugging test)" in exc.value.details()


def test_gate_unlock_behavior(grpc_gate):
    s, stub, _ = grpc_gate
    alice_meta = [('mtda-session', 'alice#key-alice')]
    bob_meta = [('mtda-session', 'bob#key-bob')]

    assert stub.TargetLock(mtda_pb2.TargetLockRequest(duration=10),
                           metadata=alice_meta).value is True

    # TargetUnlock by non-owner is allowed through gate but returns False
    unlock_bob = stub.TargetUnlock(mtda_pb2.Empty(), metadata=bob_meta)
    assert unlock_bob.value is False

    # Target remains locked for Bob
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetOn(mtda_pb2.Empty(), metadata=bob_meta)
    assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED

    # Owner unlocks target
    unlock_alice = stub.TargetUnlock(mtda_pb2.Empty(), metadata=alice_meta)
    assert unlock_alice.value is True

    # Bob can now operate the target
    assert stub.TargetOn(mtda_pb2.Empty(), metadata=bob_meta).value is True


def test_gate_cancels_stream_on_lock_taken(grpc_gate):
    s, stub, _ = grpc_gate
    alice_meta = [('mtda-session', 'alice#key-alice')]
    bob_meta = [('mtda-session', 'bob#key-bob')]

    # Alice subscribes to events
    stream = stub.Subscribe(mtda_pb2.Empty(), metadata=alice_meta, timeout=5)
    try:
        # Give stream a moment to register
        time.sleep(0.05)

        # Bob locks the target
        assert stub.TargetLock(mtda_pb2.TargetLockRequest(duration=5),
                               metadata=bob_meta, timeout=5).value is True

        # Alice's stream must be cancelled
        with pytest.raises(grpc.RpcError) as exc:
            for _ in stream:
                pass
        assert exc.value.code() == grpc.StatusCode.CANCELLED
    finally:
        stream.cancel()

    # Alice's subsequent call is denied
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetOn(mtda_pb2.Empty(), metadata=alice_meta, timeout=5)
    assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert "target is locked by bob until" in exc.value.details()


def test_gate_stream_survives_unlock(grpc_gate):
    s, stub, _ = grpc_gate
    alice_meta = [('mtda-session', 'alice#key-alice')]

    # Alice subscribes to events
    stream = stub.Subscribe(mtda_pb2.Empty(), metadata=alice_meta, timeout=5)
    try:
        time.sleep(0.05)

        # Alice locks the target
        assert stub.TargetLock(mtda_pb2.TargetLockRequest(duration=5),
                               metadata=alice_meta, timeout=5).value is True

        # Alice unlocks the target
        assert stub.TargetUnlock(mtda_pb2.Empty(),
                                 metadata=alice_meta, timeout=5).value is True

        # Alice's stream must NOT be cancelled and should receive the UNLOCKED
        # event
        unlocked_seen = False
        for msg in stream:
            if b'SESSION UNLOCKED alice' in msg.data:
                unlocked_seen = True
                break
        assert unlocked_seen is True
    finally:
        stream.cancel()


def test_call_registry_cancel_and_clean():
    registry = CallRegistry()

    class FakeContext:
        def __init__(self):
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    c1 = FakeContext()
    c2 = FakeContext()
    c3 = FakeContext()

    registry.register('alice#k1', c1)
    registry.register('bob#k1', c2)
    registry.register('charlie#k2', c3)

    # Cancel key != k1
    cancelled = registry.cancel(lambda k: k != 'k1')
    assert cancelled == 1
    assert not c1.cancelled
    assert not c2.cancelled
    assert c3.cancelled

    registry.unregister(c1)
    registry.unregister(c2)
    registry.unregister(c3)
    cancelled = registry.cancel(lambda k: True)
    assert cancelled == 0


def test_remote_console_through_gate(grpc_gate):
    s, stub, channel = grpc_gate
    target = channel._channel.target().decode('utf-8')
    if target.startswith('dns:///'):
        target = target[len('dns:///'):]
    elif target.startswith('dns:'):
        target = target[len('dns:'):]
    host, port = target.rsplit(':', 1)
    from mtda.console.remote import RemoteConsole

    class TestScreen:
        def __init__(self):
            self.events = []

        def print(self, data):
            pass

        def on_event(self, event):
            self.events.append(event)

    screen = TestScreen()
    rc = RemoteConsole(host, int(port), screen)
    rc.start()
    try:
        time.sleep(0.1)
        s.notify('TEST', 'hello world')
        deadline = time.time() + 2
        while time.time() < deadline and 'TEST hello world' not in screen.events:
            time.sleep(0.05)
        assert 'TEST hello world' in screen.events
    finally:
        rc.stop()
