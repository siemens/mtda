# ---------------------------------------------------------------------------
# Unit tests for server-side locking and publish/subscribe
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import time

import pytest
from conftest import FakeStorage, attach_storage, fake_backend

import mtda.constants as CONSTS
from mtda.access import KeyRequired, TargetInUse
from mtda.session_id import Session

OWNER = Session('alice', 'key-alice')
OTHER = Session('bob', 'key-bob')


def test_unlocked_target_accepts_everyone(running_server):
    s = running_server
    assert s.target_locked(session=OWNER) is False
    assert s.target_owner(session=OWNER) is None
    assert s.target_on(session=OTHER) is True
    assert s.target_status(session=OTHER) == CONSTS.POWER.ON


def test_lock_and_unlock_delegate_to_state_and_publish(running_server):
    s = running_server
    q = s.subscribe()
    assert s.target_lock(duration=10, reason='testing', session=OWNER) is True
    assert s.target_locked(session=OWNER) is True
    assert s.target_locked(session=OTHER) is True
    assert s.target_owner(session=OTHER) == 'alice'
    owner, remaining, reason = s.target_owner_info()
    assert owner == 'alice'
    assert 590 <= remaining <= 600
    assert reason == 'testing'
    assert s.state.owner_of() == 'alice'
    assert s.target_lock(duration=10, session=OTHER) is False
    assert s.target_unlock(session=OTHER) is False
    assert s.target_unlock(session=OWNER) is True
    assert s.target_locked(session=OTHER) is False
    assert s.target_on(session=OTHER) is True
    assert s.state.owner_of() is None
    events = []
    while not q.empty():
        events.append(q.get())
    assert ('EVT', b'SESSION LOCKED alice') in events
    assert ('EVT', b'SESSION UNLOCKED alice') in events


def test_sessions_check_after_lock(running_server):
    s = running_server
    s.target_lock(session=OWNER)
    s.sessions.check()
    assert s.target_locked(session=OTHER) is True


def test_storage_released_on_lock_change(running_server):
    s = running_server
    storage = FakeStorage(s.driver_ctx)
    storage.hotplug = True
    storage.open = lambda: True
    storage.close = lambda: True
    attach_storage(s, storage)

    # Attach storage to host
    assert s.storage_to_host(session=OTHER) is True

    # Bob opens the storage to write it
    s.storage_open(1024, session=OTHER)
    assert s.state.snapshot().storages['primary'].locked_by is not None

    # Alice takes the lock by force -> Bob's write is aborted
    s.target_lock(session=OWNER, force=True)
    for _ in range(20):
        if s.state.snapshot().storages['primary'].locked_by is None:
            break
        time.sleep(0.05)
    assert s.state.snapshot().storages['primary'].locked_by is None


def test_publish_reaches_subscribers(running_server):
    s = running_server
    q1 = s.subscribe(session=OWNER)
    q2 = s.subscribe(session=OTHER)
    s.publish(b'CON:console', b'data')
    assert q1.get(timeout=1) == ('CON:console', b'data')
    assert q2.get(timeout=1) == ('CON:console', b'data')
    s.unsubscribe(q2)
    s.publish('CON:debug', b'more')
    assert q1.get(timeout=1) == ('CON:debug', b'more')
    assert q2.empty()


def test_notify_publishes_event(running_server):
    s = running_server
    q = s.subscribe()
    s.notify('FOO', 'bar baz')
    assert q.get(timeout=1) == ('EVT', b'FOO bar baz')


def test_power_events_published(running_server):
    s = running_server
    q = s.subscribe()
    s.target_on(session=OWNER)
    events = []
    while not q.empty():
        events.append(q.get())
    assert ('EVT', f'{CONSTS.EVENTS.TARGET} '
                   f'{CONSTS.POWER.ON}'.encode()) in events


def test_stop_releases_subscribers(make_server):
    s = make_server()
    assert s.start() is True
    q = s.subscribe()
    s.stop()
    assert q.get(timeout=1) is None


def test_env(running_server):
    s = running_server
    assert s.env_get('foo', 'dflt') == 'dflt'
    assert s.env_set('foo', 'bar') is None
    assert s.env_get('foo') == 'bar'
    assert s.env_set('foo', 'baz') == 'bar'
    assert s.env_get('_foo') == 'bar'


def test_operations_do_not_check_sessions(running_server, monkeypatch):
    """Operations only record the activity of their session: inactive
    sessions are reported by the timer of the agent."""
    s = running_server
    events = []
    s.sessions.subscribe(
        on_active=lambda session: events.append(
            f'{CONSTS.SESSION.ACTIVE} {session}'))
    s.target_lock(session=OWNER)
    s.console_send('x', session=OWNER)
    s.target_unlock(session=OWNER)
    s.target_locked(session=OTHER)
    assert events == []
    s.sessions.check()
    assert f'{CONSTS.SESSION.ACTIVE} {OWNER}' in events


def test_session_secret_key_isolation(running_server):
    s = running_server
    owner = Session('alice@host', '11223344')
    other = Session('bob@host', '55667788')
    assert s.target_lock(session=owner) is True
    assert s.target_locked() is True
    # target_owner returns only public identity
    assert s.target_owner() == 'alice@host'

    # state lock_info distinguishes key
    _, name, _, _, is_owner = s.state.lock_info(owner)
    assert name == 'alice@host' and is_owner is True
    _, name, _, _, is_owner = s.state.lock_info(other)
    assert name == 'alice@host' and is_owner is False
    _, name, _, _, is_owner = s.state.lock_info(Session('alice@host'))
    assert name == 'alice@host' and is_owner is False

    # whether the caller holds the lock is decided by its key, not its name
    assert s.target_owned(session=owner) is True
    assert s.target_owned(session=Session('cert:alice', '11223344', True)) is True
    assert s.target_owned(session=Session('alice@host', '55667788')) is False
    assert s.target_owned(session=other) is False
    assert s.target_owned() is False

    # the whole lock is read at once
    name, remaining, _, mine = s.target_lock_info(session=owner)
    assert name == 'alice@host' and remaining > 0 and mine is True
    assert s.target_lock_info(session=other)[3] is False

    # unlocking without matching secret key fails
    assert s.target_unlock(session=Session('alice@host')) is False
    assert s.target_unlock(session=other) is False
    assert s.target_locked() is True

    # unlocking with secret key succeeds
    assert s.target_unlock(session=owner) is True
    assert s.target_locked() is False
    assert s.target_owner() is None
    assert s.target_owned(session=owner) is False


def test_session_ping_returns_bool(make_server):
    s = make_server()
    assert s.session_ping(OWNER) is False
    assert s.target_lock(session=OWNER) is False
    assert s.target_unlock(session=OWNER) is False
    assert s.start() is True
    try:
        assert s.session_ping(OWNER) is True
        assert s.session_ping() is True
    finally:
        s.stop()


ANONYMOUS = Session('carol')


def _open_storage(s, session):
    """Let session open a fake storage to write it."""
    storage = FakeStorage(s.driver_ctx)
    storage.hotplug = True
    storage.open = lambda: True
    storage.close = lambda: True
    attach_storage(s, storage)
    assert s.storage_to_host(session=session) is True
    s.storage_open(1024, session=session)
    assert s.state.snapshot().storages['primary'].locked_by is not None


def _idle(s, monkeypatch):
    """Let the session timeout elapse for the sessions seen so far."""
    import mtda.session
    later = time.monotonic() + s.sessions.timeout + 1
    monkeypatch.setattr(mtda.session.time, 'monotonic', lambda: later)


@pytest.mark.parametrize('force', [False, True])
def test_anonymous_session_may_not_lock(running_server, force):
    s = running_server
    with pytest.raises(KeyRequired) as exc:
        s.target_lock(session=ANONYMOUS, force=force)
    assert str(exc.value) == KeyRequired.MESSAGE
    assert s.target_locked() is False


def test_lock_refused_while_other_key_active(running_server):
    s = running_server
    s.session_ping(OTHER)
    with pytest.raises(TargetInUse) as exc:
        s.target_lock(session=OWNER)
    assert exc.value.users == [('bob', 'active 0s ago')]
    assert 'target in use by bob (active 0s ago)' in str(exc.value)
    assert s.target_locked() is False


def test_lock_refused_while_anonymous_session_active(running_server):
    s = running_server
    s.session_ping(ANONYMOUS)
    with pytest.raises(TargetInUse) as exc:
        s.target_lock(session=OWNER)
    assert exc.value.users == [('carol', 'active 0s ago')]


def test_lock_deduplicates_active_sessions_by_name(running_server):
    s = running_server
    s.session_ping(Session('bob@pc', 'key1'))
    s.session_ping(Session('bob@pc', 'key2'))
    with pytest.raises(TargetInUse) as exc:
        s.target_lock(session=OWNER)
    assert exc.value.users == [('bob@pc', 'active 0s ago')]


def test_lock_not_refused_by_own_key(running_server):
    s = running_server
    s.session_ping(Session('alice@pc2', 'key-alice'))
    assert s.target_lock(session=OWNER) is True


def test_lock_refused_while_other_key_holds_storage(running_server,
                                                    monkeypatch):
    """A storage held by a session counts even once its session is idle
    (until it is released)."""
    s = running_server
    _open_storage(s, OTHER)
    _idle(s, monkeypatch)
    with pytest.raises(TargetInUse) as exc:
        s.target_lock(session=OWNER)
    assert exc.value.users == [('bob', 'storage primary in use')]
    assert s.target_locked() is False


def test_lock_lists_activity_and_storage(running_server):
    s = running_server
    _open_storage(s, OTHER)
    with pytest.raises(TargetInUse) as exc:
        s.target_lock(session=OWNER)
    assert exc.value.users == [('bob', 'active 0s ago'),
                               ('bob', 'storage primary in use')]


def test_lock_not_refused_by_own_storage(running_server):
    s = running_server
    _open_storage(s, OWNER)
    assert s.target_lock(session=OWNER) is True
    assert s.state.snapshot().storages['primary'].locked_by is not None


def test_forced_lock_releases_storages_of_other_keys(running_server):
    s = running_server
    _open_storage(s, OTHER)
    assert s.target_lock(session=OWNER, force=True) is True
    for _ in range(20):
        if s.state.snapshot().storages['primary'].locked_by is None:
            break
        time.sleep(0.05)
    assert s.state.snapshot().storages['primary'].locked_by is None
    assert s.state.owner_of() == 'alice'


@pytest.mark.parametrize('force', [False, True])
def test_lock_of_other_key_never_taken_over(running_server, force):
    s = running_server
    assert s.target_lock(session=OTHER) is True
    assert s.target_lock(session=OWNER, force=force) is False
    assert s.state.owner_of() == 'bob'


def test_owner_renews_lock_while_others_active(running_server):
    s = running_server
    assert s.target_lock(duration=5, session=OWNER) is True
    s.session_ping(OTHER)
    s.session_ping(ANONYMOUS)
    assert s.target_lock(duration=10, session=OWNER) is True
    assert s.target_owner_info()[1] > 5 * 60


def test_lock_granted_once_other_key_idle(running_server, monkeypatch):
    s = running_server
    s.session_ping(OTHER)
    _idle(s, monkeypatch)
    assert s.target_lock(session=OWNER) is True


def _advance_lock_clock(s, monkeypatch, seconds):
    """Let seconds of the lock deadline elapse (see AgentState)."""
    import mtda.state
    later = time.time() + seconds
    monkeypatch.setattr(mtda.state.time, 'time', lambda: later)


def test_lock_released_by_sessions_check_when_owner_idle(running_server,
                                                         monkeypatch):
    s = running_server
    q = s.subscribe()
    assert s.target_lock(session=OWNER) is True
    _advance_lock_clock(s, monkeypatch, s.state.lock_timeout + 1)
    s.sessions.check()
    assert s.state.owner_of() is None
    events = []
    while not q.empty():
        events.append(q.get())
    assert ('EVT', b'SESSION UNLOCKED alice') in events
    assert s.state.lock(OTHER) is True


def test_session_lock_events_published_by_server(running_server,
                                                 monkeypatch):
    """The server publishes the changes of the owner of the target lock:
    once per lock, unlock and expiry, not when the owner renews it."""
    s = running_server
    q = s.subscribe()

    def published():
        events = []
        while not q.empty():
            events.append(q.get()[1])
        return [e for e in events if e.startswith(b'SESSION ')
                and b'LOCKED' in e]

    assert s.target_lock(session=OWNER) is True
    # renewed by the same owner: no change
    assert s.target_lock(session=OWNER) is True
    assert published() == [b'SESSION LOCKED alice']
    # renewed by the same owner under another name
    assert s.state.lock(Session('alice2', 'key-alice')) is True
    assert published() == [b'SESSION UNLOCKED alice',
                           b'SESSION LOCKED alice2']
    assert s.target_unlock(session=OWNER) is True
    assert s.target_unlock(session=OWNER) is False
    assert published() == [b'SESSION UNLOCKED alice2']
    assert s.state.lock(OTHER) is True
    _advance_lock_clock(s, monkeypatch, s.state.lock_timeout + 1)
    s.state.expire_owner()
    s.state.expire_owner()
    assert published() == [b'SESSION LOCKED bob', b'SESSION UNLOCKED bob']


def test_lock_info_releases_expired_lock(running_server, monkeypatch):
    s = running_server
    q = s.subscribe()
    assert s.target_lock(session=OWNER) is True
    _advance_lock_clock(s, monkeypatch, s.state.lock_timeout + 1)
    assert s.target_lock_info(session=OWNER) == (None, 0, None, False)
    assert s.state.owner_of() is None
    events = []
    while not q.empty():
        events.append(q.get())
    assert ('EVT', b'SESSION UNLOCKED alice') in events


@pytest.mark.parametrize('call', ['sessions_check', 'session_ping'])
def test_lock_not_extended_by_activity_or_ping(running_server, monkeypatch,
                                               call):
    s = running_server
    assert s.target_lock(session=OWNER) is True
    _advance_lock_clock(s, monkeypatch, s.state.lock_timeout - 1)
    s.session_ping(OWNER)
    s.sessions.check()
    assert s.state.owner_of() == 'alice'
    _advance_lock_clock(s, monkeypatch, s.state.lock_timeout + 1)
    if call == 'session_ping':
        s.session_ping(OTHER)
    else:
        s.sessions.check()
    assert s.state.owner_of() is None


def test_stop_cancels_subscriptions(make_server):
    """The server, the power of the machine and the storage services
    subscribe to the sessions and lock changes when started and cancel
    their subscriptions when stopped."""
    s = make_server()
    fake_backend(s)
    attach_storage(s, FakeStorage(s.driver_ctx))
    assert s.sessions._subscriptions == []
    assert s.state._lock_listeners == []
    assert s.start() is True
    assert s.sessions.running is True
    assert len(s.sessions._subscriptions) == 4
    assert len(s.state._lock_listeners) == 2
    s.stop()
    assert s.sessions.running is False
    assert s.sessions._subscriptions == []
    assert s.state._lock_listeners == []
    assert s.machine.power._status_timer is None


def test_session_events_published_after_storages(make_server):
    """Storages end the uses of inactive sessions before the session
    event is published (they subscribe before the server)."""
    s = make_server()
    fake_backend(s)
    storage = FakeStorage(s.driver_ctx)
    storage.hotplug = True
    storage.open = lambda: True
    storage.close = lambda: True
    attach_storage(s, storage)
    assert s.start() is True
    try:
        assert s.storage_to_host(session=OTHER) is True
        s.storage_open(1024, session=OTHER)
        seen = []
        s.notify = lambda what, info: seen.append(
            (what, info, s.state.snapshot().storages['primary'].locked_by))
        s.sessions._sessions[OTHER] = 0
        s.sessions.check()
        inactive = [holder for what, info, holder in seen
                    if what == CONSTS.EVENTS.SESSION and
                    info.startswith(CONSTS.SESSION.INACTIVE)]
        assert inactive == [None]
    finally:
        s.stop()
