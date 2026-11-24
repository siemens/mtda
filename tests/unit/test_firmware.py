# ---------------------------------------------------------------------------
# Unit tests for the firmware switch (power sequence)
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
from conftest import FakeBackend as PoweredBackend
from mtda.machine.power import TargetHooks
from mtda.session_id import Session


class FakeBackend(PoweredBackend):
    """Virtual machine whose firmware may be switched."""

    supports_firmware = True

    def __init__(self, events, fail=False):
        super().__init__(None)
        self.events = events
        self.fail_firmware = fail
        self.mode = 'efi'

    def check_firmware(self, mode):
        if mode not in ('efi', 'legacy'):
            raise ValueError(f'unsupported firmware mode: {mode}')

    def firmware(self, mode=None):
        if mode is not None:
            self.events.append('firmware')
            if self.fail_firmware:
                raise RuntimeError('qemu could not be restarted')
            self.mode = mode
        return self.mode


class Listener(TargetHooks):
    def __init__(self, events):
        self.events = events

    def before_target_start(self):
        self.events.append('before_target_start')

    def after_target_start(self):
        self.events.append('after_target_start')

    def before_target_stop(self):
        self.events.append('before_target_stop')

    def after_target_stop(self):
        self.events.append('after_target_stop')


@pytest.fixture
def firmware_server(running_server):
    events = []
    running_server.machine.backend = FakeBackend(events)
    running_server.machine.power.register(Listener(events))
    return running_server, events


def test_firmware_switch_while_on(firmware_server):
    s, events = firmware_server
    assert s.target_on() is True
    events.clear()
    assert s.target_firmware('legacy') == 'legacy'
    assert events == ['before_target_stop', 'after_target_stop', 'firmware',
                      'before_target_start', 'after_target_start']
    assert s.target_status() == CONSTS.POWER.ON


def test_firmware_switch_while_off(firmware_server):
    s, events = firmware_server
    assert s.target_status() == CONSTS.POWER.OFF
    events.clear()
    assert s.target_firmware('legacy') == 'legacy'
    assert events == ['firmware']
    assert s.target_status() == CONSTS.POWER.OFF


def test_firmware_query_and_same_mode(firmware_server):
    s, events = firmware_server
    assert s.target_on() is True
    events.clear()
    assert s.target_firmware() == 'efi'
    assert s.target_firmware('efi') == 'efi'
    assert events == []


def test_firmware_invalid_mode_keeps_target_on(firmware_server):
    s, events = firmware_server
    assert s.target_on() is True
    events.clear()
    with pytest.raises(ValueError):
        s.target_firmware('uefi')
    assert events == []
    assert s.target_status() == CONSTS.POWER.ON


def test_firmware_power_off_failure(firmware_server):
    s, events = firmware_server
    assert s.target_on() is True
    s.machine.backend.off = lambda: False
    events.clear()
    with pytest.raises(RuntimeError, match='power off failed'):
        s.target_firmware('legacy')
    assert 'firmware' not in events
    assert s.machine.backend.mode == 'efi'


def test_firmware_restart_failure_keeps_target_off(firmware_server):
    s, events = firmware_server
    s.machine.backend.fail_firmware = True
    assert s.target_on() is True
    events.clear()
    with pytest.raises(RuntimeError, match='could not be restarted'):
        s.target_firmware('legacy')
    assert events == ['before_target_stop', 'after_target_stop', 'firmware']
    assert s.target_status() == CONSTS.POWER.OFF


def test_firmware_not_supported(make_server):
    with pytest.raises(NotImplementedError,
                       match='not supported for physical machines'):
        make_server().target_firmware()


def test_firmware_refused_while_storage_leased(firmware_server):
    from mtda.state import Denied, LeaseInfo
    s, events = firmware_server
    s.state.register_storage('storage', hotplug=False)
    s.state.set_storage('storage', lease=LeaseInfo('mount', Session('alice')))
    # the target is off: it is not powered on
    assert s.target_firmware('legacy') == 'legacy'
    s.state.set_storage('storage', lease=None)
    assert s.target_on() is True
    s.state.set_storage('storage', lease=LeaseInfo('mount', Session('alice')))
    events.clear()
    with pytest.raises(Denied, match=r'cannot change firmware: shared '
                                     r'storage in use \(mounted by alice#anonymous\)'):
        s.target_firmware('efi')
    # refused before anything was done
    assert events == []
    assert s.machine.backend.mode == 'legacy'
    # nothing to change
    assert s.target_firmware('legacy') == 'legacy'


def test_firmware_without_lock_held(firmware_server):
    s, events = firmware_server
    held = []
    backend = s.machine.backend
    firmware = backend.firmware

    def checked(mode=None):
        held.append(s.state.held())
        return firmware(mode)

    backend.firmware = checked
    assert s.target_on() is True
    assert s.target_firmware('legacy') == 'legacy'
    assert held and not any(held)
    assert s.state.snapshot().power.transition is None


# -- firmware in the agent state ---------------------------------------------

@pytest.fixture
def started_firmware_server(make_server):
    """A server started with a FakeBackend supporting firmware, the events
    it notified recorded."""
    events, notified = [], []
    s = make_server()
    s.machine.backend = FakeBackend(events)
    s.machine.power.register(Listener(events))
    notify = s.notify

    def record(what, info):
        notified.append((what, info))
        notify(what, info)

    s.notify = record
    assert s.start() is True
    yield s, notified
    s.stop()


def _firmware_events(notified):
    return [e for e in notified if e[0] == CONSTS.EVENTS.FIRMWARE]


def test_firmware_in_state_after_start(started_firmware_server):
    s, notified = started_firmware_server
    assert s.state.snapshot().power.firmware == 'efi'
    # the initial value is not an event
    assert _firmware_events(notified) == []


def test_firmware_switch_recorded_and_notified(started_firmware_server):
    s, notified = started_firmware_server
    assert s.target_on() is True
    assert s.target_firmware('legacy') == 'legacy'
    assert s.state.snapshot().power.firmware == 'legacy'
    assert _firmware_events(notified) == [(CONSTS.EVENTS.FIRMWARE, 'legacy')]
    # same mode: nothing changes
    assert s.target_firmware('legacy') == 'legacy'
    assert _firmware_events(notified) == [(CONSTS.EVENTS.FIRMWARE, 'legacy')]


def test_firmware_switch_failure_keeps_state(started_firmware_server):
    s, notified = started_firmware_server
    s.machine.backend.fail_firmware = True
    with pytest.raises(RuntimeError, match='could not be restarted'):
        s.target_firmware('legacy')
    assert s.state.snapshot().power.firmware == 'efi'
    assert _firmware_events(notified) == []


def test_firmware_recorded_when_power_on_fails(started_firmware_server):
    s, notified = started_firmware_server
    assert s.target_on() is True
    power = s.machine.power
    start_target = power.start_target

    def failing():
        raise RuntimeError('power on failed')

    power.start_target = failing
    with pytest.raises(RuntimeError, match='power on failed'):
        s.target_firmware('legacy')
    power.start_target = start_target
    # the firmware was switched before the failure
    assert s.state.snapshot().power.firmware == 'legacy'
    assert _firmware_events(notified) == [(CONSTS.EVENTS.FIRMWARE, 'legacy')]
    assert s.state.snapshot().power.transition is None


def test_firmware_none_for_physical_machines(make_server):
    s = make_server()
    assert s.start() is True
    try:
        assert s.state.snapshot().power.firmware is None
    finally:
        s.stop()
