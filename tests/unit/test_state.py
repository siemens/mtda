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

import pytest

import mtda.constants as CONSTS
from mtda.session_id import Session
from mtda.state import AgentState, TargetLock, target_status

ON, OFF, UNSURE = CONSTS.POWER.ON, CONSTS.POWER.OFF, CONSTS.POWER.UNSURE
ALICE = Session('alice')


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


def test_defaults():
    agent = AgentState()
    assert agent.power_status == UNSURE
    assert agent.power_busy is False
    assert agent.on_since is None
    assert agent.backend_status is None
    assert agent.firmware is None
    assert agent.lock is None
    assert agent.lock_timeout == CONSTS.DEFAULTS.LOCK_TIMEOUT * 60
    assert agent.idle_timeout == 0
    assert agent.idle_deadline is None


@pytest.mark.parametrize('attr,value', [
    ('power_status', ON),
    ('power_busy', True),
    ('on_since', 42.0),
    ('backend_status', OFF),
    ('firmware', 'efi'),
    ('lock', TargetLock(ALICE, 1000.0, 'flashing')),
    ('lock_timeout', 120),
    ('idle_timeout', 60),
    ('idle_deadline', 500.0),
])
def test_properties(agent, attr, value):
    setattr(agent, attr, value)
    assert getattr(agent, attr) == value


def test_properties_concurrent_setters(agent):
    """Setters called from many threads leave one of the values set."""
    import threading
    values = [f'value-{i}' for i in range(20)]
    barrier = threading.Barrier(len(values))

    def set_value(value):
        barrier.wait()
        for _ in range(200):
            agent.firmware = value
            agent.power_status = value
            agent.lock = TargetLock(Session(value), 0.0)
            assert agent.firmware in values
            assert agent.lock.owner.name in values
    threads = [threading.Thread(target=set_value, args=(value,))
               for value in values]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert agent.firmware in values
    assert agent.power_status in values
    assert not agent._mutex.locked()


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


def test_target_lock_is_frozen():
    import dataclasses
    lock = TargetLock(ALICE, 1000.0)
    assert lock.reason is None
    with pytest.raises(dataclasses.FrozenInstanceError):
        lock.deadline = 0
