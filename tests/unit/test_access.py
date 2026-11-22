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
from mtda.access import split_session, LockDenied, check
from mtda.session_id import Session
from mtda.state import State

OWNER = Session('alice', 'owner-key')


def test_split_session_valid():
    assert split_session('alice@host#key123') == ('alice@host', 'key123')
    assert split_session('web@1.2.3.4#default') == ('web@1.2.3.4', 'default')
    assert split_session('cert:client#secret') == ('cert:client', 'secret')
    # If key contains '#', splits on first '#'
    assert split_session('user#key#extra') == ('user', 'key#extra')


@pytest.mark.parametrize('bad_session', [
    None,
    '',
    'alice',
    'alice@host',
    'alice@host#',
    '#',
])
def test_split_session_invalid(bad_session):
    with pytest.raises(ValueError, match="missing session token"):
        split_session(bad_session)


def test_lock_denied_message():
    deadline = 1700000000
    expected_time = time.strftime('%Y-%m-%d %H:%M:%S',
                                  time.localtime(deadline))
    err = LockDenied('alice', deadline)
    assert str(err) == f"target is locked by alice until {expected_time}"
    assert err.owner_name == 'alice'
    assert err.deadline == deadline
    assert err.lock_reason is None

    err_with_reason = LockDenied('alice', deadline, reason='flashing image')
    assert str(err_with_reason) == f"target is locked by alice until {expected_time} (reason: flashing image)"
    assert err_with_reason.lock_reason == 'flashing image'


def test_check_unlocked():
    state = State(owner=None, owner_deadline=None)
    # Any valid session can perform any RPC when unlocked
    check(state, 'bob@host#token1', 'TargetOn')
    check(state, 'alice@host#token2', 'TargetLock')
    check(state, 'carol@host#default', 'TargetUnlock')


def test_check_matching_key():
    state = State(owner=OWNER, owner_deadline=1800000000)
    # Calls with matching key are permitted
    check(state, 'alice@laptop#owner-key', 'TargetOn')
    check(state, 'another-name#owner-key', 'TargetStatus')
    check(state, 'alice@host#owner-key', 'TargetUnlock')


def test_check_mismatched_key_denied():
    state = State(owner=OWNER, owner_deadline=1800000000)
    with pytest.raises(LockDenied) as exc:
        check(state, 'bob@host#other-key', 'TargetOn')
    assert "target is locked by alice until" in str(exc.value)

    state_with_reason = State(owner=OWNER,
                              owner_deadline=1800000000, owner_reason='debugging')
    with pytest.raises(LockDenied) as exc:
        check(state_with_reason, 'bob@host#other-key', 'TargetOn')
    assert "target is locked by alice until" in str(exc.value)
    assert "(reason: debugging)" in str(exc.value)
    assert exc.value.lock_reason == 'debugging'


def test_check_unlock_exemption():
    state = State(owner=OWNER, owner_deadline=1800000000)
    # TargetUnlock does not raise LockDenied even if key differs
    # (The unlock handler itself verifies ownership)
    check(state, 'bob@host#other-key', 'TargetUnlock')


def test_check_owner_exemption():
    state = State(owner=OWNER, owner_deadline=1800000000)
    # Querying the lock owner is read-only and permitted to every key
    check(state, 'bob@host#other-key', 'TargetOwner')
    check(state, 'carol@host#default', 'TargetOwner')


def test_check_missing_token_raises_value_error():
    state = State(owner=OWNER, owner_deadline=1800000000)
    with pytest.raises(ValueError, match="missing session token"):
        check(state, None, 'TargetOn')


def test_check_session_without_key_is_anonymous():
    state = State(owner=OWNER, owner_deadline=1800000000)
    with pytest.raises(LockDenied):
        check(state, 'alice', 'TargetOn')
    with pytest.raises(LockDenied):
        check(state, Session('alice'), 'TargetOn')
    check(state, Session('bob', 'owner-key'), 'TargetOn')
