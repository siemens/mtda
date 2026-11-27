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
import contextlib
import time
import grpc
import pytest

import mtda.constants as CONSTS
from mtda.access import KeyRequired
from mtda.utils import lock_from_metadata
from mtda.grpc import mtda_pb2, mtda_pb2_grpc
from mtda.grpc.gate import CallRegistry, GateInterceptor, _SessionContext
from mtda.grpc.servicer import MtdaServicer
from mtda.session_id import Session


@contextlib.contextmanager
def _serve_gate(s):
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=8)
    server = grpc.server(executor, interceptors=[GateInterceptor(s)])
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(s), server)
    port = server.add_insecure_port('127.0.0.1:0')
    server.start()
    channel = grpc.insecure_channel(f'127.0.0.1:{port}')
    stub = mtda_pb2_grpc.MtdaServiceStub(channel)
    try:
        yield s, stub, channel
    finally:
        channel.close()
        server.stop(grace=0)
        executor.shutdown(wait=False)


@pytest.fixture
def grpc_gate(running_server):
    with _serve_gate(running_server) as gate:
        yield gate


@pytest.fixture
def proxy_gate(running_server, monkeypatch):
    """Gate of an agent configured with trust_proxy_identity: warnings
    issued by the agent are recorded in s.warnings."""
    s = running_server
    monkeypatch.setattr(s, 'trust_proxy_identity', True, raising=False)
    s.warnings = []
    monkeypatch.setattr(s, 'warn', s.warnings.append)
    with _serve_gate(s) as gate:
        yield gate


def test_gate_rejects_missing_metadata(grpc_gate):
    s, stub, _ = grpc_gate
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetStatus(mtda_pb2.Empty())
    assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert exc.value.details() == "missing session token"


@pytest.fixture
def seen_sessions(running_server, monkeypatch):
    """Sessions TargetStatus is called with by the servicer (in their
    published form)."""
    s = running_server
    seen = []
    status = s.target_status

    def target_status(session=None, **kwargs):
        assert isinstance(session, Session)
        seen.append(str(session))
        return status(session=session, **kwargs)

    monkeypatch.setattr(s, 'target_status', target_status)
    return seen


@pytest.mark.parametrize('raw', ['alice', 'alice#', 'alice#default'])
def test_gate_anonymous_session(grpc_gate, seen_sessions, raw):
    """Callers without a key (or with the default one) are anonymous."""
    s, stub, _ = grpc_gate
    meta = [('mtda-session', raw)]
    resp = stub.TargetStatus(mtda_pb2.Empty(), metadata=meta, timeout=5)
    assert resp.status == CONSTS.POWER.OFF
    assert seen_sessions == [f'alice#{CONSTS.SESSION.ANONYMOUS}']


def test_gate_hashes_session_key(grpc_gate, seen_sessions):
    s, stub, _ = grpc_gate
    for raw in ('alice#key-alice', 'admin@host#key-alice', 'bob#key-bob'):
        stub.TargetStatus(mtda_pb2.Empty(), metadata=[('mtda-session', raw)],
                          timeout=5)
    alice, admin, bob = seen_sessions
    assert alice == str(s.sessions.get_session('alice#key-alice'))
    name, key = alice.split('#')
    assert name == 'alice'
    assert len(key) == 16 and int(key, 16) >= 0
    assert 'key-alice' not in alice
    # the same key from another name yields the same key, other keys not
    assert admin == f'admin@host#{key}'
    assert bob.split('#')[1] != key


def test_gate_events_do_not_reveal_keys(grpc_gate):
    s, stub, _ = grpc_gate
    q = s.subscribe(topics=['EVT'])
    try:
        meta = [('mtda-session', 'alice#key-alice')]
        assert stub.TargetLock(mtda_pb2.TargetLockRequest(duration=5),
                               metadata=meta, timeout=5).value is True
        assert stub.TargetUnlock(mtda_pb2.Empty(), metadata=meta,
                                 timeout=5).value is True
        s.sessions.check()
        events = []
        while not q.empty():
            events.append(q.get()[1].decode('utf-8'))
    finally:
        s.unsubscribe(q)
    session = s.sessions.get_session('alice#key-alice')
    assert f'SESSION ACTIVE {session}' in events
    assert 'SESSION LOCKED alice' in events
    assert not [e for e in events if 'key-alice' in e]


CAROL_CERT = ('x-forwarded-tls-client-cert-info',
              'Subject%3D%22CN%3Dcarol%2CO%3DExample%22')


def test_gate_proxy_identity(proxy_gate, seen_sessions):
    """With trust_proxy_identity (set on the agent), the name comes from
    the client certificate and the key is still hashed."""
    s, stub, _ = proxy_gate
    stub.TargetStatus(mtda_pb2.Empty(),
                      metadata=[('mtda-session', 'alice#key-alice'),
                                CAROL_CERT],
                      timeout=5)
    key = s.sessions.get_session('alice#key-alice').key_id
    assert seen_sessions == [f'cert:carol#{key}']
    assert s.warnings == []


def test_gate_proxy_identity_missing(proxy_gate, seen_sessions):
    """Without a certificate identity forwarded by the proxy, the name
    given by the client is marked as unverified and a warning issued
    (once)."""
    s, stub, _ = proxy_gate
    for _ in range(2):
        stub.TargetStatus(mtda_pb2.Empty(),
                          metadata=[('mtda-session', 'alice#key-alice')],
                          timeout=5)
    key = s.sessions.get_session('alice#key-alice').key_id
    assert seen_sessions == [f'unverified:alice#{key}'] * 2
    assert len(s.warnings) == 1
    assert 'x-forwarded-tls-client-cert-info' in s.warnings[0]
    assert "'unverified:alice'" in s.warnings[0]


@pytest.fixture
def registered(running_server, monkeypatch):
    """Sessions the gate registers the calls with."""
    registry = running_server.call_registry
    seen = []
    register = registry.register

    def record(session, context):
        seen.append(session)
        return register(session, context)

    monkeypatch.setattr(registry, 'register', record)
    return seen


def test_gate_registers_session(grpc_gate, registered):
    s, stub, _ = grpc_gate
    stub.TargetStatus(mtda_pb2.Empty(),
                      metadata=[('mtda-session', 'alice#key-alice')],
                      timeout=5)
    assert registered == [s.sessions.get_session('alice#key-alice')]
    assert registered[0].verified is False


def test_gate_proxy_identity_verified(proxy_gate, registered):
    """Only sessions named after a forwarded identity are verified."""
    s, stub, _ = proxy_gate
    stub.TargetStatus(mtda_pb2.Empty(),
                      metadata=[('mtda-session', 'alice#key-alice'),
                                CAROL_CERT],
                      timeout=5)
    stub.TargetStatus(mtda_pb2.Empty(),
                      metadata=[('mtda-session', 'alice#key-alice')],
                      timeout=5)
    carol, alice = registered
    assert carol.name == 'cert:carol' and carol.verified is True
    assert alice.name == 'unverified:alice' and alice.verified is False
    assert carol.key_id == alice.key_id


def test_gate_proxy_identity_not_forgeable(proxy_gate, seen_sessions):
    """A caller without a forwarded identity may not pass for a
    certificate identity by naming itself after one."""
    s, stub, _ = proxy_gate
    stub.TargetStatus(mtda_pb2.Empty(),
                      metadata=[('mtda-session', 'cert:carol#key-alice')],
                      timeout=5)
    assert seen_sessions[0].startswith('unverified:cert:carol#')


def test_gate_proxy_identity_header(running_server, seen_sessions,
                                    monkeypatch):
    """The header carrying the identity is set by identity_header."""
    s = running_server
    monkeypatch.setattr(s, 'trust_proxy_identity', True, raising=False)
    monkeypatch.setattr(s, 'identity_header', 'X-Client-Cert',
                        raising=False)
    with _serve_gate(s) as (_, stub, _):
        stub.TargetStatus(mtda_pb2.Empty(),
                          metadata=[('mtda-session', 'alice#key-alice'),
                                    ('x-client-cert', 'Subject="CN=dave"')],
                          timeout=5)
    assert seen_sessions[0].startswith('cert:dave#')


def test_gate_proxy_identity_disabled(grpc_gate, seen_sessions):
    """The certificate identity is ignored unless trusted."""
    s, stub, _ = grpc_gate
    stub.TargetStatus(mtda_pb2.Empty(),
                      metadata=[('mtda-session', 'alice#key-alice'),
                                CAROL_CERT],
                      timeout=5)
    assert seen_sessions[0].startswith('alice#')


def test_gate_owner_mine_with_proxy_identity(proxy_gate):
    """TargetOwner tells the caller whether it holds the lock from its
    key, the owner being named after the certificate."""
    s, stub, _ = proxy_gate
    alice = [('mtda-session', 'alice@laptop#key-alice'), CAROL_CERT]
    assert stub.TargetLock(mtda_pb2.TargetLockRequest(duration=5),
                           metadata=alice, timeout=5).value is True
    resp = stub.TargetOwner(mtda_pb2.Empty(), metadata=alice, timeout=5)
    assert resp.has_owner is True
    assert resp.owner == 'cert:carol'
    assert resp.mine is True


def test_session_context_delegates():
    class Context:
        def __init__(self):
            self.calls = []

        def is_active(self):
            return True

        def abort(self, code, details):
            self.calls.append(('abort', code, details))

        def cancel(self):
            self.calls.append('cancel')

        def invocation_metadata(self):
            return (('mtda-session', 'alice#key-alice'),)

    inner = Context()
    session = Session('alice', '0123456789abcdef')
    context = _SessionContext(inner, session)
    assert context.mtda_session is session
    assert context.is_active() is True
    assert context.invocation_metadata() == inner.invocation_metadata()
    context.abort(grpc.StatusCode.INTERNAL, 'boom')
    context.cancel()
    assert inner.calls == [('abort', grpc.StatusCode.INTERNAL, 'boom'),
                           'cancel']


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
    assert owner_resp.mine is True

    # Alice with same key is allowed
    assert stub.TargetOn(mtda_pb2.Empty(), metadata=alice_meta).value is True

    # Same key with different display name is allowed
    alt_alice_meta = [('mtda-session', 'admin@host#key-alice')]
    assert stub.TargetOn(mtda_pb2.Empty(), metadata=alt_alice_meta).value is True

    # Bob with different key is rejected with PERMISSION_DENIED
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetOn(mtda_pb2.Empty(), metadata=bob_meta)
    assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert "target is locked by alice (10 minutes remaining)" == \
        exc.value.details()
    lock = lock_from_metadata(exc.value.trailing_metadata())
    assert lock['owner'] == 'alice' and lock['reason'] is None
    assert 590 <= lock['remaining'] <= 600


@pytest.mark.parametrize('force', [False, True])
def test_gate_anonymous_lock_denied(grpc_gate, force):
    s, stub, _ = grpc_gate
    meta = [('mtda-session', 'alice#default')]
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetLock(mtda_pb2.TargetLockRequest(force=force),
                        metadata=meta, timeout=5)
    assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
    assert exc.value.details() == KeyRequired.MESSAGE
    assert s.target_locked() is False


def test_gate_lock_refused_while_in_use(grpc_gate):
    s, stub, _ = grpc_gate
    alice_meta = [('mtda-session', 'alice#key-alice')]
    bob_meta = [('mtda-session', 'bob#key-bob')]

    # Alice uses the target
    assert stub.TargetLocked(mtda_pb2.Empty(), metadata=alice_meta,
                             timeout=5).value is False

    # Bob may not lock it unless he forces it
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetLock(mtda_pb2.TargetLockRequest(), metadata=bob_meta,
                        timeout=5)
    assert exc.value.code() == grpc.StatusCode.FAILED_PRECONDITION
    assert 'target in use by alice (active' in exc.value.details()
    assert 'key-alice' not in exc.value.details()
    assert s.target_locked() is False

    assert stub.TargetLock(mtda_pb2.TargetLockRequest(force=True),
                           metadata=bob_meta, timeout=5).value is True
    assert s.state.lock.owner.name == 'bob'

    # Alice cannot take the lock over, even with force (the gate refuses
    # her calls while Bob holds the lock)
    for force in (False, True):
        with pytest.raises(grpc.RpcError) as exc:
            stub.TargetLock(mtda_pb2.TargetLockRequest(force=force),
                            metadata=alice_meta, timeout=5)
        assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED
        assert s.state.lock.owner.name == 'bob'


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
    assert "reason: debugging test)" in exc.value.details()


def test_gate_owner_allowed_for_other_key(grpc_gate):
    """Querying the lock owner is permitted to every key while the target
    is locked."""
    s, stub, _ = grpc_gate
    alice_meta = [('mtda-session', 'alice#key-alice')]
    bob_meta = [('mtda-session', 'bob#key-bob')]

    assert stub.TargetLock(
        mtda_pb2.TargetLockRequest(duration=10, reason='debugging test'),
        metadata=alice_meta, timeout=5).value is True

    resp = stub.TargetOwner(mtda_pb2.Empty(), metadata=bob_meta, timeout=5)
    assert resp.has_owner is True
    assert resp.owner == 'alice'
    assert resp.mine is False
    assert resp.reason == 'debugging test'
    assert 590 <= resp.remaining <= 600

    # Read-only queries are permitted too
    assert stub.TargetLocked(mtda_pb2.Empty(), metadata=bob_meta,
                             timeout=5).value is True
    stub.TargetStatus(mtda_pb2.Empty(), metadata=bob_meta, timeout=5)
    stub.AgentStatus(mtda_pb2.Empty(), metadata=bob_meta, timeout=5)
    stub.AgentSystem(mtda_pb2.Empty(), metadata=bob_meta, timeout=5)

    # Other operations stay rejected
    with pytest.raises(grpc.RpcError) as exc:
        stub.TargetOn(mtda_pb2.Empty(), metadata=bob_meta, timeout=5)
    assert exc.value.code() == grpc.StatusCode.PERMISSION_DENIED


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

        # Bob locks the target (taking it over from Alice who just
        # subscribed)
        assert stub.TargetLock(mtda_pb2.TargetLockRequest(duration=5,
                                                          force=True),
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
    assert exc.value.details().startswith("target is locked by bob (")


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

    registry.register(Session('alice', 'k1'), c1)
    registry.register(Session('bob', 'k1'), c2)
    registry.register(Session('charlie', 'k2'), c3)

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
