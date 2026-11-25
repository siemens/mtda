# ---------------------------------------------------------------------------
# Unit tests for mtda/access.py
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import pytest
import time
from mtda.access import LockDenied, check
from mtda.utils import lock_from_metadata
from mtda.session_id import Session
from mtda.state import State

OWNER = Session('alice', 'owner-key')
FUTURE = time.time() + 3600


def test_lock_denied_message():
    now = time.time()
    deadline = now + 90
    err = LockDenied('alice', deadline, now=now)
    assert str(err) == "target is locked by alice (2 minutes remaining)"
    assert err.owner_name == 'alice'
    assert err.deadline == deadline
    assert err.remaining == 90
    assert err.lock_reason is None

    err_with_reason = LockDenied('alice', deadline, reason='flashing image',
                                 now=now)
    assert str(err_with_reason) == "target is locked by alice (2 minutes " \
                                   "remaining, reason: flashing image)"
    assert err_with_reason.lock_reason == 'flashing image'


def test_lock_denied_metadata():
    now = time.time()
    err = LockDenied('alice@höst', now + 90, reason='flashing', now=now)
    assert lock_from_metadata(err.metadata()) == {
        'owner': 'alice@höst', 'remaining': 90, 'reason': 'flashing'}

    err = LockDenied('alice', None)
    assert str(err) == "target is locked by alice"
    assert lock_from_metadata(err.metadata()) == {
        'owner': 'alice', 'remaining': None, 'reason': None}

    assert lock_from_metadata(()) is None
    assert lock_from_metadata(None) is None


def test_check_unlocked():
    state = State(owner=None, owner_deadline=None)
    # Any valid session can perform any RPC when unlocked
    check(state, Session('bob@host', 'token1'), 'TargetOn')
    check(state, Session('alice@host', 'token2'), 'TargetLock')
    check(state, Session('carol@host', 'default'), 'TargetUnlock')


def test_check_matching_key():
    state = State(owner=OWNER, owner_deadline=FUTURE)
    # Calls with matching key are permitted
    check(state, Session('alice@laptop', 'owner-key'), 'TargetOn')
    check(state, Session('another-name', 'owner-key'), 'TargetStatus')
    check(state, Session('alice@host', 'owner-key'), 'TargetUnlock')


def test_check_mismatched_key_denied():
    state = State(owner=OWNER, owner_deadline=FUTURE)
    with pytest.raises(LockDenied) as exc:
        check(state, Session('bob@host', 'other-key'), 'TargetOn')
    assert "target is locked by alice (" in str(exc.value)

    state_with_reason = State(owner=OWNER,
                              owner_deadline=FUTURE, owner_reason='debugging')
    with pytest.raises(LockDenied) as exc:
        check(state_with_reason, Session('bob@host', 'other-key'), 'TargetOn')
    assert "target is locked by alice (" in str(exc.value)
    assert "remaining, reason: debugging)" in str(exc.value)
    assert exc.value.lock_reason == 'debugging'


def test_check_unlock_exemption():
    state = State(owner=OWNER, owner_deadline=FUTURE)
    # TargetUnlock does not raise LockDenied even if key differs
    # (The unlock handler itself verifies ownership)
    check(state, Session('bob@host', 'other-key'), 'TargetUnlock')


def test_check_owner_exemption():
    state = State(owner=OWNER, owner_deadline=FUTURE)
    # Querying the lock owner is read-only and permitted to every key
    check(state, Session('bob@host', 'other-key'), 'TargetOwner')
    check(state, Session('carol@host', 'default'), 'TargetOwner')


@pytest.mark.parametrize('rpc', ['TargetLocked', 'TargetStatus',
                                 'TargetUptime', 'AgentVersion', 'AgentInfo',
                                 'AgentStatus', 'AgentSystem', 'ConfigGet',
                                 'ConsoleList', 'PowerList', 'PowerStatus',
                                 'StorageList', 'StorageStatus',
                                 'VideoFormat'])
def test_check_read_only_exemption(rpc):
    state = State(owner=OWNER, owner_deadline=FUTURE)
    check(state, Session('bob@host', 'other-key'), rpc)


@pytest.mark.parametrize('rpc', ['ConsoleDump', 'ConsoleTail', 'EnvGet',
                                 'StorageLayout', 'VideoSnapshot',
                                 'VideoUrl', 'Subscribe'])
def test_check_content_access_denied(rpc):
    state = State(owner=OWNER, owner_deadline=FUTURE)
    with pytest.raises(LockDenied):
        check(state, Session('bob@host', 'other-key'), rpc)


def test_check_expired_lock_not_enforced():
    state = State(owner=OWNER, owner_deadline=1000)
    check(state, Session('bob@host', 'other-key'), 'TargetOn', now=1000)
    with pytest.raises(LockDenied):
        check(state, Session('bob@host', 'other-key'), 'TargetOn', now=999)
    # without a given time, the current one is used
    check(State(owner=OWNER, owner_deadline=time.time() - 1),
          Session('bob@host', 'other-key'), 'TargetOn')


def test_check_missing_token_raises_value_error():
    state = State(owner=OWNER, owner_deadline=FUTURE)
    with pytest.raises(ValueError, match="missing session token"):
        check(state, None, 'TargetOn')


def test_check_session_without_key_is_anonymous():
    state = State(owner=OWNER, owner_deadline=FUTURE)
    with pytest.raises(LockDenied):
        check(state, Session('alice'), 'TargetOn')
    check(state, Session('bob', 'owner-key'), 'TargetOn')
