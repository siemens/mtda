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
from mtda.state import (AGENT, TARGET as TARGET_HOLDER, Busy, IdleState,
                        Op, OutletState, PowerState, State, StorageState,
                        describe_state, diff_events, holder_name, holder_of,
                        idle_deadline, involved, outlet_status,
                        has_board_power, same_owner, storage_status_text,
                        target_status, with_storage)

ON, OFF, UNSURE = CONSTS.POWER.ON, CONSTS.POWER.OFF, CONSTS.POWER.UNSURE
HOST, TARGET = CONSTS.STORAGE.ON_HOST, CONSTS.STORAGE.ON_TARGET
ALICE = Session('alice')
BOB = Session('bob')


def make(power=OFF, location=HOST, locked_by=None, owner=None,
         stopping=False, name='storage'):
    """State with the power of the target and a single storage."""
    return State(power=PowerState(power),
                 storages={name: StorageState(location, locked_by)},
                 owner=owner,
                 stopping=stopping)


def test_involved():
    """Power operations only involve the power of the target (the
    storages are never reserved), outlet operations their outlet."""
    state = make()
    for op in (Op.POWER_ON, Op.POWER_OFF, Op.POWER_TOGGLE, Op.FIRMWARE):
        assert involved(state, op) == (('power',),)
    assert involved(state, Op.OUTLET_ON, 'hub') == (('outlet', 'hub'),)


def test_holders_and_same_owner():
    shared1 = Session('user1@host1', 'shared-key')
    shared2 = Session('user2@host2', 'shared-key')
    other = Session('user3@host3', 'other-key')
    # sessions with the same key are the same owner
    assert same_owner(shared1, shared2) is True
    assert same_owner(shared1, other) is False
    # anonymous sessions only with the same name
    assert same_owner(Session('alice@pc'), Session('alice@pc')) is True
    assert same_owner(Session('alice@pc'), Session('bob@pc2')) is False
    # the target and the agent are only themselves
    for holder in (TARGET_HOLDER, AGENT):
        assert same_owner(holder, holder) is True
        assert same_owner(holder, shared1) is False
        assert same_owner(shared1, holder) is False
        assert same_owner(holder, None) is False
        assert same_owner(None, holder) is False
    assert same_owner(TARGET_HOLDER, AGENT) is False
    assert same_owner(None, None) is True
    # sessions of the agent itself
    assert holder_of(None) is AGENT
    assert holder_of(ALICE) is ALICE


def test_holder_name():
    assert holder_name(None) is None
    assert holder_name(Session('alice', 'key')) == 'alice'
    assert holder_name(TARGET_HOLDER) == 'the target'
    assert holder_name(AGENT) == 'the agent'
    assert str(TARGET_HOLDER) == 'the target'
    assert TARGET_HOLDER.name == 'target'


def test_with_storage():
    state = make()
    assert with_storage(state, 'storage', locked_by=ALICE).storages[
        'storage'] == StorageState(HOST, ALICE)
    # unchanged or unknown: the same state
    assert with_storage(state, 'storage', location=HOST) is state
    assert with_storage(state, 'missing', location=TARGET) is state


def test_diff_events_power():
    old = State(outlets={'hub': OutletState(OFF)})
    new = State(power=PowerState(ON), outlets={'hub': OutletState(ON)})
    assert diff_events(old, new) == [('TARGET', 'ON'),
                                     ('POWER', 'hub ON')]
    assert diff_events(new, new) == []


def test_diff_events_firmware():
    def power(firmware, status=OFF):
        return State(power=PowerState(status, firmware=firmware))

    assert diff_events(power('efi'), power('legacy')) == [
        ('FIRMWARE', 'legacy')]
    assert diff_events(power('efi', ON), power('legacy', OFF)) == [
        ('TARGET', OFF), ('FIRMWARE', 'legacy')]
    # the initial value is not reported, neither is its removal
    assert diff_events(power(None), power('efi')) == []
    assert diff_events(power('efi'), power(None)) == []
    assert diff_events(power('efi'), power('efi')) == []


def test_diff_events_ignore_storages():
    """The storage services publish the events of the storages."""
    old = make(location=TARGET)
    new = make(locked_by=ALICE)
    assert diff_events(old, new) == []
    assert diff_events(new, make()) == []


def test_diff_events_session_lock():
    alice, bob = Session(ALICE.name, 'k1'), Session(BOB.name, 'k2')
    assert diff_events(State(), State(owner=alice)) == [
        ('SESSION', f'LOCKED {ALICE.name}')]
    assert diff_events(State(owner=alice), State(owner=bob)) == [
        ('SESSION', f'UNLOCKED {ALICE.name}'), ('SESSION', f'LOCKED {BOB.name}')]
    # the owner renewing the lock under another name
    assert diff_events(State(owner=alice), State(owner=Session(BOB.name, 'k1'))) \
        == [('SESSION', f'UNLOCKED {ALICE.name}'), ('SESSION', f'LOCKED {BOB.name}')]
    assert diff_events(State(owner=alice), State(owner=alice)) == []


def test_diff_events_ignore_transitions_and_new_resources():
    old = State(power=PowerState(OFF))
    new = State(power=PowerState(OFF, 'powering on'),
                outlets={'hub': OutletState(ON)},
                storages={'storage': StorageState(HOST)})
    assert diff_events(old, new) == []


def test_describe_state():
    import json
    import time
    alice = Session('alice', 'key-alice')
    state = State(
        power=PowerState(ON, on_since=time.monotonic() - 10,
                         backend=ON, firmware='efi'),
        outlets={'hub': OutletState(ON, extern=True),
                 'psu': OutletState(OFF, transition='outlet on')},
        storages={'storage': StorageState(HOST, locked_by=alice),
                  'data': StorageState(TARGET, locked_by=TARGET_HOLDER),
                  'spare': StorageState(HOST)},
        owner=alice, owner_deadline=1100, owner_reason='flashing',
        idle=IdleState(timeout=60, deadline=500))
    described = describe_state(state, now=1000)
    assert json.loads(json.dumps(described)) == described
    assert 10 <= described['power'].pop('uptime') < 20
    assert described == {
        'power': {'status': ON, 'transition': None, 'backend': ON,
                  'firmware': 'efi'},
        'outlets': {'hub': {'status': ON, 'transition': None,
                            'extern': True},
                    'psu': {'status': OFF, 'transition': 'outlet on',
                            'extern': False}},
        'storages': {
            'storage': {'location': HOST, 'locked_by': 'alice'},
            'data': {'location': TARGET, 'locked_by': 'the target'},
            'spare': {'location': HOST, 'locked_by': None}},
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
        'power': {'status': UNSURE, 'transition': None, 'uptime': None,
                  'backend': None, 'firmware': None},
        'outlets': {}, 'storages': {},
        'idle': {'timeout': 0, 'remaining': None},
        'lock': {'owner': None, 'remaining': None, 'reason': None},
        'stopping': False}
    assert json.loads(json.dumps(described)) == described


def test_storage_status_text():
    assert storage_status_text(make(), 'storage') == HOST
    assert storage_status_text(make(locked_by=ALICE), 'storage') == \
        f'{HOST} (in use by alice)'
    assert storage_status_text(make(location=TARGET,
                                    locked_by=TARGET_HOLDER),
                               'storage') == \
        f'{TARGET} (in use by the target)'
    assert storage_status_text(make(), 'missing') == CONSTS.STORAGE.UNKNOWN


def test_outlet_status():
    state = State(outlets={'hub': OutletState(ON)})
    assert outlet_status(state, 'hub') == ON
    assert outlet_status(state, 'missing') == UNSURE


# -- AgentState ---------------------------------------------------------------

class Server:
    """Records the events published by the state and whether its lock was
    held meanwhile."""

    def __init__(self):
        self.agent = None
        self.events = []

    def notify(self, what, info):
        self.events.append((what, info, self.agent.held()))


@pytest.fixture
def agent():
    from mtda.state import AgentState
    server = Server()
    agent = AgentState(server)
    server.agent = agent
    agent.set_power(status=OFF)
    agent.set_outlets({'hub': True, 'lamp': True})
    agent.register_storage('storage', location=HOST)
    agent.register_storage('data', location=HOST)
    server.events.clear()
    return agent


def in_thread(func):
    """Run func in a thread, returns the thread and a list receiving its
    result or exception."""
    import threading
    result = []

    def run():
        try:
            result.append(func())
        except Exception as e:
            result.append(e)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, result


def test_reserve_sets_transitions(agent):
    r = agent.reserve(Op.POWER_ON, ALICE, transition='powering on')
    state = agent.snapshot()
    assert state.power.transition == 'powering on'
    # outlets are reserved while they are switched only
    assert state.outlets['hub'].transition is None
    assert state.outlets['lamp'].transition is None
    r.commit(status=ON)
    state = agent.snapshot()
    assert state.power == PowerState(ON)
    assert state.outlets['hub'].transition is None


def test_commit_publishes_events_outside_lock(agent):
    with agent.reserve(Op.POWER_ON, ALICE) as r:
        r.commit(status=ON)
    assert agent.server.events == [('TARGET', 'ON', False)]


def test_abort_clears_transitions(agent):
    with pytest.raises(OSError):
        with agent.reserve(Op.OUTLET_ON, ALICE, 'hub'):
            raise OSError('driver failed')
    assert agent.snapshot().outlets['hub'].transition is None
    with agent.reserve(Op.OUTLET_ON, ALICE, 'hub', timeout=0) as r:
        r.abort()
    assert agent.server.events == []


def test_set_storage(agent):
    """Storages are never reserved: they are changed at once."""
    assert agent.set_storage('storage', locked_by=ALICE) is True
    assert agent.set_storage('storage', locked_by=ALICE) is False
    assert agent.set_storage('missing', locked_by=ALICE) is False
    with agent.reserve(Op.POWER_ON, ALICE):
        thread, result = in_thread(
            lambda: agent.set_storage('storage', location=TARGET))
        thread.join(5)
        assert result == [True]
    assert agent.snapshot().storages['storage'] == StorageState(TARGET,
                                                                ALICE)
    # no event: the storage services publish them
    assert agent.server.events == []


def test_waiting_operation_proceeds_after_commit(agent):
    r = agent.reserve(Op.POWER_ON, ALICE)
    thread, result = in_thread(lambda: agent.reserve(Op.POWER_OFF, BOB,
                                                     timeout=5))
    thread.join(0.2)
    assert thread.is_alive()
    r.commit(status=ON)
    thread.join(5)
    other = result[0]
    assert other.op == Op.POWER_OFF
    assert agent.snapshot().power.transition == Op.POWER_OFF.value
    other.commit(status=OFF)


def test_timeout(agent):
    import time
    agent.reserve(Op.OUTLET_ON, ALICE, 'hub', transition='switching')
    start = time.monotonic()
    thread, result = in_thread(lambda: agent.reserve(
        Op.OUTLET_OFF, BOB, 'hub', timeout=0.2))
    thread.join(5)
    assert isinstance(result[0], Busy)
    assert str(result[0]) == "power outlet 'hub' busy (switching), gave up " \
        "after 0.2 s"
    assert time.monotonic() - start < 2


def test_reentrant_reservation_refused(agent):
    import time
    r = agent.reserve(Op.POWER_ON, ALICE, transition='powering on')
    start = time.monotonic()
    with pytest.raises(RuntimeError, match=r'cannot power on while power is '
                                           r'busy \(powering on\)'):
        agent.reserve(Op.POWER_ON, ALICE, timeout=60)
    with pytest.raises(RuntimeError, match='same operation'):
        agent.reserve(Op.POWER_OFF, ALICE, timeout=60)
    assert time.monotonic() - start < 1
    r.abort()


def test_independent_resources(agent):
    """Different outlets and power do not wait for each other."""
    agent.reserve(Op.OUTLET_ON, ALICE, 'hub')
    thread, result = in_thread(lambda: agent.reserve(
        Op.OUTLET_ON, BOB, 'lamp', timeout=0))
    thread.join(5)
    assert result[0].keys == (('outlet', 'lamp'),)
    thread, result = in_thread(lambda: agent.reserve(
        Op.POWER_ON, BOB, timeout=0))
    thread.join(5)
    assert result[0].keys == (('power',),)


def test_set_by_holder_only(agent):
    r = agent.reserve(Op.POWER_ON, ALICE)
    # the holder changes what it reserved
    assert agent.set_power(backend=ON) is True
    thread, result = in_thread(lambda: agent.set_power(status=UNSURE))
    thread.join(5)
    # a change from another thread (e.g. polling) is skipped
    assert result == [False]
    assert agent.snapshot().power.status == OFF
    r.commit(status=ON)
    assert agent.set_power(status=UNSURE) is True
    assert [e[:2] for e in agent.server.events] == [
        ('TARGET', 'ON'),
        ('TARGET', UNSURE)]


def test_reservation_ends_once(agent):
    r = agent.reserve(Op.POWER_OFF, ALICE)
    r.commit()
    with pytest.raises(RuntimeError, match='already ended'):
        r.commit()


def lock_state(agent, session, now):
    """(locked, owner, is_owner) of the target lock for session."""
    info = agent.lock_info(session, now)
    return info[0], info[1], info[4]


def test_target_lock(agent):
    agent.lock_timeout = 60
    assert agent.lock(ALICE, duration=1, now=100) is True
    assert agent.lock(BOB, duration=1, now=100) is False
    # locking again with same key re-arms the deadline
    assert agent.lock(ALICE, duration=1, now=100) is True
    assert agent.owner_of() == ALICE.name
    assert lock_state(agent, ALICE, now=100) == (True, ALICE.name, True)
    assert lock_state(agent, BOB, now=100) == (True, ALICE.name, False)
    # a lock past its deadline is reported unlocked before it is released
    assert lock_state(agent, ALICE, now=160) == (False, None, False)
    assert agent.owner_of() == ALICE.name
    # locking by the owner re-arms the deadline
    agent.lock(ALICE, duration=1, now=150)
    agent.expire_owner(now=209)
    assert agent.owner_of() == ALICE.name
    agent.expire_owner(now=210)
    assert agent.owner_of() is None
    assert agent.lock(BOB, duration=1) is True
    assert agent.unlock(ALICE) is False
    assert agent.unlock(BOB) is True
    assert [e[:2] for e in agent.server.events] == [
        ('SESSION', f'LOCKED {ALICE.name}'),
        ('SESSION', f'UNLOCKED {ALICE.name}'),
        ('SESSION', f'LOCKED {BOB.name}'), ('SESSION', f'UNLOCKED {BOB.name}')]


def test_target_lock_duration_bounds(agent):
    # duration=0 defaults to 30 minutes
    assert agent.lock(ALICE, duration=0, now=100) is True
    assert agent.lock_info(now=100)[2] == 30 * 60
    agent.unlock(ALICE)

    # Valid upper bound: 240 minutes
    assert agent.lock(ALICE, duration=240, now=100) is True
    assert agent.lock_info(now=100)[2] == 240 * 60
    agent.unlock(ALICE)

    # Negative duration and beyond 240 minutes raise ValueError
    with pytest.raises(ValueError, match="duration must be between 1 and 240 minutes"):
        agent.lock(ALICE, duration=-1)
    with pytest.raises(ValueError, match="duration must be between 1 and 240 minutes"):
        agent.lock(ALICE, duration=241)


def test_target_lock_with_reason(agent):
    agent.lock_timeout = 60
    assert agent.lock(ALICE, duration=10, reason="flashing firmware", now=100) is True
    assert agent.owner_of() == ALICE.name
    assert agent.snapshot().owner_reason == "flashing firmware"

    # Re-arming preserves reason if reason is None
    assert agent.lock(ALICE, duration=20, now=150) is True
    assert agent.snapshot().owner_reason == "flashing firmware"

    # Re-arming with new reason updates it
    assert agent.lock(ALICE, duration=20, reason="running tests", now=150) is True
    assert agent.snapshot().owner_reason == "running tests"

    # Unlocking clears reason
    assert agent.unlock(ALICE) is True
    assert agent.snapshot().owner_reason is None


def test_target_lock_with_secret_key(agent):
    alice_full = Session('alice@laptop', '11223344')
    bob_full = Session('bob@laptop', '55667788')
    agent.lock_timeout = 60
    assert agent.lock(alice_full, now=100) is True
    # owner_of returns only the public identity
    assert agent.owner_of() == 'alice@laptop'
    assert lock_state(agent, alice_full, now=100) == \
        (True, 'alice@laptop', True)
    # matching public identity without secret key is NOT owner
    assert lock_state(agent, Session('alice@laptop'), now=100) == \
        (True, 'alice@laptop', False)
    assert lock_state(agent, bob_full, now=100) == \
        (True, 'alice@laptop', False)

    # cannot unlock without secret key or with wrong key
    assert agent.unlock(Session('alice@laptop')) is False
    assert agent.unlock(bob_full) is False
    assert agent.owner_of() == 'alice@laptop'

    # unlock with correct secret key succeeds
    assert agent.unlock(alice_full) is True
    assert agent.owner_of() is None

    # events never leak secret key
    assert [e[:2] for e in agent.server.events] == [
        ('SESSION', 'LOCKED alice@laptop'),
        ('SESSION', 'UNLOCKED alice@laptop'),
    ]


# -- idle power off ------------------------------------------------------------

def test_set_idle_during_power_transition(agent):
    with agent.reserve(Op.POWER_OFF, ALICE, transition='powering off'):
        assert agent.set_idle(timeout=60) == IdleState()
        assert agent.set_idle(deadline=100) == IdleState(timeout=60)
    assert agent.snapshot().idle == IdleState(timeout=60, deadline=100)
    # no change, no new snapshot and no events
    snapshot = agent.snapshot()
    agent.set_idle(deadline=100)
    assert agent.snapshot() is snapshot
    assert agent.server.events == []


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


def test_registration(agent):
    agent.register_storage('storage', location=TARGET)
    agent.set_storage('storage', locked_by=ALICE)
    # registered again: the location is kept unless given, the holder kept
    agent.register_storage('storage')
    state = agent.snapshot()
    assert state.storages['storage'] == StorageState(TARGET, ALICE)
    agent.retain_storages(['data'])
    assert list(agent.snapshot().storages) == ['data']
    agent.set_outlet('hub', status=ON)
    agent.set_outlets({'hub': False})
    assert agent.snapshot().outlets == {'hub': OutletState(ON, extern=False)}
    agent.set_stopping()
    assert agent.snapshot().stopping is True


def test_reservation_of_ended_thread(agent):
    """A thread is not taken for the one holding a reservation because it
    reuses its identifier."""
    thread, result = in_thread(lambda: agent.reserve(Op.POWER_OFF, ALICE))
    thread.join(5)
    r = result[0]
    for _ in range(3):
        thread, result = in_thread(lambda: agent.reserve(Op.POWER_ON, BOB,
                                                         timeout=0.05))
        thread.join(5)
        assert isinstance(result[0], Busy)
    r.abort()


# -- power status of the target ----------------------------------------------

def powered(backend=None, **outlets):
    """State whose target is powered by the backend status (virtual
    machines) and outlets (name=(status, extern))."""
    return State(power=PowerState(OFF, backend=backend),
                 outlets={name: OutletState(status, extern=extern)
                          for name, (status, extern) in outlets.items()})


@pytest.mark.parametrize('backend,outlets,expected', [
    # nothing powers the target
    (None, {}, None),
    (None, {'probe': (ON, True)}, None),
    # the backend alone
    (ON, {}, ON),
    (OFF, {}, OFF),
    (UNSURE, {}, UNSURE),
    # board outlets: UNSURE > ON > OFF
    (None, {'psu1': (ON, False), 'psu2': (ON, False)}, ON),
    (None, {'psu1': (ON, False), 'psu2': (OFF, False)}, ON),
    (None, {'psu1': (OFF, False), 'psu2': (OFF, False)}, OFF),
    (None, {'psu1': (ON, False), 'psu2': (UNSURE, False)}, UNSURE),
    (None, {'psu1': (OFF, False), 'psu2': (UNSURE, False)}, UNSURE),
    # extern outlets are ignored
    (None, {'psu1': (OFF, False), 'probe': (ON, True)}, OFF),
    (None, {'psu1': (ON, False), 'probe': (UNSURE, True)}, ON),
    # backend and board outlets combined
    (OFF, {'psu1': (ON, False)}, ON),
    (ON, {'psu1': (UNSURE, False)}, UNSURE),
    (OFF, {'psu1': (OFF, False), 'probe': (ON, True)}, OFF),
])
def test_target_status(backend, outlets, expected):
    assert target_status(powered(backend, **outlets)) == expected


def test_has_board_power():
    assert has_board_power(powered()) is False
    assert has_board_power(powered(ON)) is False
    assert has_board_power(powered(probe=(ON, True))) is False
    assert has_board_power(powered(psu=(OFF, False),
                                   probe=(ON, True))) is True


@pytest.fixture
def board(agent):
    """agent whose target is powered by two board outlets (psu1, psu2)
    with an extern one (probe), all off, its power observer recording its
    calls in agent.observed."""
    agent.set_outlets({'psu1': False, 'psu2': False, 'probe': True})
    for name in ('psu1', 'psu2', 'probe'):
        agent.set_outlet(name, status=OFF)
    agent.observed = []
    agent.set_power_observer(lambda status: agent.observed.append(
        (status, agent.held())))
    agent.server.events.clear()
    return agent


def test_status_derived_from_board_outlets(board):
    agent = board
    assert agent.set_outlet('psu1', status=ON) is True
    state = agent.snapshot()
    assert state.power.status == ON
    assert state.power.on_since is not None
    # the observer is called without the lock held
    assert agent.observed == [(ON, False)]
    on_since = state.power.on_since
    # one of the redundant outlets is still on
    agent.set_outlet('psu2', status=ON)
    agent.set_outlet('psu1', status=OFF)
    assert agent.snapshot().power.status == ON
    assert agent.snapshot().power.on_since == on_since
    assert agent.observed == [(ON, False)]
    agent.set_outlet('psu2', status=OFF)
    state = agent.snapshot()
    assert state.power.status == OFF
    assert state.power.on_since is None
    assert agent.observed == [(ON, False), (OFF, False)]
    assert [e[:2] for e in agent.server.events] == [
        ('TARGET', 'ON'), ('POWER', 'psu1 ON'), ('POWER', 'psu2 ON'),
        ('POWER', 'psu1 OFF'), ('TARGET', 'OFF'), ('POWER', 'psu2 OFF')]


def test_extern_outlets_not_derived(board):
    agent = board
    agent.set_outlet('probe', status=ON)
    assert agent.snapshot().power.status == OFF
    assert agent.observed == []


def test_status_derived_from_backend(agent):
    observed = []
    agent.set_power_observer(observed.append)
    assert agent.set_power(backend=ON) is True
    assert agent.snapshot().power.status == ON
    assert observed == [ON]
    agent.set_power(backend=UNSURE)
    assert agent.snapshot().power.status == UNSURE
    # the uptime is kept while the status is not known
    assert agent.snapshot().power.on_since is not None
    assert observed == [ON, UNSURE]


def test_status_not_derived_during_transition(board):
    agent = board
    r = agent.reserve(Op.POWER_ON, ALICE)
    agent.set_outlet('psu1', status=ON)
    agent.set_power(backend=ON)
    assert agent.snapshot().power.status == OFF
    assert agent.observed == []
    r.commit()
    # the power operation sets the status itself
    assert agent.snapshot().power.status == OFF
    assert agent.observed == []


def test_status_set_explicitly_not_derived(board):
    agent = board
    agent.set_power(status=UNSURE)
    assert agent.snapshot().power.status == UNSURE
    assert agent.observed == []


def test_on_since_follows_status(agent):
    agent.set_power(status=ON)
    on_since = agent.snapshot().power.on_since
    assert on_since is not None
    agent.set_power(status=ON)
    assert agent.snapshot().power.on_since == on_since
    agent.set_power(status=UNSURE)
    assert agent.snapshot().power.on_since == on_since
    agent.set_power(status=OFF)
    assert agent.snapshot().power.on_since is None
    agent.set_power(status=ON, on_since=42)
    assert agent.snapshot().power.on_since == 42


def test_observer_failure_reported(board):
    errors = []
    board.server.error = errors.append

    def broken(status):
        raise RuntimeError('broken')

    board.set_power_observer(broken)
    assert board.set_outlet('psu1', status=ON) is True
    assert board.snapshot().power.status == ON
    assert errors == ['power observer failed: broken']


def test_record(agent):
    from mtda.state import POWER_KEY, outlet_key
    assert agent.record(POWER_KEY, 'backend', lambda: ON) is True
    assert agent.snapshot().power.backend == ON
    assert agent.record(outlet_key('none'), 'status', lambda: ON) is False
    # changed while it was read: the value read may be stale
    calls = []

    def read():
        calls.append('read')
        agent.set_outlet('hub', status=ON)
        return OFF

    assert agent.record(outlet_key('hub'), 'status', read) is False
    assert agent.snapshot().outlets['hub'].status == ON
    # in transition for another thread: not even read
    r = agent.reserve(Op.OUTLET_OFF, ALICE, 'hub')
    thread, result = in_thread(lambda: agent.record(
        outlet_key('hub'), 'status', read))
    thread.join(5)
    assert result == [False]
    assert calls == ['read']
    # the thread holding the reservation records it
    assert agent.record(outlet_key('hub'), 'status', lambda: OFF) is True
    r.abort()
    assert agent.snapshot().outlets['hub'].status == OFF


def test_storage_holders(agent):
    assert agent.storage_holders() == []
    agent.set_storage('data', locked_by=TARGET_HOLDER)
    agent.set_storage('storage', locked_by=ALICE)
    # in storage order
    assert agent.storage_holders() == [('storage', ALICE),
                                       ('data', TARGET_HOLDER)]
    agent.set_storage('storage', locked_by=None)
    assert agent.storage_holders() == [('data', TARGET_HOLDER)]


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
