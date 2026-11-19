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
from conftest import FakeStorage, attach_storage

import mtda.constants as CONSTS
from mtda.access import check, LockDenied

OWNER = 'alice#key-alice'
OTHER = 'bob#key-bob'


def test_unlocked_target_accepts_everyone(running_server):
    s = running_server
    assert s.target_locked(session=OWNER) is False
    assert s.target_owner(session=OWNER) is None
    assert s.target_on(session=OTHER) is True
    assert s.target_status(session=OTHER) == CONSTS.POWER.ON


def test_lock_is_visible_to_all(running_server):
    s = running_server
    assert s.target_lock(session=OWNER) is True
    assert s.target_locked(session=OWNER) is True
    assert s.target_locked(session=OTHER) is True
    assert s.target_owner(session=OTHER) == 'alice'
    assert s.target_lock(session=OTHER) is False


def test_access_gate_rule(running_server):
    s = running_server
    s.target_lock(session=OWNER)
    # Owner key is allowed
    check(s.state, OWNER, 'TargetOn')
    check(s.state, OWNER, 'PowerOn')
    check(s.state, OWNER, 'ConsoleSend')
    # TargetUnlock is exempt from the gate
    check(s.state, OTHER, 'TargetUnlock')
    # Other key is denied
    with pytest.raises(LockDenied) as exc:
        check(s.state, OTHER, 'TargetOn')
    assert "target is locked by alice until" in str(exc.value)


def test_fixed_deadline_and_rearm(running_server):
    s = running_server
    assert s.target_lock(duration=10, session=OWNER) is True
    owner, remaining, reason = s.target_owner_info()
    assert owner == 'alice'
    assert 590 <= remaining <= 600
    assert reason is None
    # Re-arming with same key succeeds and updates deadline
    assert s.target_lock(duration=20, session=OWNER) is True
    owner, remaining, reason = s.target_owner_info()
    assert 1190 <= remaining <= 1200
    assert reason is None
    # Locking with another key fails
    assert s.target_lock(duration=10, session=OTHER) is False


def test_unlock(running_server):
    s = running_server
    s.target_lock(session=OWNER)
    assert s.target_unlock(session=OTHER) is False
    assert s.target_unlock(session=OWNER) is True
    assert s.target_locked(session=OTHER) is False
    assert s.target_on(session=OTHER) is True


def test_session_check_after_lock(running_server):
    s = running_server
    s.target_lock(session=OWNER)
    s.session_check()
    assert s.target_locked(session=OTHER) is True


def test_lock_held_in_state(running_server):
    s = running_server
    q = s.subscribe()
    s.target_lock(session=OWNER)
    assert s.state.owner_of() == 'alice'
    s.target_unlock(session=OWNER)
    assert s.state.owner_of() is None
    events = []
    while not q.empty():
        events.append(q.get())
    assert ('EVT', b'SESSION LOCKED alice') in events
    assert ('EVT', b'SESSION UNLOCKED alice') in events


def test_lock_expires_when_deadline_passed(running_server):
    s = running_server
    s.target_lock(duration=5, session=OWNER)
    assert s.target_locked(session=OTHER) is True
    # Expiry before deadline does not unlock
    s.state.expire_owner(now=time.time() + 290)
    assert s.target_locked(session=OTHER) is True
    # Expiry after deadline unlocks
    s.state.expire_owner(now=time.time() + 305)
    assert s.target_locked(session=OTHER) is False
    assert s.target_owner() is None


def test_lease_cleanup_on_lock_change(running_server):
    s = running_server
    storage = FakeStorage(s)
    storage.hotplug = True
    storage.open = lambda: True
    storage.close = lambda: True
    attach_storage(s, storage)

    # Attach storage to host
    assert s.storage_to_host(session=OTHER) is True

    # Bob opens a write lease
    s.storage_open(1024, session=OTHER)
    assert s.state.snapshot().storages['primary'].lease is not None

    # Alice takes the lock -> Bob's lease is aborted
    s.target_lock(session=OWNER)
    for _ in range(20):
        if s.state.snapshot().storages['primary'].lease is None:
            break
        time.sleep(0.05)
    assert s.state.snapshot().storages['primary'].lease is None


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
    monkeypatch.setattr(s, 'session_event', events.append)
    s.target_lock(session=OWNER)
    s.console_send('x', session=OWNER)
    s.target_unlock(session=OWNER)
    s.target_locked(session=OTHER)
    assert events == []
    s.session_check()
    assert f'{CONSTS.SESSION.ACTIVE} {OWNER}' in events


def test_session_secret_key_isolation(running_server):
    s = running_server
    owner = 'alice@host#11223344'
    other = 'bob@host#55667788'
    assert s.target_lock(session=owner) is True
    assert s.target_locked() is True
    # target_owner returns only public identity
    assert s.target_owner() == 'alice@host'

    # state lock_state distinguishes key
    _, name, is_owner = s.state.lock_state(owner)
    assert name == 'alice@host' and is_owner is True
    _, name, is_owner = s.state.lock_state(other)
    assert name == 'alice@host' and is_owner is False
    _, name, is_owner = s.state.lock_state('alice@host')
    assert name == 'alice@host' and is_owner is False

    # unlocking without matching secret key fails
    assert s.target_unlock(session='alice@host') is False
    assert s.target_unlock(session=other) is False
    assert s.target_locked() is True

    # unlocking with secret key succeeds
    assert s.target_unlock(session=owner) is True
    assert s.target_locked() is False
    assert s.target_owner() is None
