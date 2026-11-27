# ---------------------------------------------------------------------------
# Unit tests for the power of the machine and the power outlets
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import re
import time

import pytest
from conftest import (FakeContext, FakeStorage, attach_input, attach_storage,
                      attach_video, fake_backend, power_drivers)

import mtda.constants as CONSTS
from mtda.exceptions import PowerError
from mtda.session_id import Session
from mtda.state import IdleState, Op, idle_deadline
from mtda.subsystem import Subsystem

OWNER = Session('alice')
OTHER = Session('bob')
# sessions without a key are anonymous, they may not lock the target
LOCKER = Session('alice', 'key-alice')

# outlets of a virtual machine (its backend powers the target): external
# equipment following the target ("hub" and "probe") and one switched by
# hand ("lamp")
OUTLETS = ('[power.hub]\ndriver = fake\nextern = yes\n'
           '[power.probe]\ndriver = fake\nextern = yes\n'
           '[power.lamp]\ndriver = fake\nfollow = no\nextern = yes\n')

# outlets of a physical machine: redundant power supplies (board outlets
# powering the target) and a debug probe switched by hand
PSUS = ('[power.psu1]\ndriver = fake\n'
        '[power.psu2]\ndriver = fake\n'
        '[power.probe]\ndriver = fake\nfollow = no\nextern = yes\n')


def expire_idle(s):
    """Arm the idle countdown of s, already expired."""
    s.state.set_idle(deadline=0)


def idle(s):
    return s.state.snapshot().idle


class Hooks(Subsystem):
    """Driver recording the hooks run before and after the target is
    switched (and target_changed() if name is given), raising in its fail
    hook."""

    def __init__(self, log, name=None, fail=None):
        super().__init__(None)
        self.log = log
        self.name = name
        self.fail = fail

    def configure(self, conf):
        pass

    def probe(self):
        return True

    def _hook(self, hook):
        self.log.append(hook if self.name is None else f'{self.name}.{hook}')
        if hook == self.fail:
            raise PowerError(f'{hook} failed')

    def before_target_start(self):
        self._hook('before_target_start')

    def after_target_start(self):
        self._hook('after_target_start')

    def before_target_stop(self):
        self._hook('before_target_stop')

    def after_target_stop(self):
        self._hook('after_target_stop')

    def target_changed(self, status):
        if self.name is not None:
            self.log.append(f'{self.name}.target_changed({status})')


def _start(s, virtual):
    """Record the calls of the power switches of s in s.log and start it."""
    s.log = []
    if virtual:
        fake_backend(s).log = s.log
    for driver in power_drivers(s).values():
        driver.log = s.log
    assert s.start() is True
    s.log.clear()
    return s


@pytest.fixture
def outlets(make_server, fake_powers):
    """A started virtual machine (powered by its backend: "target") with
    two extern outlets following it ("hub" and "probe") and one that does
    not ("lamp"). The calls of the backend, the power drivers and the hooks
    are recorded in s.log."""
    s = _start(make_server(OUTLETS), virtual=True)
    yield s
    s.stop()


@pytest.fixture
def psus(make_server, fake_powers):
    """A started physical machine powered by two board outlets ("psu1"
    and "psu2") with an extern outlet that does not follow it ("probe")."""
    s = _start(make_server(PSUS), virtual=False)
    yield s
    s.stop()


def _states(s):
    result = {name: driver.state
              for name, driver in power_drivers(s).items()}
    if s.machine.backend.supports_power:
        result['target'] = s.machine.backend.state
    return result


def _events(q):
    events = []
    while not q.empty():
        events.append(q.get())
    return events


# -- configuration -----------------------------------------------------------

def test_outlets_loaded_in_config_order(outlets):
    s = outlets
    services = s.power_services
    assert list(services) == ['hub', 'probe', 'lamp']
    assert [o.follow for o in services.values()] == [True, True, False]
    assert [o.extern for o in services.values()] == [True, True, True]
    assert [o.retries for o in services.values()] == [3, 3, 3]
    assert s.power_list() == [('hub', 'fake', True, 'OFF'),
                              ('probe', 'fake', True, 'OFF'),
                              ('lamp', 'fake', False, 'OFF')]
    # outlets take part in the lifecycle of the target
    listeners = s.machine.power.listeners
    assert [listeners.index(o) for o in services.values()] == [0, 1, 2]


def test_outlet_retries_setting(make_server, fake_powers):
    s = make_server('[power.hub]\ndriver = fake\nretries = 5\n')
    assert s.power_services['hub'].retries == 5
    with pytest.raises(ValueError, match=r'\[power.hub\] retries must be at '
                                         'least 1'):
        make_server('[power.hub]\ndriver = fake\nretries = 0\n')


def test_follow_no_requires_extern(make_server, fake_powers):
    with pytest.raises(ValueError, match=re.escape(
            '[power.lamp] follow = no requires extern = yes')):
        make_server('[power.lamp]\ndriver = fake\nfollow = no\n')
    s = make_server('[power.psu]\ndriver = fake\n'
                    '[power.fan]\ndriver = fake\nextern = yes\n')
    assert s.power_services['psu'].extern is False
    assert s.power_services['fan'].follow is True


@pytest.mark.parametrize('section', ['power.power', 'power.primary',
                                     'power.a b'])
def test_invalid_outlet_names_rejected(make_server, section):
    with pytest.raises(RuntimeError, match='invalid power section'):
        make_server(f'[{section}]\ndriver = shellcmd\n')


def test_target_power_section_rejected(make_server, fake_powers):
    with pytest.raises(RuntimeError, match=re.escape(
            'invalid power section [power]: power outlets are configured in '
            '[power.<name>]')):
        make_server('[power]\ndriver = fake\n')


def test_unknown_outlet(outlets):
    with pytest.raises(RuntimeError, match="unknown power outlet 'nope'"):
        outlets.power_on('nope')


def test_outlets_reloaded(outlets, make_server):
    s = outlets
    old = list(s.power_services.values())
    s.load_config(config_files=s.loaded_config.files)
    assert not set(old) & set(s.machine.power.listeners)
    assert list(s.power_services) == ['hub', 'probe', 'lamp']


# -- virtual machines: outlets following the target --------------------------

def test_outlets_follow_target(outlets):
    s = outlets
    attach_video(s, Hooks(s.log))
    assert s.target_on() is True
    # outlets on after the target, in configuration order
    assert s.log == ['before_target_start', 'target.on', 'hub.on',
                     'probe.on', 'after_target_start']
    assert _states(s) == {'target': 'ON', 'hub': 'ON', 'probe': 'ON',
                          'lamp': 'OFF'}
    s.log.clear()
    assert s.target_off() is True
    # off in the same order, before the target
    assert s.log == ['before_target_stop', 'hub.off', 'probe.off',
                     'target.off', 'after_target_stop']
    assert _states(s) == {'target': 'OFF', 'hub': 'OFF', 'probe': 'OFF',
                          'lamp': 'OFF'}


@pytest.mark.parametrize('config,virtual,non_follower,expected', [
    (OUTLETS, True, 'lamp',
     {'target': 'OFF', 'hub': 'OFF', 'probe': 'OFF', 'lamp': 'ON'}),
    (PSUS, False, 'probe',
     {'psu1': 'OFF', 'psu2': 'OFF', 'probe': 'ON'}),
], ids=['virtual', 'physical'])
def test_target_off_when_agent_starts_and_stops(make_server, fake_powers,
                                                config, virtual,
                                                non_follower, expected):
    s = make_server(config)
    if virtual:
        fake_backend(s).state = CONSTS.POWER.ON
    powers = power_drivers(s)
    for driver in powers.values():
        driver.state = CONSTS.POWER.ON
    assert s.start() is True
    assert _states(s) == expected
    # the status of the outlets left as they are is known
    assert s.power_status(non_follower) == CONSTS.POWER.ON
    # also switched off when stopped
    if virtual:
        powers['hub'].state = CONSTS.POWER.ON
    else:
        assert s.target_on() is True
    s.stop()
    assert _states(s) == expected


def test_outlet_already_switched_not_switched_again(outlets):
    s = outlets
    s.power_services['hub'].driver.state = CONSTS.POWER.ON
    assert s.target_on() is True
    assert s.log == ['target.on', 'probe.on']


def test_outlet_exception_fails_power_off(outlets, capsys, monkeypatch):
    s = outlets
    attach_video(s, Hooks(s.log, 'video'))

    def broken():
        raise OSError('relay gone')

    assert s.target_on() is True
    s.log.clear()
    monkeypatch.setattr(s.power_services['probe'].driver, 'off', broken)
    assert s.target_off() is False
    assert "power outlet 'probe' could not be switched off: relay gone" in \
        capsys.readouterr().err
    # every step is run, the target may still be on: not after_target_stop
    assert s.log == ['video.before_target_stop', 'hub.off', 'target.off',
                     f'video.target_changed({CONSTS.POWER.UNSURE})']
    assert s.target_status() == CONSTS.POWER.UNSURE
    assert _states(s)['hub'] == CONSTS.POWER.OFF


@pytest.mark.parametrize('fixture_name,non_follower,expected', [
    ('outlets', 'lamp',
     {'target': 'OFF', 'hub': 'OFF', 'probe': 'OFF', 'lamp': 'ON'}),
    ('psus', 'probe',
     {'psu1': 'OFF', 'psu2': 'OFF', 'probe': 'ON'}),
])
def test_idle_power_off_follows_target(request, fixture_name, non_follower,
                                       expected):
    s = request.getfixturevalue(fixture_name)
    s.target_on()
    s.power_on(non_follower)
    expire_idle(s)
    s.machine.power.check_idle()
    # the outlet that does not follow the target is left on
    assert _states(s) == expected
    assert s.target_status() == CONSTS.POWER.OFF


def test_refresh_reads_backend_and_outlets(outlets):
    s = outlets
    q = s.subscribe()
    powers = power_drivers(s)
    powers['hub'].state = CONSTS.POWER.ON
    powers['lamp'].state = CONSTS.POWER.ON
    s.machine.power.refresh()
    # recorded, nothing switched
    assert s.log == []
    assert s.power_status('hub') == CONSTS.POWER.ON
    assert s.power_status('lamp') == CONSTS.POWER.ON
    # extern outlets do not power the target
    assert s.target_status() == CONSTS.POWER.OFF
    events = _events(q)
    assert ('EVT', b'POWER hub ON') in events
    assert ('EVT', b'POWER lamp ON') in events
    s.machine.backend.state = CONSTS.POWER.ON
    s.machine.power.refresh()
    assert s.target_status() == CONSTS.POWER.ON
    # outlets do not follow changes made outside of the agent
    assert s.log == []
    assert ('EVT', b'TARGET ON') in _events(q)


def test_outlet_switched_by_name(outlets):
    s = outlets
    q = s.subscribe()
    assert s.power_on('lamp') is True
    assert s.log == ['lamp.on']
    assert s.power_status('lamp') == CONSTS.POWER.ON
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.power_toggle('lamp') == CONSTS.POWER.OFF
    assert s.power_off('hub') is True
    assert s.log == ['lamp.on', 'lamp.off']
    events = _events(q)
    assert ('EVT', b'POWER lamp ON') in events
    assert ('EVT', b'POWER lamp OFF') in events
    assert not any(data.startswith(b'TARGET') for _, data in events)


def test_follower_switched_on_its_own(outlets):
    s = outlets
    assert s.target_on() is True
    assert s.power_off('hub') is True
    # extern outlets do not power the target
    assert s.target_status() == CONSTS.POWER.ON
    assert s.power_list()[0] == ('hub', 'fake', True, 'OFF')
    assert s.power_on('hub') is True
    assert s.log == ['target.on', 'hub.on', 'probe.on', 'hub.off', 'hub.on']


def test_outlet_does_not_run_hooks(outlets):
    s = outlets
    attach_video(s, Hooks(s.log))
    s.power_on('hub')
    s.power_off('hub')
    assert s.log == ['hub.on', 'hub.off']


def test_outlet_switch_failure_reported(outlets, capsys):
    s = outlets
    s.power_services['lamp'].driver.fail = True
    assert s.power_on('lamp') is False
    assert s.log == ['lamp.on'] * 3
    assert "power outlet 'lamp' could not be switched on" in \
        capsys.readouterr().err
    assert s.power_toggle('lamp') == CONSTS.POWER.UNSURE


def test_target_power_event(running_server):
    s = running_server
    q = s.subscribe()
    s.target_on()
    events = _events(q)
    assert ('EVT', b'TARGET ON') in events
    assert not any(data.startswith(b'POWER') for _, data in events)


def _published(q, prefix):
    """Events of q starting with prefix (bytes)."""
    return [data for _, data in _events(q) if data.startswith(prefix)]


def test_outlet_events_published_once(outlets):
    """The power service publishes the status of its outlet when it
    changed, switched or polled, once."""
    s = outlets
    q = s.subscribe()
    assert s.power_on('lamp') is True
    # already on: nothing switched, nothing published
    assert s.power_on('lamp') is True
    assert _published(q, b'POWER') == [b'POWER lamp ON']
    # changed outside of the agent: published by the poll, once
    power_drivers(s)['lamp'].state = CONSTS.POWER.OFF
    s.machine.power.refresh()
    s.machine.power.refresh()
    assert _published(q, b'POWER') == [b'POWER lamp OFF']


def test_target_events_published_once(outlets):
    """The power of the machine publishes the status of the target when
    it changed: once per start or stop, once when it changed outside of
    the agent."""
    s = outlets
    q = s.subscribe()
    assert s.target_on() is True
    assert s.target_on() is True
    assert _published(q, b'TARGET') == [b'TARGET ON']
    assert s.target_off() is True
    assert s.target_off() is True
    assert _published(q, b'TARGET') == [b'TARGET OFF']
    s.machine.backend.state = CONSTS.POWER.ON
    s.machine.power.refresh()
    s.machine.power.refresh()
    # read again by an operation: known already
    assert s.target_on() is True
    assert _published(q, b'TARGET') == [b'TARGET ON']


def test_power_observer_failure_reported(psus, capsys):
    """The power observer of the machine reports its failures, the change
    is recorded anyway."""
    s = psus
    power = s.machine.power

    def broken(status):
        raise RuntimeError('broken')

    power._changed_outside = broken
    assert s.power_on('psu1') is True
    assert s.target_status() == CONSTS.POWER.ON
    assert 'power observer failed: broken' in capsys.readouterr().err


def test_servicer_power(outlets):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    s = outlets
    servicer = MtdaServicer(s)
    r = servicer.PowerList(mtda_pb2.Empty(), FakeContext())
    assert [(p.name, p.driver, p.follow, p.status) for p in r.switches] == \
        s.power_list()
    request = mtda_pb2.PowerRequest(name='lamp')
    assert servicer.PowerOn(request, FakeContext()).value is True
    assert servicer.PowerStatus(request, FakeContext()).status == 'ON'
    r = servicer.TargetStatus(mtda_pb2.Empty(), FakeContext())
    assert r.status == 'OFF'
    assert servicer.PowerToggle(request, FakeContext()).status == 'OFF'
    assert servicer.PowerOff(mtda_pb2.PowerRequest(name='hub'),
                             FakeContext()).value is True
    with pytest.raises(RuntimeError, match="unknown power outlet 'nope'"):
        servicer.PowerOn(mtda_pb2.PowerRequest(name='nope'), FakeContext())
    assert servicer.TargetOn(mtda_pb2.Empty(), FakeContext()).value is True
    assert s.target_status() == CONSTS.POWER.ON


# -- physical machines: board outlets powering the target --------------------

def test_board_outlets_power_physical_target(psus):
    s = psus
    attach_video(s, Hooks(s.log))
    assert s.machine.power.controllable is True
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.target_on() is True
    assert s.log == ['before_target_start', 'psu1.on', 'psu2.on',
                     'after_target_start']
    assert s.target_status() == CONSTS.POWER.ON
    s.log.clear()
    assert s.target_off() is True
    # the same order
    assert s.log == ['before_target_stop', 'psu1.off', 'psu2.off',
                     'after_target_stop']
    assert s.target_status() == CONSTS.POWER.OFF
    # the probe is left as it is
    assert _states(s)['probe'] == CONSTS.POWER.OFF


def test_physical_target_toggle(psus):
    s = psus
    assert s.target_toggle() == CONSTS.POWER.ON
    assert s.target_toggle() == CONSTS.POWER.OFF
    assert s.log == ['psu1.on', 'psu2.on', 'psu1.off', 'psu2.off']


def test_physical_power_on_failure_stops_target(psus, capsys):
    s = psus
    attach_video(s, Hooks(s.log, 'video'))
    s.power_services['psu2'].driver.fail = True
    assert s.target_on() is False
    # psu2 already off is not switched again
    assert s.log == ['video.before_target_start', 'psu1.on'] + \
        ['psu2.on'] * 3 + ['video.before_target_stop', 'psu1.off',
                           'video.after_target_stop',
                           f'video.target_changed({CONSTS.POWER.OFF})']
    assert s.target_status() == CONSTS.POWER.OFF
    err = capsys.readouterr().err
    assert err.count("power outlet 'psu2' could not be switched on") == 1


def test_physical_power_on_failure_unsure(psus):
    s = psus
    attach_video(s, Hooks(s.log, 'video'))
    powers = power_drivers(s)
    powers['psu2'].fail = True
    powers['psu2'].state = CONSTS.POWER.UNSURE
    assert s.target_on() is False
    # it could not be switched off either: not after_target_stop()
    assert 'video.after_target_stop' not in s.log
    assert s.log[-1] == f'video.target_changed({CONSTS.POWER.UNSURE})'
    assert s.target_status() == CONSTS.POWER.UNSURE
    assert powers['psu1'].state == CONSTS.POWER.OFF


def test_physical_power_off_failure(psus, capsys):
    s = psus
    attach_video(s, Hooks(s.log, 'video'))
    assert s.target_on() is True
    s.log.clear()
    s.power_services['psu2'].driver.fail = True
    assert s.target_off() is False
    # every board outlet is switched off, the target is still on
    assert s.log == ['video.before_target_stop', 'psu1.off'] + \
        ['psu2.off'] * 3 + [f'video.target_changed({CONSTS.POWER.ON})']
    assert s.target_status() == CONSTS.POWER.ON
    assert "power outlet 'psu2' could not be switched off" in \
        capsys.readouterr().err


def test_redundant_power_supplies(psus):
    s = psus
    attach_video(s, Hooks(s.log, 'video'))
    assert s.target_on() is True
    q = s.subscribe()
    s.log.clear()
    # one power supply switched off: the target keeps running
    assert s.power_off('psu2') is True
    assert s.target_status() == CONSTS.POWER.ON
    assert s.log == ['psu2.off']
    # both are off: so is the target
    assert s.power_off('psu1') is True
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.log == ['psu2.off', 'psu1.off',
                     f'video.target_changed({CONSTS.POWER.OFF})']
    assert s.machine.power.uptime() == 0
    events = [data for _, data in _events(q)]
    # the outlet first, then the target it powers
    assert events == [b'POWER psu2 OFF', b'POWER psu1 OFF', b'TARGET OFF']


def test_board_outlet_switched_on_by_hand(psus):
    s = psus
    attach_video(s, Hooks(s.log, 'video'))
    storage = attach_storage(s, FakeStorage(s.driver_ctx))
    assert s.power_on('psu1') is True
    # powered on without the agent: no power sequence
    assert s.target_status() == CONSTS.POWER.ON
    assert s.power_on('psu2') is True
    assert s.log == ['psu1.on', f'video.target_changed({CONSTS.POWER.ON})',
                     'psu2.on']
    # the storage cannot be used while the target is on
    with pytest.raises(RuntimeError, match='while the target is on'):
        storage.to_host(session=OWNER)


def test_physical_power_on_with_mixed_board_outlets(psus):
    s = psus
    assert s.target_on() is True
    assert s.power_off('psu2') is True
    s.log.clear()
    # one board outlet on: the target is on
    assert s.target_on() is True
    assert s.log == []
    assert s.target_status() == CONSTS.POWER.ON
    assert s.target_off() is True
    assert s.log == ['psu1.off']


def test_physical_refresh_derives_target_status(psus):
    s = psus
    attach_video(s, Hooks(s.log, 'video'))
    assert s.target_on() is True
    s.log.clear()
    q = s.subscribe()
    powers = power_drivers(s)
    powers['psu1'].state = CONSTS.POWER.OFF
    s.machine.power._status_check()
    assert s.target_status() == CONSTS.POWER.ON
    powers['psu2'].state = CONSTS.POWER.OFF
    s.machine.power._status_check()
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.log == [f'video.target_changed({CONSTS.POWER.OFF})']
    assert (b'TARGET OFF') in [data for _, data in _events(q)]


def test_stale_status_refreshed_before_switching(psus):
    s = psus
    attach_video(s, Hooks(s.log, 'video'))
    assert s.target_on() is True
    s.log.clear()
    # switched off outside of the agent, not detected yet
    for driver in power_drivers(s).values():
        driver.state = CONSTS.POWER.OFF
    assert s.state.snapshot().power.status == CONSTS.POWER.ON
    assert s.target_on() is True
    assert s.log == [f'video.target_changed({CONSTS.POWER.OFF})',
                     'video.before_target_start', 'psu1.on', 'psu2.on',
                     'video.after_target_start',
                     f'video.target_changed({CONSTS.POWER.ON})']
    assert s.target_status() == CONSTS.POWER.ON


def test_physical_without_board_outlets_assumed_on(make_server, fake_powers):
    s = make_server('[power.probe]\ndriver = fake\nfollow = no\n'
                    'extern = yes\n'
                    '[power.fan]\ndriver = fake\nextern = yes\n')
    log = []
    attach_video(s, Hooks(log))
    assert s.start() is True
    assert log == ['after_target_start']
    # extern outlets do not power the target
    assert s.machine.power.controllable is False
    assert s.target_status() == CONSTS.POWER.ON
    assert s.machine.power.is_owner(OTHER) is True
    # switched by hand only
    assert s.power_on('probe') is True
    assert s.target_status() == CONSTS.POWER.ON
    expire_idle(s)
    s.machine.power.check_idle()
    assert s.power_services['probe'].driver.state == CONSTS.POWER.ON
    s.stop()


# -- failure of a start means a full stop ------------------------------------

STEPS = [
    ('before_target_start', None, None),
    ('backend_off', 'the target could not be switched on', ('target.on', 1)),
    ('backend_raise', 'the target could not be switched on: controller unreachable',
     ('target.on', 1)),
    ('outlet', "power outlet 'probe' could not be switched on", ('probe.on', 3)),
    ('after_target_start', None, None),
    ('power_on_script', 'power on script failed: script failed', None),
]


@pytest.mark.parametrize('step,expected_err,expected_count', STEPS,
                         ids=[s[0] for s in STEPS])
def test_failed_start_stops_target(outlets, monkeypatch, capsys, step,
                                   expected_err, expected_count):
    s = outlets
    attach_video(s, Hooks(s.log, 'video'))
    backend = s.machine.backend
    power = s.machine.power
    monkeypatch.setattr(power, 'run_off_script',
                        lambda: s.log.append('off script'))
    if step in ('before_target_start', 'after_target_start'):
        s.video_service.driver.fail = step
    elif step == 'backend_off':
        backend.fail = True
    elif step == 'backend_raise':
        def broken():
            s.log.append('target.on')
            backend.state = CONSTS.POWER.UNSURE
            raise OSError('controller unreachable')
        monkeypatch.setattr(backend, 'on', broken)
    elif step == 'outlet':
        s.power_services['probe'].driver.fail = True
    else:
        def broken():
            raise RuntimeError('script failed')
        monkeypatch.setattr(power, 'run_on_script', broken)
    assert s.target_on() is False
    # the complete stop sequence ran
    stop = s.log[s.log.index('off script'):]
    assert stop[:2] == ['off script', 'video.before_target_stop']
    assert 'target.off' in stop
    assert stop[-2:] == ['video.after_target_stop',
                         f'video.target_changed({CONSTS.POWER.OFF})']
    if step in ('before_target_start', 'backend_off', 'backend_raise'):
        assert 'hub.on' not in s.log
    if expected_count is not None:
        op, count = expected_count
        assert s.log.count(op) == count
    err = capsys.readouterr().err
    if expected_err is not None:
        assert err.count(expected_err) == 1
    # following outlets are off
    assert _states(s) == {'target': 'OFF', 'hub': 'OFF', 'probe': 'OFF',
                          'lamp': 'OFF'}
    assert s.target_status() == CONSTS.POWER.OFF
    assert [e for e in s.log if 'target_changed' in e] == \
        [f'video.target_changed({CONSTS.POWER.OFF})']
    assert s.state.snapshot().power.transition is None


def test_failed_start_failing_stop_unsure(outlets, monkeypatch):
    s = outlets
    attach_video(s, Hooks(s.log, 'video', fail='after_target_start'))
    s.power_services['hub'].driver.fail = True
    s.power_services['hub'].driver.state = CONSTS.POWER.ON
    assert s.target_on() is False
    # the hub could not be switched off: the target may still be on
    assert 'video.after_target_stop' not in s.log
    assert s.log[-1] == f'video.target_changed({CONSTS.POWER.UNSURE})'
    assert s.target_status() == CONSTS.POWER.UNSURE
    assert _states(s)['probe'] == CONSTS.POWER.OFF


# -- reservations of the agent state -----------------------------------------

def test_no_lock_held_during_driver_calls(outlets, monkeypatch):
    s = outlets
    held = []
    switches = list(power_drivers(s).values()) + \
        [s.machine.backend]
    for switch in switches:
        for call in ('on', 'off', 'status'):
            original = getattr(switch, call)

            def checked(original=original):
                held.append(s.state.held())
                return original()
            monkeypatch.setattr(switch, call, checked)
    attach_video(s, Hooks(s.log))
    s.video_service.driver.before_target_start = lambda: held.append(s.state.held())
    assert s.target_on() is True
    assert s.power_toggle('lamp') == CONSTS.POWER.ON
    assert s.target_off() is True
    s.machine.power.refresh()
    assert held and not any(held)


def test_concurrent_power_on_waits(outlets, monkeypatch):
    import threading
    s = outlets
    powering, release = threading.Event(), threading.Event()
    backend = s.machine.backend
    calls = []

    def on():
        calls.append('on')
        powering.set()
        release.wait(5)
        return type(backend).on(backend)

    monkeypatch.setattr(backend, 'on', on)
    results = []
    first = threading.Thread(target=lambda: results.append(s.target_on()),
                             daemon=True)
    second = None
    status = None
    statuses = []
    first.start()
    try:
        assert powering.wait(5)
        second = threading.Thread(target=lambda: results.append(s.target_on()),
                                  daemon=True)
        second.start()
        status = threading.Thread(target=lambda: statuses.append(
            s.target_status()), daemon=True)
        status.start()
        status.join(5)
        second.join(0.2)
        assert second.is_alive()
        # the status does not wait: it reports the status recorded before
        # the power on
        assert not status.is_alive()
        assert statuses == [CONSTS.POWER.OFF]
    finally:
        release.set()
        first.join(5)
        if second is not None:
            second.join(5)
        if status is not None:
            status.join(5)
    # the second one found the target on
    assert results == [True, True]
    assert calls == ['on']


def test_status_from_power_script(outlets):
    """The power scripts (and hooks) get the status recorded so far: the
    target is reported on once it was switched on."""
    s = outlets
    statuses = []
    attach_video(s, Hooks(s.log))
    s.video_service.driver.after_target_start = lambda: statuses.append(
        (s.target_status(), s.power_status('hub')))
    assert s.target_on() is True
    assert statuses == [(CONSTS.POWER.ON, CONSTS.POWER.ON)]
    assert s.target_status() == CONSTS.POWER.ON


def test_busy_power(outlets, monkeypatch):
    import threading
    from mtda.state import Busy
    s = outlets
    monkeypatch.setattr(CONSTS.STATE, 'WAIT_TIMEOUT', 0.2)
    powering, release = threading.Event(), threading.Event()
    attach_video(s, Hooks(s.log))
    s.video_service.driver.after_target_start = lambda: powering.set() or release.wait(5)
    thread = threading.Thread(target=s.target_on, daemon=True)
    thread.start()
    try:
        assert powering.wait(5)
        with pytest.raises(Busy, match=r'power busy \(powering on\)'):
            s.target_off()
        # outlets are only reserved while they are switched
        assert s.power_on('lamp') is True
        assert s.power_status('hub') == CONSTS.POWER.ON
        # the status thread does not wait
        s.machine.power._status_check()
    finally:
        release.set()
        thread.join(5)


def test_power_script_may_switch_outlets(outlets):
    """A power script may power-cycle an outlet following the target."""
    s = outlets
    results = []
    attach_video(s, Hooks(s.log))
    s.video_service.driver.after_target_start = lambda: results.append(
        (s.power_off('hub'), s.power_on('hub')))
    assert s.target_on() is True
    assert results == [(True, True)]
    assert s.log == ['before_target_start', 'target.on', 'hub.on',
                     'probe.on', 'hub.off', 'hub.on']


def test_outlet_busy_fails_start(outlets, monkeypatch):
    """An outlet switched by another session is waited for, failing to
    acquire its operation lock fails the start."""
    import threading
    s = outlets
    monkeypatch.setattr(CONSTS.STATE, 'WAIT_TIMEOUT', 0.2)
    op = s.power_services['hub']._op
    reserved = []
    thread = threading.Thread(target=lambda: reserved.append(
        op.try_acquire()), daemon=True)
    thread.start()
    thread.join(5)
    assert reserved == [True]
    try:
        errors = []
        s.error = lambda msg: errors.append(msg)
        assert s.target_on() is False
        assert errors == ["power outlet 'hub' could not be switched on",
                          "power outlet 'hub' could not be switched off"]
        assert s.log == ['target.on', 'target.off']
        # the hub may be on
        assert s.target_status() == CONSTS.POWER.UNSURE
    finally:
        op._holder = None
        op._lock.release()


def test_power_script_may_not_power_target(outlets):
    import time
    s = outlets
    errors = []
    attach_video(s, Hooks(s.log))

    def after_target_start():
        start = time.monotonic()
        try:
            s.target_off()
        except RuntimeError as e:
            errors.append((str(e), time.monotonic() - start))

    s.video_service.driver.after_target_start = after_target_start
    assert s.target_on() is True
    assert len(errors) == 1
    assert 'same operation' in errors[0][0]
    assert errors[0][1] < 1


@pytest.mark.parametrize('fixture_name,virtual', [
    ('outlets', True),
    ('psus', False),
])
def test_refresh_skipped_while_powering(request, fixture_name, virtual):
    s = request.getfixturevalue(fixture_name)
    r = s.state.reserve(Op.POWER_ON, 'x')
    try:
        if virtual:
            s.machine.backend.state = CONSTS.POWER.ON
        else:
            assert s.power_on('psu1') is True
            assert s.power_on('psu2') is True
        s.machine.power.refresh()
        assert s.state.snapshot().power.status == CONSTS.POWER.OFF
    finally:
        r.abort()
    # learnt with the next refresh
    s.machine.power.refresh()
    assert s.state.snapshot().power.status == CONSTS.POWER.ON


def test_refresh_does_not_record_stale_status(outlets, monkeypatch):
    """An outlet switched while the status thread reads it waits for the
    status thread and keeps the status it was switched to."""
    import threading
    s = outlets
    lamp = s.power_services['lamp'].driver
    status = lamp.status
    switched = []
    threads = []

    def slow():
        result = status()
        if not threads:
            thread = threading.Thread(target=lambda: switched.append(
                s.power_on('lamp')), daemon=True)
            threads.append(thread)
            thread.start()
            # waits for the status thread to release the outlet
            thread.join(0.2)
            assert thread.is_alive()
        return result

    monkeypatch.setattr(lamp, 'status', slow)
    s.machine.power._status_check()
    threads[0].join(5)
    assert switched == [True]
    assert s.power_status('lamp') == CONSTS.POWER.ON


def test_refresh_skips_outlet_being_switched(psus):
    """The status poller skips an outlet whose operation lock is held
    (it is being switched): its status is learnt with the next refresh."""
    import threading
    s = psus
    op = s.power_services['probe']._op
    acquired = []
    thread = threading.Thread(target=lambda: acquired.append(
        op.try_acquire()), daemon=True)
    thread.start()
    thread.join(5)
    assert acquired == [True]
    probe = power_drivers(s)['probe']
    probe.state = CONSTS.POWER.ON
    try:
        s.machine.power._status_check()
        assert s.power_status('probe') == CONSTS.POWER.OFF
    finally:
        op._holder = None
        op._lock.release()
    s.machine.power._status_check()
    assert s.power_status('probe') == CONSTS.POWER.ON


def test_board_outlet_changed_outside_publishes_target(psus):
    """A board outlet switched outside of the agent changes the status of
    the target (TARGET published, listeners told), an extern one does
    not."""
    s = psus
    attach_video(s, Hooks(s.log, 'video'))
    q = s.subscribe()
    powers = power_drivers(s)
    powers['probe'].state = CONSTS.POWER.ON
    s.machine.power._status_check()
    assert [data for _, data in _events(q)] == [b'POWER probe ON']
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.log == []
    powers['psu1'].state = CONSTS.POWER.ON
    s.machine.power._status_check()
    events = [data for _, data in _events(q)]
    assert events == [b'POWER psu1 ON', b'TARGET ON']
    assert s.target_status() == CONSTS.POWER.ON
    assert s.log == [f'video.target_changed({CONSTS.POWER.ON})']


def test_refresh_skips_power_reserved_by_another_thread(outlets):
    import threading
    s = outlets
    reserved = []
    thread = threading.Thread(target=lambda: reserved.append(
        s.state.reserve(Op.POWER_ON, 'x')), daemon=True)
    thread.start()
    thread.join(5)
    calls = []
    try:
        status = s.machine.backend.status
        s.machine.backend.status = lambda: calls.append('status') or status()
        s.machine.power.refresh()
        assert calls == []
    finally:
        if reserved:
            reserved[0].abort()
    s.machine.power.refresh()
    assert calls == ['status']


def test_idle_power_off_retried_when_busy(outlets):
    import threading
    s = outlets
    s.target_on()
    reserved = []
    thread = threading.Thread(target=lambda: reserved.append(
        s.state.reserve(Op.POWER_ON, 'x')), daemon=True)
    thread.start()
    thread.join(5)
    try:
        expire_idle(s)
        s.machine.power.check_idle()
        assert s.machine.backend.state == CONSTS.POWER.ON
    finally:
        if reserved:
            reserved[0].abort()
    s.machine.power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.OFF
    assert idle(s).deadline is None


def at(monkeypatch, now):
    """Let the power of the machine see now as the current time."""
    import types
    monkeypatch.setattr('mtda.machine.power.time', types.SimpleNamespace(
        time=lambda: now, monotonic=time.monotonic))


def test_idle_power_off_after_timeout(outlets, monkeypatch):
    s = outlets
    power = s.machine.power
    s.target_on()
    assert idle(s).timeout == CONSTS.DEFAULTS.POWER_TIMEOUT * 60
    at(monkeypatch, 1000)
    power.start_idle_countdown()
    assert idle(s).deadline == 1000 + idle(s).timeout
    at(monkeypatch, 1000 + idle(s).timeout - 1)
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.ON
    at(monkeypatch, 1000 + idle(s).timeout)
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.OFF
    assert idle(s).deadline is None


def test_idle_power_off_postponed_while_locked(outlets):
    s = outlets
    power = s.machine.power
    s.target_on()
    assert s.target_lock(session=LOCKER) is True
    expire_idle(s)
    snapshot = s.state.snapshot()
    for _ in range(3):
        power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.ON
    # nothing is written while locked
    assert s.state.snapshot() is snapshot
    # powered off once the timeout elapsed after the end of the lock
    assert idle_deadline(snapshot) == \
        snapshot.owner_deadline + idle(s).timeout


def test_idle_power_off_after_unlock(outlets, monkeypatch):
    s = outlets
    power = s.machine.power
    s.target_on()
    assert s.target_lock(session=LOCKER) is True
    expire_idle(s)
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.ON
    before = time.time()
    assert s.target_unlock(session=LOCKER) is True
    # the countdown is still armed, with the full timeout from the unlock
    deadline = idle(s).deadline
    assert before + idle(s).timeout <= deadline <= \
        time.time() + idle(s).timeout
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.ON
    at(monkeypatch, deadline)
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.OFF
    assert idle(s).deadline is None


def test_idle_power_off_after_lock_expiry(outlets):
    s = outlets
    power = s.machine.power
    s.target_on()
    # deadline already in the past, not released yet
    assert s.state.lock(OWNER, duration=1, now=time.time() - 120) is True
    expire_idle(s)
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.ON
    assert idle(s).deadline == 0
    s.state.expire_owner()
    assert s.state.snapshot().owner is None
    assert idle(s).deadline > time.time()
    expire_idle(s)
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.OFF


def test_idle_power_off_unlocked_unchanged(outlets):
    s = outlets
    power = s.machine.power
    s.target_on()
    power.start_idle_countdown()
    assert idle(s).deadline is not None
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.ON
    expire_idle(s)
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.OFF
    assert idle(s).deadline is None


def test_idle_timeout_zero_disarms(outlets):
    s = outlets
    power = s.machine.power
    s.target_on()
    power.start_idle_countdown()
    assert idle(s).deadline is not None
    assert power.set_timeout(0) == CONSTS.DEFAULTS.POWER_TIMEOUT * 60
    assert idle(s) == IdleState(timeout=0, deadline=None)
    power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.ON


def test_idle_power_off_disabled_while_locked(outlets):
    s = outlets
    power = s.machine.power
    s.target_on()
    power.set_timeout(0)
    assert s.target_lock(session=LOCKER) is True
    power.start_idle_countdown()
    assert idle(s).deadline is None
    power.check_idle()
    assert idle(s).deadline is None
    assert s.machine.backend.state == CONSTS.POWER.ON


def test_power_state_recorded(outlets):
    s = outlets
    s.target_on()
    state = s.state.snapshot()
    assert state.power.status == CONSTS.POWER.ON
    assert state.power.backend == CONSTS.POWER.ON
    assert state.power.on_since is not None
    assert s.power_services['hub'].status == CONSTS.POWER.ON
    s.target_off()
    state = s.state.snapshot()
    assert state.power.on_since is None
    assert state.power.backend == CONSTS.POWER.OFF
    assert s.power_services['probe'].status == CONSTS.POWER.OFF


@pytest.mark.parametrize('error,code', [
    ('denied', 'FAILED_PRECONDITION'),
    ('busy', 'ABORTED'),
    ('other', 'INTERNAL'),
])
def test_servicer_status_codes(outlets, monkeypatch, error, code):
    """Refused operations and operations that gave up waiting are told
    apart from failures."""
    import grpc
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    from mtda.state import Busy, Denied
    errors = {'denied': Denied('target is locked'),
              'busy': Busy('power busy (powering on)'),
              'other': OSError('relay gone')}

    class Context:
        def invocation_metadata(self):
            return ()

        def abort(self, code, details):
            self.code = code
            raise RuntimeError(details)

    def target_on(*args, **kwargs):
        raise errors[error]

    monkeypatch.setattr(outlets, 'target_on', target_on)
    context = Context()
    with pytest.raises(RuntimeError, match=re.escape(str(errors[error]))):
        MtdaServicer(outlets).TargetOn(mtda_pb2.Empty(), context)
    assert context.code == getattr(grpc.StatusCode, code)


# -- backend -----------------------------------------------------------------

def test_off_failure_skips_after_target_stop(outlets):
    s = outlets
    attach_video(s, Hooks(s.log))
    assert s.target_on() is True
    s.log.clear()
    s.machine.backend.fail = True
    assert s.target_off() is False
    # the target may still be on: its USB functions are kept, its outlets
    # were switched off before it
    assert s.log == ['before_target_stop', 'hub.off', 'probe.off',
                     'target.off']
    assert _states(s) == {'target': 'ON', 'hub': 'OFF', 'probe': 'OFF',
                          'lamp': 'OFF'}
    assert s.target_status() == CONSTS.POWER.ON


@pytest.mark.parametrize('config,virtual,expected_errors', [
    (OUTLETS, True, [
        'cannot start: the target could not be switched off',
        'the target could not be switched off as the agent stopped']),
    (PSUS, False, [
        "power outlet 'psu1' could not be switched off",
        'cannot start: the target could not be switched off']),
], ids=['virtual', 'physical'])
def test_start_fails_when_power_off_fails(make_server, fake_powers, capsys,
                                          config, virtual, expected_errors):
    s = make_server(config)
    driver = fake_backend(s) if virtual else \
        s.power_services['psu1'].driver
    driver.state = CONSTS.POWER.ON
    driver.fail = True
    assert s.start() is False
    err = capsys.readouterr().err
    for msg in expected_errors:
        assert msg in err


def test_target_status_reports_recorded_power_status(outlets):
    s = outlets
    calls = []
    backend = s.machine.backend
    real_status = backend.status

    def tracked_status():
        calls.append('status')
        return real_status()

    backend.status = tracked_status
    backend.state = CONSTS.POWER.ON
    # target_status() reads AgentState without probing
    assert s.target_status() == CONSTS.POWER.OFF
    assert calls == []
    # refreshing records the backend status in AgentState
    s.machine.power.refresh()
    assert calls == ['status']
    assert s.target_status() == CONSTS.POWER.ON
    assert calls == ['status']


def test_power_status_change_outside_agent_notifies_once(outlets):
    s = outlets
    attach_video(s, Hooks(s.log, 'video'))
    s.machine.backend.state = CONSTS.POWER.ON
    s.machine.power.refresh()
    assert s.target_status() == CONSTS.POWER.ON
    assert s.machine.power._state().status == CONSTS.POWER.ON
    assert s.log == ['video.target_changed(ON)']
    # already recorded: neither refreshing again nor reading notifies again
    s.machine.power.refresh()
    assert s.target_status() == CONSTS.POWER.ON
    assert s.log == ['video.target_changed(ON)']


def test_power_status_exception_is_unsure(outlets, monkeypatch):
    s = outlets

    def broken():
        raise OSError('controller unreachable')

    monkeypatch.setattr(s.machine.backend, 'status', broken)
    # refreshing does not raise and records UNSURE
    s.machine.power.refresh()
    assert s.machine.power._state().status == CONSTS.POWER.UNSURE
    assert s.target_status() == CONSTS.POWER.UNSURE

    monkeypatch.undo()
    s.machine.power.refresh()
    assert s.target_status() == CONSTS.POWER.OFF


def test_failed_power_off_switches_outlets_off(outlets, monkeypatch):
    s = outlets
    attach_video(s, Hooks(s.log, 'video'))
    assert s.target_on() is True
    s.log.clear()

    def broken():
        s.machine.backend.state = CONSTS.POWER.UNSURE
        raise OSError('controller unreachable')

    monkeypatch.setattr(s.machine.backend, 'off', broken)
    assert s.target_off() is False
    # outlets are switched off before the target: left off
    assert s.log == ['video.before_target_stop', 'hub.off', 'probe.off',
                     f'video.target_changed({CONSTS.POWER.UNSURE})']
    assert _states(s) == {'target': CONSTS.POWER.UNSURE, 'hub': 'OFF',
                          'probe': 'OFF', 'lamp': 'OFF'}


def test_target_changed_reaches_every_listener(outlets, capsys):
    s = outlets
    attach_video(s, Hooks(s.log, 'video'))
    attach_input(s, mouse=Hooks(s.log, 'mouse'))

    def broken(status):
        raise RuntimeError('listener broken')

    s.video_service.driver.target_changed = broken
    assert s.target_on() is True
    assert s.log[-1] == f'mouse.target_changed({CONSTS.POWER.ON})'
    assert 'listener broken' in capsys.readouterr().err


def test_idle_power_off_exception_retried(outlets, monkeypatch):
    s = outlets
    assert s.target_on() is True

    def broken():
        raise OSError('relay gone')

    monkeypatch.setattr(s.machine.backend, 'off', broken)
    expire_idle(s)
    s.machine.power.check_idle()
    # kept for the next check
    assert idle(s).deadline == 0
    assert s.state.snapshot().power.status == CONSTS.POWER.ON
    monkeypatch.undo()
    s.machine.power.check_idle()
    assert s.machine.backend.state == CONSTS.POWER.OFF
    assert idle(s).deadline is None


def test_outlet_exception_recorded(outlets, monkeypatch, capsys):
    s = outlets
    hub = s.power_services['hub'].driver

    def broken():
        raise OSError('relay gone')

    monkeypatch.setattr(hub, 'on', broken)
    assert s.power_on('hub') is False
    assert s.power_services['hub'].status == CONSTS.POWER.OFF
    failed = "power outlet 'hub' could not be switched on: relay gone"
    assert failed in capsys.readouterr().err
    # following the target: the start fails
    assert s.target_on() is False
    assert failed in capsys.readouterr().err
    monkeypatch.undo()
    assert s.power_on('hub') is True
