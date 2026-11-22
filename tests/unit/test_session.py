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

import pytest

import mtda.constants as CONSTS
import mtda.session
from mtda.session import SessionManager
from mtda.state import AgentState

LOCK_TIMEOUT = 60
SESSION_TIMEOUT = 120


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Recorder:
    """Stands in for the server: records session events and notifications."""

    def __init__(self):
        self.events = []
        self.notified = []
        self.state = AgentState(self)
        self.state.lock_timeout = LOCK_TIMEOUT

    def debug(self, level, msg):
        pass

    def session_event(self, info):
        self.events.append(info)

    def notify(self, what, info):
        self.notified.append((what, info))


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(mtda.session.time, 'monotonic', c)
    monkeypatch.setattr(mtda.state.time, 'time', c)
    return c


@pytest.fixture
def recorder():
    return Recorder()


@pytest.fixture
def manager(recorder, clock):
    return SessionManager(recorder, SESSION_TIMEOUT)


def test_new_session_is_announced(manager, recorder):
    manager.check('alice')
    assert f'{CONSTS.SESSION.ACTIVE} alice' in recorder.events
    assert CONSTS.SESSION.RUNNING in recorder.events


def test_known_session_is_not_announced_twice(manager, recorder):
    manager.check('alice')
    recorder.events.clear()
    manager.check('alice')
    assert f'{CONSTS.SESSION.ACTIVE} alice' not in recorder.events


def test_events_are_published(manager, recorder):
    manager.check('alice')
    assert (CONSTS.EVENTS.SESSION,
            f'{CONSTS.SESSION.ACTIVE} alice') in recorder.notified


def test_multiple_sessions(manager, recorder):
    manager.check('alice')
    manager.check('bob')
    assert f'{CONSTS.SESSION.ACTIVE} alice' in recorder.events
    assert f'{CONSTS.SESSION.ACTIVE} bob' in recorder.events


def test_idle_session_expires(manager, recorder, clock):
    manager.check('alice')
    recorder.events.clear()
    clock.advance(SESSION_TIMEOUT + 1)
    manager.check()
    assert f'{CONSTS.SESSION.INACTIVE} alice' in recorder.events
    assert CONSTS.SESSION.NONE in recorder.events


def test_ping_keeps_session_alive(manager, recorder, clock):
    manager.check('alice')
    clock.advance(SESSION_TIMEOUT - 1)
    manager.ping('alice')
    clock.advance(SESSION_TIMEOUT - 1)
    recorder.events.clear()
    manager.check()
    assert f'{CONSTS.SESSION.INACTIVE} alice' not in recorder.events


def test_none_only_sent_when_last_session_leaves(manager, recorder, clock):
    manager.check('alice')
    clock.advance(SESSION_TIMEOUT / 2)
    manager.check('bob')
    clock.advance(SESSION_TIMEOUT / 2 + 1)
    recorder.events.clear()
    manager.check()
    assert f'{CONSTS.SESSION.INACTIVE} alice' in recorder.events
    assert CONSTS.SESSION.NONE not in recorder.events


def test_lock_released_when_owner_idle(manager, recorder, clock):
    assert recorder.state.lock('alice') is True
    clock.advance(LOCK_TIMEOUT + 1)
    manager.check('bob')
    assert recorder.state.owner_of() is None
    assert (CONSTS.EVENTS.SESSION, 'UNLOCKED alice') in recorder.notified
    assert recorder.state.lock('bob') is True


@pytest.mark.parametrize('call', ['check', 'ping'])
def test_lock_not_extended_by_activity_or_ping(manager, recorder, clock, call):
    recorder.state.lock('alice')
    clock.advance(LOCK_TIMEOUT - 1)
    getattr(manager, call)('alice')
    clock.advance(2)
    getattr(manager, call)('bob')
    assert recorder.state.owner_of() is None


def test_set_timeout_shortens_sessions(manager, recorder, clock):
    manager.check('alice')
    previous = manager.set_timeout(10)
    assert previous == SESSION_TIMEOUT
    clock.advance(11)
    recorder.events.clear()
    manager.check()
    assert f'{CONSTS.SESSION.INACTIVE} alice' in recorder.events


def test_monitor_receives_events(manager):
    extra = Recorder()
    manager.monitor(extra)
    manager.check('alice')
    assert f'{CONSTS.SESSION.ACTIVE} alice' in extra.events


def test_ping_announced_by_next_check(manager, recorder):
    manager.ping('alice')
    assert recorder.events == []
    manager.check()
    assert f'{CONSTS.SESSION.ACTIVE} alice' in recorder.events
    recorder.events.clear()
    manager.check('alice')
    assert f'{CONSTS.SESSION.ACTIVE} alice' not in recorder.events


def test_ping_does_not_check_sessions(manager, recorder, clock):
    """Only check() (the timer of the agent) reports inactive sessions:
    operations pinging their session may have reserved resources."""
    manager.check('alice')
    clock.advance(SESSION_TIMEOUT + 1)
    recorder.events.clear()
    manager.ping('bob')
    manager.set_timeout(10, 'bob')
    assert recorder.events == []
    manager.check()
    assert recorder.events[:2] == [f'{CONSTS.SESSION.ACTIVE} bob',
                                   f'{CONSTS.SESSION.INACTIVE} alice']


def test_active_sessions_lists_sessions_with_idle_time(manager, clock):
    manager.ping('alice#k1')
    clock.advance(30)
    manager.ping('bob#k2')
    clock.advance(10)
    assert manager.active_sessions() == [('bob#k2', 10.0),
                                         ('alice#k1', 40.0)]


def test_active_sessions_excludes_own_key(manager):
    manager.ping('alice@pc1#k1')
    manager.ping('alice@pc2#k1')
    manager.ping('bob#k2')
    assert [s for s, _ in manager.active_sessions(exclude_key='k1')] == \
        ['bob#k2']


def test_active_sessions_excludes_expired_before_check(manager, clock):
    """Sessions idle for the session timeout are not active, even if
    check() did not remove them yet."""
    manager.ping('alice#k1')
    clock.advance(SESSION_TIMEOUT / 2)
    manager.ping('bob#k2')
    clock.advance(SESSION_TIMEOUT / 2)
    assert [s for s, _ in manager.active_sessions()] == ['bob#k2']


def test_active_sessions_lists_anonymous_sessions(manager):
    manager.ping('carol#anonymous')
    manager.ping('dave#anonymous')
    assert sorted(s for s, _ in manager.active_sessions(exclude_key='k1')) \
        == ['carol#anonymous', 'dave#anonymous']


def test_active_sessions_forgets_inactive_sessions(manager, clock):
    manager.check('alice#k1')
    clock.advance(SESSION_TIMEOUT + 1)
    manager.check()
    assert manager.active_sessions() == []
    assert manager._last_seen == {}


def test_resolve_hashes_key(manager):
    alice = manager.resolve('alice@pc#key-alice')
    assert alice.name == 'alice@pc'
    assert len(alice.key_id) == 16 and 'key-alice' not in str(alice)
    assert not alice.verified
    assert manager.resolve('bob@pc#key-alice').key_id == alice.key_id
    assert manager.resolve('alice@pc#key-bob').key_id != alice.key_id


@pytest.mark.parametrize('raw', ['alice', 'alice#', 'alice#default'])
def test_resolve_anonymous(manager, raw):
    session = manager.resolve(raw)
    assert session.name == 'alice'
    assert session.anonymous


def test_resolve_identity(manager):
    session = manager.resolve('alice@pc#key-alice', identity='cert:alice')
    assert session.name == 'cert:alice'
    assert session.verified
    assert session.key_id == manager.resolve('alice@pc#key-alice').key_id


def test_resolve_secret_per_manager(recorder, clock):
    a = SessionManager(recorder, SESSION_TIMEOUT)
    b = SessionManager(recorder, SESSION_TIMEOUT)
    assert (a.resolve('alice#key-alice').key_id
            != b.resolve('alice#key-alice').key_id)
