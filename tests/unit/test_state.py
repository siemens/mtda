# ---------------------------------------------------------------------------
# Unit tests for the central state of the agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import dataclasses
import pytest

import mtda.constants as CONSTS
from mtda.session_id import Session
from mtda.state import (IdleState, State, describe_state, idle_deadline,
                        target_status)

ON, OFF, UNSURE = CONSTS.POWER.ON, CONSTS.POWER.OFF, CONSTS.POWER.UNSURE
ALICE = Session('alice')


def test_describe_state():
    import json
    alice = Session('alice', 'key-alice')
    state = State(
        owner=alice, owner_deadline=1100, owner_reason='flashing',
        idle=IdleState(timeout=60, deadline=500))
    described = describe_state(state, now=1000)
    assert json.loads(json.dumps(described)) == described
    assert described == {
        # locked: the timeout after the end of the lock
        'idle': {'timeout': 60, 'remaining': 160},
        'lock': {'owner': 'alice', 'remaining': 100, 'reason': 'flashing'},
        'stopping': False}
    unlocked = dataclasses.replace(state, owner=None, owner_deadline=None,
                                   owner_reason=None)
    assert describe_state(unlocked, now=400)['idle'] == {
        'timeout': 60, 'remaining': 100}
    assert describe_state(unlocked, now=1000)['lock'] == {
        'owner': None, 'remaining': None, 'reason': None}


def test_describe_empty_state():
    import json
    described = describe_state(State(), now=1000)
    assert described == {
        'idle': {'timeout': 0, 'remaining': None},
        'lock': {'owner': None, 'remaining': None, 'reason': None},
        'stopping': False}
    assert json.loads(json.dumps(described)) == described


# -- AgentState ---------------------------------------------------------------

@pytest.fixture
def agent():
    """AgentState (it needs no server: it publishes no event, the owners
    of the changes do)."""
    from mtda.state import AgentState
    agent = AgentState()
    agent.power_status = OFF
    return agent


def test_state_has_no_server(agent):
    assert not hasattr(agent, 'server')


def test_power_defaults():
    from mtda.state import AgentState
    agent = AgentState()
    assert agent.power_status == UNSURE
    assert agent.power_busy is False
    assert agent.on_since is None
    assert agent.backend_status is None
    assert agent.firmware is None


@pytest.mark.parametrize('attr,value', [
    ('power_status', ON),
    ('power_busy', True),
    ('on_since', 42.0),
    ('backend_status', OFF),
    ('firmware', 'efi'),
])
def test_power_properties(agent, attr, value):
    setattr(agent, attr, value)
    assert getattr(agent, attr) == value


def test_power_properties_concurrent_setters(agent):
    """Setters called from many threads leave one of the values set."""
    import threading
    values = [f'value-{i}' for i in range(20)]
    barrier = threading.Barrier(len(values))

    def set_value(value):
        barrier.wait()
        for _ in range(200):
            agent.firmware = value
            agent.power_status = value
            assert agent.firmware in values
    threads = [threading.Thread(target=set_value, args=(value,))
               for value in values]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert agent.firmware in values
    assert agent.power_status in values
    assert not agent._mutex.locked()


# -- idle power off ------------------------------------------------------------

def test_set_idle(agent):
    assert agent.set_idle(timeout=60) == IdleState()
    assert agent.set_idle(deadline=100) == IdleState(timeout=60)
    assert agent.snapshot().idle == IdleState(timeout=60, deadline=100)
    # no change, no new snapshot and no events
    snapshot = agent.snapshot()
    agent.set_idle(deadline=100)
    assert agent.snapshot() is snapshot


def test_idle_deadline():
    unlocked = State(idle=IdleState(timeout=60, deadline=100))
    assert idle_deadline(unlocked) == 100
    assert idle_deadline(State(idle=IdleState(timeout=60))) is None
    # the timeout after the end of the lock while locked
    locked = dataclasses.replace(unlocked, owner=ALICE, owner_deadline=500)
    assert idle_deadline(locked) == 560
    extended = dataclasses.replace(locked, owner_deadline=900)
    assert idle_deadline(extended) == 960
    # not armed while locked
    assert idle_deadline(dataclasses.replace(
        locked, idle=IdleState(timeout=60))) is None


def test_unlock_postpones_idle_deadline(agent):
    agent.set_idle(timeout=60, deadline=100)
    agent.lock(ALICE, duration=10, now=50)
    assert agent.unlock(ALICE, now=200) is True
    assert agent.snapshot().idle == IdleState(timeout=60, deadline=260)


def test_expire_owner_postpones_idle_deadline(agent):
    agent.set_idle(timeout=60, deadline=100)
    agent.lock(ALICE, duration=10, now=50)
    deadline = agent.snapshot().owner_deadline
    expected = idle_deadline(agent.snapshot())
    agent.expire_owner(now=deadline)
    assert agent.snapshot().owner is None
    assert agent.snapshot().idle.deadline == deadline + 60 == expected


def test_lock_release_without_idle_countdown(agent):
    agent.set_idle(timeout=60)
    agent.lock(ALICE, duration=10, now=50)
    agent.unlock(ALICE, now=200)
    assert agent.snapshot().idle == IdleState(timeout=60)
    agent.lock(ALICE, duration=10, now=50)
    agent.expire_owner(now=10000)
    assert agent.snapshot().idle == IdleState(timeout=60)


def test_lock_release_keeps_later_idle_deadline(agent):
    agent.set_idle(timeout=60, deadline=1000)
    agent.lock(ALICE, duration=10, now=50)
    agent.unlock(ALICE, now=200)
    assert agent.snapshot().idle.deadline == 1000


def test_stopping(agent):
    agent.set_stopping()
    assert agent.snapshot().stopping is True


# -- power status of the target ----------------------------------------------

@pytest.mark.parametrize('statuses,expected', [
    # nothing powers the target
    ([], None),
    # a single status (e.g. the backend alone)
    ([ON], ON),
    ([OFF], OFF),
    ([UNSURE], UNSURE),
    # UNSURE > ON > OFF
    ([ON, ON], ON),
    ([ON, OFF], ON),
    ([OFF, OFF], OFF),
    ([ON, UNSURE], UNSURE),
    ([OFF, UNSURE], UNSURE),
])
def test_target_status(statuses, expected):
    assert target_status(statuses) == expected


def test_lock_listener_cancel():
    from mtda.state import AgentState
    agent = AgentState()
    calls = []
    handle = agent.add_lock_listener(lambda old, new: calls.append(new))
    owner = Session('alice', 'key-alice')
    assert agent.lock(owner) is True
    assert calls == [owner]
    handle.cancel()
    handle.cancel()
    assert agent.unlock(owner) is True
    assert calls == [owner]
    assert agent._lock_listeners == []
