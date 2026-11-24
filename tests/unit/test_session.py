# ---------------------------------------------------------------------------
# Unit tests for mtda.session.SessionManager
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import threading

import pytest

import mtda.constants as CONSTS
import mtda.session
from mtda.session import SessionManager
from mtda.session_id import Session

SESSION_TIMEOUT = 120
# sessions without a key (anonymous)
ALICE = Session('alice')
BOB = Session('bob')


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Recorder:
    """Records the callbacks of the sessions (as the event strings the
    agent publishes)."""

    def __init__(self, manager=None):
        self.events = []
        self.ticks = 0
        if manager is not None:
            self.subscription = manager.subscribe(**self.callbacks())

    def callbacks(self):
        return dict(
            on_active=lambda s: self.events.append(
                f'{CONSTS.SESSION.ACTIVE} {s}'),
            on_inactive=lambda s: self.events.append(
                f'{CONSTS.SESSION.INACTIVE} {s}'),
            on_none=lambda: self.events.append(CONSTS.SESSION.NONE),
            on_running=lambda: self.events.append(CONSTS.SESSION.RUNNING),
            on_tick=self.tick)

    def tick(self):
        self.ticks += 1


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(mtda.session.time, 'monotonic', c)
    return c


@pytest.fixture
def manager(clock):
    return SessionManager(SESSION_TIMEOUT)


@pytest.fixture
def recorder(manager):
    return Recorder(manager)


def visit(manager, session):
    """Ping session and check the sessions."""
    manager.ping(session)
    manager.check()


def test_new_session_is_announced(manager, recorder):
    visit(manager, ALICE)
    assert recorder.events == [f'{CONSTS.SESSION.ACTIVE} {ALICE}',
                               CONSTS.SESSION.RUNNING]


def test_known_session_is_not_announced_twice(manager, recorder):
    visit(manager, ALICE)
    recorder.events.clear()
    visit(manager, ALICE)
    assert f'{CONSTS.SESSION.ACTIVE} {ALICE}' not in recorder.events


def test_running_not_repeated_within_interval(manager, recorder, clock):
    visit(manager, ALICE)
    recorder.events.clear()
    clock.advance(CONSTS.SESSION.RUNNING_INTERVAL - 1)
    manager.check()
    assert recorder.events == []
    clock.advance(1)
    manager.check()
    assert recorder.events == [CONSTS.SESSION.RUNNING]


def test_multiple_sessions(manager, recorder):
    visit(manager, ALICE)
    visit(manager, BOB)
    assert f'{CONSTS.SESSION.ACTIVE} {ALICE}' in recorder.events
    assert f'{CONSTS.SESSION.ACTIVE} {BOB}' in recorder.events


def test_idle_session_expires(manager, recorder, clock):
    visit(manager, ALICE)
    recorder.events.clear()
    clock.advance(SESSION_TIMEOUT + 1)
    manager.check()
    assert recorder.events == [f'{CONSTS.SESSION.INACTIVE} {ALICE}',
                               CONSTS.SESSION.NONE]


def test_ping_keeps_session_alive(manager, recorder, clock):
    visit(manager, ALICE)
    clock.advance(SESSION_TIMEOUT - 1)
    manager.ping(ALICE)
    clock.advance(SESSION_TIMEOUT - 1)
    recorder.events.clear()
    manager.check()
    assert f'{CONSTS.SESSION.INACTIVE} {ALICE}' not in recorder.events


def test_none_only_sent_when_last_session_leaves(manager, recorder, clock):
    visit(manager, ALICE)
    clock.advance(SESSION_TIMEOUT / 2)
    visit(manager, BOB)
    clock.advance(SESSION_TIMEOUT / 2 + 1)
    recorder.events.clear()
    manager.check()
    assert f'{CONSTS.SESSION.INACTIVE} {ALICE}' in recorder.events
    assert CONSTS.SESSION.NONE not in recorder.events


def test_set_timeout_shortens_sessions(manager, recorder, clock):
    visit(manager, ALICE)
    previous = manager.set_timeout(10)
    assert previous == SESSION_TIMEOUT
    assert manager.timeout == 10
    clock.advance(11)
    recorder.events.clear()
    manager.check()
    assert f'{CONSTS.SESSION.INACTIVE} {ALICE}' in recorder.events


def test_set_timeout_clamped(manager):
    assert manager.set_timeout(1) == SESSION_TIMEOUT
    assert manager.timeout == CONSTS.SESSION.MIN_TIMEOUT


def test_set_timeout_does_not_ping(manager, recorder):
    manager.set_timeout(30)
    manager.check()
    assert recorder.events == []


def test_tick_after_session_callbacks(manager):
    calls = []
    manager.subscribe(on_active=lambda s: calls.append('active'),
                      on_running=lambda: calls.append('running'),
                      on_tick=lambda: calls.append('tick'))
    manager.check()
    assert calls == ['tick']
    calls.clear()
    visit(manager, ALICE)
    assert calls == ['active', 'running', 'tick']


def test_callbacks_in_subscription_order(manager):
    calls = []
    manager.subscribe(on_active=lambda s: calls.append(('a', 'active')),
                      on_running=lambda: calls.append(('a', 'running')))
    manager.subscribe(on_active=lambda s: calls.append(('b', 'active')),
                      on_tick=lambda: calls.append(('b', 'tick')))
    visit(manager, ALICE)
    assert calls == [('a', 'active'), ('b', 'active'), ('a', 'running'),
                     ('b', 'tick')]


def test_failing_callback_does_not_stop_others(clock):
    messages = []
    manager = SessionManager(SESSION_TIMEOUT,
                             debug=lambda level, msg: messages.append(msg))

    def fail(session):
        raise RuntimeError('boom')

    manager.subscribe(on_active=fail)
    recorder = Recorder(manager)
    visit(manager, ALICE)
    assert f'{CONSTS.SESSION.ACTIVE} {ALICE}' in recorder.events
    assert recorder.ticks == 1
    assert any('boom' in m for m in messages)


def test_cancelled_subscription_not_called(manager, recorder):
    recorder.subscription.cancel()
    recorder.subscription.cancel()
    visit(manager, ALICE)
    assert recorder.events == []
    assert recorder.ticks == 0
    assert manager._subscriptions == []


def test_callbacks_called_outside_of_lock(manager):
    """Callbacks may use the manager (e.g. active_sessions())."""
    seen = []
    manager.subscribe(on_active=lambda s: seen.append(
        manager.active_sessions()))
    visit(manager, ALICE)
    assert [s for s, _ in seen[0]] == [ALICE]


def test_ping_announced_by_next_check(manager, recorder):
    manager.ping(ALICE)
    assert recorder.events == []
    manager.check()
    assert f'{CONSTS.SESSION.ACTIVE} {ALICE}' in recorder.events
    recorder.events.clear()
    visit(manager, ALICE)
    assert f'{CONSTS.SESSION.ACTIVE} {ALICE}' not in recorder.events


def test_ping_does_not_check_sessions(manager, recorder, clock):
    """Only check() (the timer of the manager) reports inactive sessions:
    operations pinging their session may have reserved resources."""
    visit(manager, ALICE)
    clock.advance(SESSION_TIMEOUT + 1)
    recorder.events.clear()
    manager.ping(BOB)
    manager.set_timeout(10)
    assert recorder.events == []
    manager.check()
    assert recorder.events[:2] == [f'{CONSTS.SESSION.ACTIVE} {BOB}',
                                   f'{CONSTS.SESSION.INACTIVE} {ALICE}']


def test_start_stop():
    manager = SessionManager(SESSION_TIMEOUT, interval=0.01)
    assert manager.running is False
    manager.stop()
    ticked = threading.Event()
    manager.subscribe(on_tick=ticked.set)
    manager.start()
    assert manager.running is True
    assert ticked.wait(5)
    timer = manager._timer
    assert timer.daemon
    manager.stop()
    assert manager.running is False
    assert not timer.is_alive()
    manager.stop()


def test_active_sessions_lists_sessions_with_idle_time(manager, clock):
    manager.ping(Session('alice', 'k1'))
    clock.advance(30)
    manager.ping(Session('bob', 'k2'))
    clock.advance(10)
    assert manager.active_sessions() == [(Session('bob', 'k2'), 10.0),
                                         (Session('alice', 'k1'), 40.0)]


def test_active_sessions_excludes_own_key(manager):
    manager.ping(Session('alice@pc1', 'k1'))
    manager.ping(Session('alice@pc2', 'k1'))
    manager.ping(Session('bob', 'k2'))
    exclude = Session('alice@pc3', 'k1')
    assert [str(s) for s, _ in manager.active_sessions(exclude=exclude)] == \
        ['bob#k2']


def test_active_sessions_excludes_expired_before_check(manager, clock):
    """Sessions idle for the session timeout are not active, even if
    check() did not remove them yet."""
    manager.ping(Session('alice', 'k1'))
    clock.advance(SESSION_TIMEOUT / 2)
    manager.ping(Session('bob', 'k2'))
    clock.advance(SESSION_TIMEOUT / 2)
    assert [str(s) for s, _ in manager.active_sessions()] == ['bob#k2']


def test_active_sessions_lists_anonymous_sessions(manager):
    manager.ping(Session('carol'))
    manager.ping(Session('dave'))
    exclude = Session('alice', 'k1')
    assert sorted(str(s) for s, _ in manager.active_sessions(exclude=exclude)) \
        == ['carol#anonymous', 'dave#anonymous']


def test_active_sessions_excludes_same_anonymous_session(manager):
    """Anonymous sessions are only of the same owner if they have the
    same name."""
    manager.ping(Session('carol'))
    manager.ping(Session('dave'))
    assert [str(s) for s, _ in manager.active_sessions(
        exclude=Session('carol'))] == ['dave#anonymous']


def test_active_sessions_forgets_inactive_sessions(manager, clock):
    visit(manager, Session('alice', 'k1'))
    clock.advance(SESSION_TIMEOUT + 1)
    manager.check()
    assert manager.active_sessions() == []
    assert manager._last_seen == {}


def test_get_session_hashes_key(manager):
    alice = manager.get_session('alice@pc#key-alice')
    assert alice.name == 'alice@pc'
    assert len(alice.key_id) == 16 and 'key-alice' not in str(alice)
    assert not alice.verified
    assert manager.get_session('bob@pc#key-alice').key_id == alice.key_id
    assert manager.get_session('alice@pc#key-bob').key_id != alice.key_id


@pytest.mark.parametrize('raw', ['alice', 'alice#', 'alice#default'])
def test_get_session_anonymous(manager, raw):
    session = manager.get_session(raw)
    assert session.name == 'alice'
    assert session.anonymous


def test_get_session_identity(manager):
    session = manager.get_session('alice@pc#key-alice', identity='cert:alice')
    assert session.name == 'cert:alice'
    assert session.verified
    assert session.key_id == manager.get_session('alice@pc#key-alice').key_id


def test_get_session_secret_per_manager(clock):
    a = SessionManager(SESSION_TIMEOUT)
    b = SessionManager(SESSION_TIMEOUT)
    assert (a.get_session('alice#key-alice').key_id
            != b.get_session('alice#key-alice').key_id)
