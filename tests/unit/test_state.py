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
from mtda.constants import LEASE
from mtda.session_id import Session
from mtda.state import (Busy, Denied, IdleState, LeaseInfo, Op,
                        OutletState, PowerState, State, StorageState,
                        deny_reason, describe_state, diff_events,
                        idle_deadline,
                        outlet_status, has_board_power, storage_locked,
                        storage_status_text, target_status)

ON, OFF, UNSURE = CONSTS.POWER.ON, CONSTS.POWER.OFF, CONSTS.POWER.UNSURE
HOST, TARGET = CONSTS.STORAGE.ON_HOST, CONSTS.STORAGE.ON_TARGET
ALICE = Session('alice')
BOB = Session('bob')


def make(power=OFF, location=HOST, hotplug=False, lease=None, owner=None,
         stopping=False, name='storage'):
    """State with the power of the target and a single storage."""
    return State(power=PowerState(power),
                 storages={name: StorageState(location, hotplug, lease)},
                 owner=owner,
                 stopping=stopping)


def mount(session=ALICE):
    return LeaseInfo(LEASE.MOUNT, session)


def write(session=ALICE):
    return LeaseInfo(LEASE.WRITE, session)


def export(session=ALICE):
    return LeaseInfo(LEASE.EXPORT, session)


def copy(session=ALICE):
    return LeaseInfo(LEASE.COPY, session)


def in_use(lease, name=None):
    what = 'storage' if name is None else f"storage '{name}'"
    return f'shared {what} in use ({lease.describe()})'


NOT_ON_HOST = 'shared storage not attached to host'
STOPPING = 'the agent is stopping'
UMOUNT = ", run 'storage umount' first"

# (state, op, session, kwargs, reason)
RULES = {
    # power on: storages that are not hotplugged may not be leased
    'power-on': (make(), Op.POWER_ON, ALICE, {}, None),
    'power-on-own-lease': (make(lease=mount()), Op.POWER_ON, ALICE, {},
                           in_use(mount())),
    'power-on-other-lease': (make(lease=export(BOB)), Op.POWER_ON, ALICE,
                             {}, in_use(export(BOB))),
    'power-on-hotplug-lease': (make(hotplug=True, lease=mount()),
                               Op.POWER_ON, ALICE, {}, None),
    'power-on-named-storage': (make(lease=write(), name='data'), Op.POWER_ON,
                               ALICE, {}, in_use(write(), 'data')),
    # power off: never
    'power-off-lease': (make(power=ON, lease=mount()), Op.POWER_OFF, ALICE,
                        {}, None),
    'power-off-hotplug-lease': (make(power=ON, hotplug=True,
                                     lease=export()),
                                Op.POWER_OFF, BOB, {}, None),
    # toggle: as power on when the target is off
    'toggle-off-lease': (make(lease=mount()), Op.POWER_TOGGLE, ALICE, {},
                         in_use(mount())),
    'toggle-on-lease': (make(power=ON, lease=mount()), Op.POWER_TOGGLE,
                        ALICE, {}, None),
    'toggle-unsure': (make(power=UNSURE, lease=mount()), Op.POWER_TOGGLE,
                      ALICE, {}, None),
    # firmware: as power on when the target is on
    'firmware-on-lease': (make(power=ON, lease=copy()), Op.FIRMWARE, ALICE,
                          {}, in_use(copy())),
    'firmware-off-lease': (make(lease=copy()), Op.FIRMWARE, ALICE, {},
                           None),
    'firmware-on': (make(power=ON, location=TARGET), Op.FIRMWARE, ALICE,
                    {}, None),
    # outlets: never
    'outlet-on': (make(lease=mount()), Op.OUTLET_ON, ALICE, {}, None),
    'outlet-off': (make(lease=mount()), Op.OUTLET_OFF, ALICE, {}, None),
    # to host
    'to-host': (make(location=TARGET), Op.TO_HOST, ALICE, {}, None),
    'to-host-target-on': (make(power=ON, location=TARGET), Op.TO_HOST,
                          ALICE, {}, 'target is on'),
    'to-host-power-unknown': (make(power=UNSURE, location=TARGET),
                              Op.TO_HOST, ALICE, {},
                              'target power is unknown'),
    'to-host-hotplug-on': (make(power=ON, location=TARGET, hotplug=True),
                           Op.TO_HOST, ALICE, {}, None),
    'to-host-own-lease': (make(lease=mount()), Op.TO_HOST, ALICE, {},
                          in_use(mount())),
    'to-host-other-lease': (make(lease=mount(BOB)), Op.TO_HOST, ALICE, {},
                            in_use(mount(BOB))),
    # to target
    'to-target': (make(), Op.TO_TARGET, ALICE, {}, None),
    'to-target-other-lease': (make(lease=mount(BOB)), Op.TO_TARGET, ALICE,
                              {}, in_use(mount(BOB))),
    'to-target-own-mount': (make(lease=mount()), Op.TO_TARGET, ALICE, {},
                            in_use(mount()) + UMOUNT),
    'to-target-own-export': (make(lease=export()), Op.TO_TARGET, ALICE, {},
                             in_use(export()) + UMOUNT),
    'to-target-own-write': (make(lease=write()), Op.TO_TARGET, ALICE, {},
                            in_use(write())),
    'to-target-target-on': (make(power=ON), Op.TO_TARGET, ALICE, {}, None),
    # write
    'write': (make(), Op.LEASE_WRITE, ALICE, {}, None),
    'write-stopping': (make(stopping=True), Op.LEASE_WRITE, ALICE, {},
                       STOPPING),
    'write-leased': (make(lease=mount()), Op.LEASE_WRITE, ALICE, {},
                     in_use(mount())),
    'write-not-on-host': (make(location=TARGET), Op.LEASE_WRITE, ALICE, {},
                          NOT_ON_HOST),
    # mount, export, copy
    'mount': (make(), Op.LEASE_MOUNT, ALICE, {}, None),
    'mount-stopping': (make(stopping=True), Op.LEASE_MOUNT, ALICE, {},
                       STOPPING),
    'mount-leased': (make(lease=copy(BOB)), Op.LEASE_MOUNT, ALICE, {},
                     in_use(copy(BOB))),
    'mount-to-host': (make(location=TARGET), Op.LEASE_MOUNT, ALICE, {},
                      None),
    'mount-target-on': (make(power=ON, location=TARGET), Op.LEASE_MOUNT,
                        ALICE, {}, 'shared storage cannot be attached to the '
                                   'host: target is on'),
    'mount-hotplug-target-on': (make(power=ON, location=TARGET,
                                     hotplug=True),
                                Op.LEASE_MOUNT, ALICE, {}, None),
    'export': (make(location=TARGET), Op.LEASE_EXPORT, ALICE, {}, None),
    'export-leased': (make(lease=mount()), Op.LEASE_EXPORT, ALICE, {},
                      in_use(mount())),
    'export-power-unknown': (make(power=UNSURE, location=TARGET),
                             Op.LEASE_EXPORT, ALICE, {},
                             'shared storage cannot be attached to the host:'
                             ' target power is unknown'),
    'copy': (make(), Op.LEASE_COPY, ALICE, {}, None),
    'copy-stopping': (make(stopping=True), Op.LEASE_COPY, ALICE, {},
                      STOPPING),
    'copy-leased': (make(lease=write(BOB)), Op.LEASE_COPY, ALICE, {},
                    in_use(write(BOB))),
    # more partitions
    'mount-more-own': (make(lease=mount()), Op.MOUNT, ALICE, {}, None),
    'mount-more-own-stopping': (make(lease=mount(), stopping=True), Op.MOUNT,
                                ALICE, {}, None),
    'mount-more-other': (make(lease=mount(BOB)), Op.MOUNT, ALICE, {},
                         in_use(mount(BOB))),
    'mount-more-own-export': (make(lease=export()), Op.MOUNT, ALICE, {},
                              in_use(export())),
    'mount-more-unleased': (make(), Op.MOUNT, ALICE, {}, None),
    'mount-more-unleased-stopping': (make(stopping=True), Op.MOUNT, ALICE,
                                     {}, STOPPING),
    # commit, rollback
    'commit': (make(location=TARGET), Op.COMMIT, ALICE, {}, None),
    'commit-leased': (make(lease=mount()), Op.COMMIT, ALICE, {},
                      in_use(mount())),
    'commit-target-on': (make(power=ON, location=TARGET), Op.COMMIT, ALICE,
                         {}, 'storage is locked'),
    'commit-hotplug-target-on': (make(power=ON, hotplug=True), Op.COMMIT,
                                 ALICE, {}, None),
    'rollback-leased': (make(lease=export(BOB)), Op.ROLLBACK, ALICE, {},
                        in_use(export(BOB))),
    'rollback-power-unknown': (make(power=UNSURE), Op.ROLLBACK, ALICE, {},
                               'storage is locked'),
    # release
    'release-none': (make(), Op.RELEASE, ALICE, {}, None),
    'release-own': (make(lease=mount()), Op.RELEASE, ALICE, {}, None),
    'release-other': (make(lease=mount(BOB)), Op.RELEASE, ALICE, {},
                      in_use(mount(BOB))),
    'release-other-forced': (make(lease=mount(BOB)), Op.RELEASE, ALICE,
                             {'force': True}, None),
    'release-own-copy': (make(lease=copy()), Op.RELEASE, ALICE, {},
                         'files are being copied'),
    'release-own-copy-forced': (make(lease=copy()), Op.RELEASE, ALICE,
                                {'force': True}, None),
    # inspect
    'inspect': (make(), Op.INSPECT, ALICE, {}, None),
    'inspect-not-on-host': (make(location=TARGET), Op.INSPECT, ALICE, {},
                            NOT_ON_HOST),
    'inspect-mounted': (make(lease=mount(BOB)), Op.INSPECT, ALICE, {},
                        None),
    'inspect-copied': (make(lease=copy(BOB)), Op.INSPECT, ALICE, {}, None),
    'inspect-written': (make(lease=write(BOB)), Op.INSPECT, ALICE, {},
                        in_use(write(BOB))),
    'inspect-exported': (make(lease=export()), Op.INSPECT, ALICE, {},
                         in_use(export())),
    'inspect-locked-out': (make(owner=BOB), Op.INSPECT, ALICE, {}, None),
    # end of a lease
    'end': (make(lease=write(BOB), owner=BOB, stopping=True), Op.END, ALICE,
            {}, None),
    # unknown storage
    'unknown-storage': (make(name='data'), Op.TO_HOST, ALICE, {},
                        'no shared storage device'),
}


@pytest.mark.parametrize('state,op,session,kwargs,reason', RULES.values(),
                         ids=RULES.keys())
def test_rules(state, op, session, kwargs, reason):
    assert deny_reason(state, op, session, 'storage', **kwargs) == reason


def test_target_lock_not_checked_by_deny_reason():
    # Target lock is enforced by the gate interceptor at the server boundary,
    # not within deny_reason()
    state = make(owner=BOB)
    assert deny_reason(state, Op.POWER_ON, ALICE, 'storage') is None
    assert deny_reason(state, Op.TO_HOST, ALICE, 'storage') is None


def test_holder_by_key():
    # Sessions with the same key share lease ownership
    lease = LeaseInfo(LEASE.MOUNT, Session('user1@host1', 'shared-key'))
    state = make(lease=lease)
    assert deny_reason(state, Op.MOUNT, Session('user2@host2', 'shared-key'), 'storage') is None
    assert deny_reason(state, Op.MOUNT, Session('user3@host3', 'other-key'), 'storage') == in_use(lease)
    assert deny_reason(state, Op.RELEASE, Session('user2@host2', 'shared-key'), 'storage') is None
    assert deny_reason(state, Op.RELEASE, Session('user3@host3', 'other-key'), 'storage') == in_use(lease)


def test_anonymous_holder_by_name():
    # Anonymous sessions only share lease ownership with the same name
    lease = LeaseInfo(LEASE.MOUNT, Session('alice@pc'))
    state = make(lease=lease)
    assert deny_reason(state, Op.MOUNT, Session('alice@pc'), 'storage') is None
    assert deny_reason(state, Op.MOUNT, Session('bob@pc2'), 'storage') == in_use(lease)
    assert deny_reason(state, Op.RELEASE, Session('alice@pc'), 'storage') is None
    assert deny_reason(state, Op.RELEASE, Session('bob@pc2'), 'storage') == in_use(lease)


def test_lease_of_the_agent():
    # leases taken by the agent itself (no session) are only its own
    lease = LeaseInfo(LEASE.MOUNT)
    state = make(lease=lease)
    assert deny_reason(state, Op.RELEASE, None, 'storage') is None
    assert deny_reason(state, Op.RELEASE, Session('alice', 'k1'), 'storage') == in_use(lease)


def test_storage_locked():
    assert storage_locked(make(), 'storage') is None
    assert storage_locked(make(power=ON, location=TARGET),
                          'storage') == 'target is on'
    assert storage_locked(make(lease=mount()), 'storage') == in_use(mount())
    # Target lock is not checked by storage_locked
    assert storage_locked(make(owner=BOB), 'storage') is None
    assert storage_locked(make(owner=BOB), 'storage', ALICE) is None
    assert storage_locked(make(lease=mount()), 'storage', ALICE) == in_use(mount())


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


def test_diff_events_storage():
    old = make(location=TARGET)
    new = make(lease=mount())
    assert diff_events(old, new) == [
        ('STORAGE', 'storage HOST'),
        ('STORAGE', f'storage LOCKED {in_use(mount())}')]
    assert diff_events(new, make()) == [('STORAGE', 'storage UNLOCKED HOST')]


def test_diff_events_lock_reason_changed():
    old = make(power=ON, location=TARGET)
    new = make(power=UNSURE, location=TARGET)
    assert diff_events(old, new) == [
        ('TARGET', UNSURE),
        ('STORAGE', 'storage LOCKED target power is unknown')]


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


def staged(stage, reason=None, session=ALICE):
    return LeaseInfo(LEASE.WRITE, session, stage=stage, reason=reason)


def test_diff_events_write_stages():
    # OPENED once the write lease appears, after LOCKED
    assert diff_events(make(), make(lease=staged(LEASE.WRITING))) == [
        ('STORAGE', f'storage LOCKED {in_use(write())}'),
        ('STORAGE', f'storage OPENED {ALICE}')]
    # end of the write
    assert diff_events(make(lease=staged(LEASE.WRITING)),
                       make(lease=staged(LEASE.DONE))) == [
        ('STORAGE', 'storage INITIALIZED')]
    assert diff_events(make(lease=staged(LEASE.WRITING)),
                       make(lease=staged(LEASE.FAILED, 'too many retries'))) \
        == [('STORAGE', 'storage CORRUPTED too many retries')]
    # written but the session ended
    assert diff_events(make(lease=staged(LEASE.DONE)),
                       make(lease=staged(LEASE.FAILED))) == [
        ('STORAGE', 'storage CORRUPTED')]
    # the reason of a failure changing is not reported again
    assert diff_events(make(lease=staged(LEASE.FAILED)),
                       make(lease=staged(LEASE.FAILED, 'bad'))) == []
    # the end of the lease is not a stage
    assert diff_events(make(lease=staged(LEASE.DONE)), make()) == [
        ('STORAGE', 'storage UNLOCKED HOST')]
    # other leases have no stage
    assert diff_events(make(), make(lease=mount())) == [
        ('STORAGE', f'storage LOCKED {in_use(mount())}')]
    # a write lease of another session is a new one
    assert diff_events(make(lease=staged(LEASE.DONE)),
                       make(lease=staged(LEASE.WRITING, session=BOB))) == [
        ('STORAGE', f'storage LOCKED {in_use(write(BOB))}'),
        ('STORAGE', f'storage OPENED {BOB}')]


def test_describe_state():
    import json
    import time
    alice = Session('alice', 'key-alice')
    state = State(
        power=PowerState(ON, on_since=time.monotonic() - 10,
                         backend=ON, firmware='efi'),
        outlets={'hub': OutletState(ON, extern=True),
                 'psu': OutletState(OFF, transition='outlet on')},
        storages={'storage': StorageState(
            HOST, lease=staged(LEASE.FAILED, 'disk full', session=alice)),
            'data': StorageState(TARGET, hotplug=True,
                                 transition='to host')},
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
            'storage': {'location': HOST, 'hotplug': False,
                        'lease': {'kind': LEASE.WRITE, 'session': 'alice',
                                  'stage': LEASE.FAILED,
                                  'reason': 'disk full'},
                        'transition': None},
            'data': {'location': TARGET, 'hotplug': True, 'lease': None,
                     'transition': 'to host'}},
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


def test_lease_action():
    assert LeaseInfo(LEASE.WRITE, ALICE).action == 'written'
    assert LeaseInfo(LEASE.EXPORT, ALICE).action == 'exported'
    assert LeaseInfo(LEASE.MOUNT, ALICE).action == 'mounted'
    assert LeaseInfo(LEASE.COPY, ALICE).action == 'copied'
    assert LeaseInfo('other', ALICE).action == 'other'


def test_storage_status_text():
    assert storage_status_text(make(), 'storage') == HOST
    state = make(lease=mount())
    assert storage_status_text(state, 'storage') == \
        f'{HOST} ({mount().describe()})'
    assert storage_status_text(state, 'missing') == CONSTS.STORAGE.UNKNOWN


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
    agent.register_storage('storage', hotplug=False, location=HOST)
    agent.register_storage('data', hotplug=True, location=HOST)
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
    # hotplugged storages are not involved
    assert state.storages['storage'].transition == 'powering on'
    assert state.storages['data'].transition is None
    r.commit(status=ON)
    state = agent.snapshot()
    assert state.power == PowerState(ON)
    assert state.outlets['hub'].transition is None
    assert state.storages['storage'].transition is None


def test_commit_publishes_events_outside_lock(agent):
    with agent.reserve(Op.POWER_ON, ALICE) as r:
        r.emit('STORAGE', 'storage OPENED')
        r.commit(status=ON)
    assert agent.server.events == [
        ('STORAGE', 'storage OPENED', False),
        ('TARGET', 'ON', False),
        ('STORAGE', 'storage LOCKED target is on', False)]


def test_abort_clears_transitions(agent):
    with pytest.raises(OSError):
        with agent.reserve(Op.TO_HOST, ALICE, 'storage'):
            raise OSError('driver failed')
    assert agent.snapshot().storages['storage'].transition is None
    with agent.reserve(Op.TO_HOST, ALICE, 'storage', timeout=0) as r:
        r.abort()
    assert agent.server.events == []


def test_set_write_stage(agent):
    agent.set_storage('storage', lease=staged(LEASE.WRITING))
    agent.server.events.clear()
    # only the write lease of the session
    assert agent.set_write_stage('storage', BOB, LEASE.DONE) is False
    assert agent.set_write_stage('data', ALICE, LEASE.DONE) is False
    assert agent.set_write_stage('storage', ALICE, LEASE.DONE) is True
    assert agent.set_write_stage('storage', ALICE, LEASE.DONE) is False
    assert agent.snapshot().storages['storage'].lease == staged(LEASE.DONE)
    assert agent.set_write_stage('storage', ALICE, LEASE.FAILED,
                                 'bad') is True
    assert agent.snapshot().storages['storage'].lease == \
        staged(LEASE.FAILED, 'bad')
    # a failed write stays failed
    assert agent.set_write_stage('storage', ALICE, LEASE.DONE) is False
    assert agent.set_write_stage('storage', ALICE, LEASE.FAILED) is False
    assert agent.snapshot().storages['storage'].lease == \
        staged(LEASE.FAILED, 'bad')
    assert agent.server.events == [
        ('STORAGE', 'storage INITIALIZED', False),
        ('STORAGE', 'storage CORRUPTED bad', False)]
    # no-op once the lease ended or for other leases
    agent.set_storage('storage', lease=None)
    assert agent.set_write_stage('storage', ALICE, LEASE.DONE) is False
    agent.set_storage('storage', lease=mount())
    assert agent.set_write_stage('storage', ALICE, LEASE.DONE) is False
    assert agent.snapshot().storages['storage'].lease == mount()


def test_set_write_stage_does_not_wait(agent):
    """The writer thread records the end of the write while the storage
    is reserved by the thread closing it (and waiting for the writer)."""
    agent.set_storage('storage', lease=staged(LEASE.WRITING))
    agent.server.events.clear()
    with agent.reserve(Op.END, ALICE, 'storage', transition='closing') as r:
        thread, result = in_thread(
            lambda: agent.set_write_stage('storage', ALICE, LEASE.DONE))
        thread.join(5)
        assert result == [True]
        r.commit(lease=None)
    assert agent.snapshot().storages['storage'].lease is None
    assert agent.server.events == [
        ('STORAGE', 'storage INITIALIZED', False),
        ('STORAGE', 'storage UNLOCKED HOST', False)]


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


def test_wait_then_denied(agent):
    """The rules are checked once the operation in progress ended."""
    r = agent.reserve(Op.TO_HOST, ALICE, 'storage')
    thread, result = in_thread(lambda: agent.reserve(
        Op.LEASE_MOUNT, BOB, 'storage', timeout=5))
    thread.join(0.2)
    assert thread.is_alive()
    r.commit(lease=mount(ALICE))
    thread.join(5)
    assert isinstance(result[0], Denied)
    assert result[0].reason == in_use(mount(ALICE))


def test_timeout(agent):
    import time
    agent.reserve(Op.LEASE_COPY, ALICE, 'storage', transition='copying')
    start = time.monotonic()
    thread, result = in_thread(lambda: agent.reserve(
        Op.POWER_ON, BOB, timeout=0.2))
    thread.join(5)
    assert isinstance(result[0], Busy)
    assert str(result[0]) == 'storage busy (copying), gave up after 0.2 s'
    assert time.monotonic() - start < 2


def test_reentrant_reservation_refused(agent):
    import time
    r = agent.reserve(Op.POWER_ON, ALICE, transition='powering on')
    start = time.monotonic()
    with pytest.raises(RuntimeError, match=r'cannot power on while power is '
                                           r'busy \(powering on\)'):
        agent.reserve(Op.POWER_ON, ALICE, timeout=60)
    with pytest.raises(RuntimeError, match='same operation'):
        agent.reserve(Op.TO_HOST, ALICE, 'storage', timeout=60)
    assert time.monotonic() - start < 1
    r.abort()


def test_independent_resources(agent):
    """Different storages and hotplugged storages and power do not wait
    for each other."""
    agent.reserve(Op.LEASE_MOUNT, ALICE, 'storage')
    thread, result = in_thread(lambda: agent.reserve(
        Op.LEASE_MOUNT, BOB, 'data', timeout=0))
    thread.join(5)
    result[0].abort()
    agent.reserve(Op.OUTLET_ON, ALICE, 'lamp')
    thread, result = in_thread(lambda: agent.reserve(
        Op.LEASE_EXPORT, BOB, 'data', timeout=0))
    thread.join(5)
    assert result[0].keys == (('storage', 'data'),)


def test_denied_without_waiting_reservation(agent):
    storage = StorageState(location=HOST, hotplug=False, lease=LeaseInfo(LEASE.WRITE, BOB))
    agent.update(lambda s: dataclasses.replace(s, storages={'storage': storage}))
    with pytest.raises(Denied, match='shared storage in use'):
        agent.reserve(Op.POWER_ON, ALICE)
    assert agent.snapshot().power.transition is None
    with agent.reserve(Op.POWER_OFF, None) as r:
        r.commit()


def test_set_by_holder_only(agent):
    r = agent.reserve(Op.POWER_ON, ALICE)
    # the holder changes the storages it reserved
    assert agent.set_storage('storage', location=TARGET) is True
    thread, result = in_thread(lambda: agent.set_power(status=UNSURE))
    thread.join(5)
    # a change from another thread (e.g. polling) is skipped
    assert result == [False]
    assert agent.snapshot().power.status == OFF
    r.commit(status=ON)
    assert agent.set_power(status=UNSURE) is True
    assert [e[:2] for e in agent.server.events] == [
        ('STORAGE', 'storage TARGET'),
        ('TARGET', 'ON'),
        ('STORAGE', 'storage LOCKED target is on'),
        ('TARGET', UNSURE),
        ('STORAGE', 'storage LOCKED target power is unknown')]


def test_reservation_ends_once(agent):
    r = agent.reserve(Op.POWER_OFF, ALICE)
    r.commit()
    with pytest.raises(RuntimeError, match='already ended'):
        r.commit()


def test_target_lock(agent):
    agent.lock_timeout = 60
    assert agent.lock(ALICE, duration=1, now=100) is True
    assert agent.lock(BOB, duration=1, now=100) is False
    # locking again with same key re-arms the deadline
    assert agent.lock(ALICE, duration=1, now=100) is True
    assert agent.owner_of() == ALICE.name
    assert agent.lock_state(ALICE, now=100) == (True, ALICE.name, True)
    assert agent.lock_state(BOB, now=100) == (True, ALICE.name, False)
    # a lock past its deadline is reported unlocked before it is released
    assert agent.lock_state(ALICE, now=160) == (False, None, False)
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
    assert agent.owner_remaining(now=100) == 30 * 60
    agent.unlock(ALICE)

    # Valid upper bound: 240 minutes
    assert agent.lock(ALICE, duration=240, now=100) is True
    assert agent.owner_remaining(now=100) == 240 * 60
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
    assert agent.owner_reason() == "flashing firmware"

    # Re-arming preserves reason if reason is None
    assert agent.lock(ALICE, duration=20, now=150) is True
    assert agent.owner_reason() == "flashing firmware"

    # Re-arming with new reason updates it
    assert agent.lock(ALICE, duration=20, reason="running tests", now=150) is True
    assert agent.owner_reason() == "running tests"

    # Unlocking clears reason
    assert agent.unlock(ALICE) is True
    assert agent.owner_reason() is None


def test_target_lock_with_secret_key(agent):
    alice_full = Session('alice@laptop', '11223344')
    bob_full = Session('bob@laptop', '55667788')
    agent.lock_timeout = 60
    assert agent.lock(alice_full, now=100) is True
    # owner_of returns only the public identity
    assert agent.owner_of() == 'alice@laptop'
    assert agent.lock_state(alice_full, now=100) == \
        (True, 'alice@laptop', True)
    # matching public identity without secret key is NOT owner
    assert agent.lock_state(Session('alice@laptop'), now=100) == \
        (True, 'alice@laptop', False)
    assert agent.lock_state(bob_full, now=100) == \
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
    agent.register_storage('storage', hotplug=True)
    state = agent.snapshot()
    assert state.storages['storage'] == StorageState(HOST, True)
    agent.retain_storages(['data'])
    assert list(agent.snapshot().storages) == ['data']
    agent.set_outlet('hub', status=ON)
    agent.set_outlets({'hub': False})
    assert agent.snapshot().outlets == {'hub': OutletState(ON, extern=False)}
    agent.set_stopping()
    assert agent.snapshot().stopping is True


def test_settled(agent):
    from mtda.state import POWER_KEY
    r = agent.reserve(Op.POWER_ON, ALICE, transition='powering on')
    # at once for the thread holding the reservation
    assert agent.settled(POWER_KEY).transition == 'powering on'
    thread, result = in_thread(lambda: agent.settled(POWER_KEY, timeout=0.1))
    thread.join(5)
    assert isinstance(result[0], Busy)
    thread, result = in_thread(lambda: agent.settled(POWER_KEY, timeout=5))
    thread.join(0.2)
    assert thread.is_alive()
    r.commit(status=ON)
    thread.join(5)
    assert result == [PowerState(ON)]
    assert agent.settled(('outlet', 'none')) is None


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
    assert [e[:2] for e in agent.server.events if e[0] != 'STORAGE'] == [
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


def test_lease_holders(agent):
    assert agent.lease_holders() == []
    bob = Session('bob')
    for name, lease in (('data', LeaseInfo(LEASE.EXPORT, bob)),
                        ('storage', LeaseInfo(LEASE.MOUNT, ALICE))):
        agent.set_storage(name, lease=lease)
    # in storage order
    assert agent.lease_holders() == [
        ('storage', LeaseInfo(LEASE.MOUNT, ALICE)),
        ('data', LeaseInfo(LEASE.EXPORT, bob))]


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
