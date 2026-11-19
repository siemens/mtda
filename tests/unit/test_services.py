# ---------------------------------------------------------------------------
# Unit tests for the agent services
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import configparser
import threading
import time

import pytest
from conftest import (FakeBackend, FakeStorage, attach_console, attach_storage,
                      fake_backend)

import mtda.constants as CONSTS
from mtda.exceptions import PowerError
from mtda.mouse.controller import MouseController
from mtda.network.controller import NetworkController
from mtda.machine.power import parse_script
from mtda.subsystem import Subsystem

OWNER = 'alice'
OTHER = 'bob'


class Participant(Subsystem):
    """Driver recording the hooks it receives, raising in its fail hook."""

    def __init__(self, log, name, fail=None):
        super().__init__(None)
        self.log = log
        self.name = name
        self.fail = fail

    def configure(self, conf):
        pass

    def probe(self):
        return True

    def _hook(self, hook):
        self.log.append(f'{self.name}.{hook}')
        if hook == self.fail:
            raise PowerError(f'{self.name} not ready')

    def before_target_start(self):
        self._hook('before_target_start')

    def on_target_start(self):
        self._hook('on_target_start')

    def after_target_start(self):
        self._hook('after_target_start')

    def before_target_stop(self):
        self._hook('before_target_stop')

    def on_target_stop(self):
        self._hook('on_target_stop')

    def after_target_stop(self):
        self._hook('after_target_stop')

    def target_changed(self, status):
        self.log.append(f'{self.name}.target_changed({status})')


START = ['video.before_target_start', 'power.on', 'video.on_target_start',
         'video.after_target_start', 'on script']
STOP = ['off script', 'video.before_target_stop', 'video.on_target_stop',
        'power.off', 'video.after_target_stop']


@pytest.fixture
def sequence(running_server, monkeypatch):
    """Running server recording its power sequence."""
    s = running_server
    log = []
    s.video = Participant(log, 'video')
    power = s.machine.backend
    monkeypatch.setattr(power, 'on', lambda: log.append('power.on') or
                        power.__class__.on(power))
    monkeypatch.setattr(power, 'off', lambda: log.append('power.off') or
                        power.__class__.off(power))
    ps = s.machine.power
    monkeypatch.setattr(ps, 'run_on_script',
                        lambda: log.append('on script'))
    monkeypatch.setattr(ps, 'run_off_script',
                        lambda: log.append('off script'))
    return s, log


def test_power_on_sequence(sequence):
    s, log = sequence
    assert s.target_on() is True
    assert log == START + [f'video.target_changed({CONSTS.POWER.ON})']
    assert s.target_uptime() > 0


def test_power_off_sequence(sequence):
    s, log = sequence
    s.target_on()
    log.clear()
    assert s.target_off() is True
    assert log == STOP + [f'video.target_changed({CONSTS.POWER.OFF})']
    assert s.target_uptime() == 0


@pytest.mark.parametrize('hook', ['before_target_start', 'on_target_start',
                                  'after_target_start'])
def test_failing_start_hook_stops_target(sequence, capsys, hook):
    s, log = sequence
    s.video.fail = hook
    assert s.target_on() is False
    # the start ends with the failure, the target is stopped completely
    started = START[:START.index(f'video.{hook}') + 1]
    assert log == started + STOP + \
        [f'video.target_changed({CONSTS.POWER.OFF})']
    assert s.target_status() == CONSTS.POWER.OFF
    # reported once
    assert capsys.readouterr().err.count('video not ready') == 1


def test_failing_power_on_script_stops_target(sequence, monkeypatch, capsys):
    s, log = sequence

    def broken():
        log.append('on script')
        raise RuntimeError('script failed')

    monkeypatch.setattr(s.machine.power, 'run_on_script', broken)
    assert s.target_on() is False
    assert log == START + STOP + [f'video.target_changed({CONSTS.POWER.OFF})']
    assert s.target_status() == CONSTS.POWER.OFF
    assert 'power on script failed: script failed' in capsys.readouterr().err


def test_failed_backend_stops_target(sequence, monkeypatch, capsys):
    s, log = sequence
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on')
                        or False)
    assert s.target_on() is False
    # switched once, not retried
    assert log == START[:2] + STOP + \
        [f'video.target_changed({CONSTS.POWER.OFF})']
    assert 'the target could not be switched on' in capsys.readouterr().err


def test_backend_exception_stops_target(sequence, monkeypatch, capsys):
    s, log = sequence

    def broken():
        log.append('power.on')
        raise TimeoutError()

    monkeypatch.setattr(s.machine.backend, 'on', broken)
    assert s.target_on() is False
    assert log == START[:2] + STOP + \
        [f'video.target_changed({CONSTS.POWER.OFF})']
    assert 'the target could not be switched on: TimeoutError' in \
        capsys.readouterr().err
    assert s.state.snapshot().power.transition is None


def test_failed_power_off_reports_status(sequence, monkeypatch):
    s, log = sequence
    s.target_on()
    log.clear()

    def off():
        log.append('power.off')
        s.machine.backend.state = CONSTS.POWER.UNSURE
        return False

    monkeypatch.setattr(s.machine.backend, 'off', off)
    assert s.target_off() is False
    # the target may still be on: what it uses is left as is
    assert log == STOP[:-1] + [f'video.target_changed({CONSTS.POWER.UNSURE})']
    assert s.target_uptime() > 0


@pytest.mark.parametrize('hook', ['before_target_stop', 'on_target_stop'])
def test_failing_stop_hook_runs_every_step(sequence, hook):
    s, log = sequence
    s.target_on()
    log.clear()
    s.video.fail = hook
    assert s.target_off() is False
    if hook == 'on_target_stop':
        # the target may still be on: not after_target_stop(), UNSURE
        assert log == STOP[:-1] + \
            [f'video.target_changed({CONSTS.POWER.UNSURE})']
        assert s.target_status() == CONSTS.POWER.UNSURE
    else:
        assert log == STOP + [f'video.target_changed({CONSTS.POWER.OFF})']
        assert s.target_status() == CONSTS.POWER.OFF


def test_hook_return_values_ignored(sequence):
    s, log = sequence
    s.video.before_target_start = lambda: False
    s.video.on_target_start = lambda: None
    assert s.target_on() is True
    assert s.target_status() == CONSTS.POWER.ON


def test_power_on_without_power_control(make_server):
    # physical machine without board outlets: assumed on
    s = make_server()
    assert s.start() is True
    assert s.target_status() == CONSTS.POWER.ON
    assert s.target_on() is True
    # only recorded off, it cannot be powered on again
    assert s.target_off() is True
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    s.stop()


def test_power_off_on_start_and_stop(make_server):
    s = make_server()
    log = []
    fake_backend(s)
    s.video = Participant(log, 'video')
    stop = ['video.before_target_stop', 'video.on_target_stop',
            'video.after_target_stop',
            f'video.target_changed({CONSTS.POWER.OFF})']
    assert s.start() is True
    assert log == stop
    log.clear()
    # and again on stop (e.g. to remove the USB gadget)
    s.stop()
    assert log == stop


def test_assumed_on_without_power_driver(make_server):
    s = make_server()
    log = []
    s.video = Participant(log, 'video')
    assert s.start() is True
    assert log == ['video.after_target_start']
    s.stop()


def test_power_hooks_run_in_registration_order(running_server):
    s = running_server
    log = []
    s.video = Participant(log, 'video')
    s.mouse = Participant(log, 'mouse')
    s.target_on()
    s.target_off()
    # the same order for starting and stopping
    assert [e for e in log if 'on_target' in e] == [
        'video.on_target_start', 'mouse.on_target_start',
        'video.on_target_stop', 'mouse.on_target_stop']
    assert log[:2] == ['video.before_target_start',
                       'mouse.before_target_start']


def test_replaced_driver_unregistered(running_server):
    s = running_server
    old, new = [], []
    s.video = Participant(old, 'video')
    s.video = Participant(new, 'video')
    s.target_on()
    assert old == []
    assert 'video.after_target_start' in new
    s.video = None
    new.clear()
    s.target_off()
    assert new == []


def test_input_and_network_released_on_power_off(running_server):
    calls = []

    class Mouse(MouseController):
        def configure(self, conf):
            pass

        def probe(self):
            return True

        def move(self, x, y, buttons=0):
            pass

        def idle(self):
            calls.append('mouse.idle')

    class Network(NetworkController):
        def configure(self, conf):
            pass

        def probe(self):
            return True

        def up(self):
            calls.append('network.up')

        def down(self):
            calls.append('network.down')

    s = running_server
    s.network = Network(s)
    s.mouse = Mouse(s)
    s.target_on()
    s.target_off()
    assert calls == ['network.down', 'mouse.idle']


def test_console_logging_follows_power(running_server):
    s = running_server
    calls = []
    logger = s.console_services['primary'].logger
    logger.pause = lambda: calls.append('pause')
    logger.resume = lambda: calls.append('resume')
    s.target_on()
    s.target_off()
    assert calls == ['resume', 'pause']


def test_named_console_writes_blocked_for_others(running_server):
    from mtda.access import check, LockDenied
    s = running_server
    debug = attach_console(s, 'debug').logger
    default = s.console_services['primary'].logger
    s.target_lock(session='alice#alice')
    with pytest.raises(LockDenied):
        check(s.state, 'bob#bob', 'ConsoleSend')
    assert s.console_send('x', session='alice#alice', name='debug') == 1
    assert debug.written == [b'x']
    assert default.written == []
    assert s.console_wait('=>', timeout=1, session='alice#alice',
                          name='debug') == '=>'


def test_power_off_when_idle(running_server):
    s = running_server
    ps = s.machine.power
    s.target_on()
    ps.set_timeout(60)
    ps.sessions_changed(CONSTS.SESSION.NONE)
    ps.check_idle()
    assert s.target_status() == CONSTS.POWER.ON
    ps._expiry = time.monotonic() - 1
    ps.check_idle()
    assert s.target_status() == CONSTS.POWER.OFF


def test_sessions_disarm_idle_timer(running_server):
    ps = running_server.machine.power
    ps.set_timeout(60)
    ps.sessions_changed(CONSTS.SESSION.NONE)
    assert ps._expiry is not None
    ps.sessions_changed(CONSTS.SESSION.RUNNING)
    assert ps._expiry is None
    assert ps.set_timeout(0) == 60


def test_parse_script():
    assert parse_script(None) is None
    assert parse_script("if x:\n... y()") == "if x:\n    y()"


def test_refresh_publishes_external_change(running_server):
    s = running_server
    log = []
    s.video = Participant(log, 'video')
    s.machine.power.refresh()
    assert log == []
    s.machine.backend.state = CONSTS.POWER.ON
    s.machine.power.refresh()
    s.machine.power.refresh()
    # not powered on by the agent: only the status is published
    assert log == [f'video.target_changed({CONSTS.POWER.ON})']
    assert s.target_uptime() > 0


def test_status_thread_follows_agent(make_server, monkeypatch):
    monkeypatch.setattr(CONSTS.DEFAULTS, 'STATUS_INTERVAL', 0.01)
    s = make_server()
    fake_backend(s)
    log = []
    s.video = Participant(log, 'video')
    assert s.start() is True
    timer = s._status_timer
    assert timer.is_alive()
    assert timer.daemon is True
    log.clear()
    s.machine.backend.state = CONSTS.POWER.ON
    deadline = time.monotonic() + 5
    while not log and time.monotonic() < deadline:
        time.sleep(0.01)
    assert log == [f'video.target_changed({CONSTS.POWER.ON})']
    s.stop()
    timer.join(5)
    assert not timer.is_alive()
    assert s._status_timer is None


def test_status_check_failure_logged(running_server, monkeypatch):
    s = running_server

    def broken():
        raise OSError('gone')

    monkeypatch.setattr(s.machine.power, 'refresh', broken)
    s._status_check()


class Keyboard(Subsystem):
    """Keyboard recording the calls made by the input service."""

    def __init__(self):
        super().__init__(None)
        self.calls = []

    def configure(self, conf):
        pass

    def probe(self):
        return True

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name,) + args)
        return record


def test_keyboard_write_parses_keys(running_server):
    s = running_server
    s.keyboard = kbd = Keyboard()
    s.keyboard_write('a<esc><ctrl-alt-f2><ctrl-c><foo>', session=OWNER)
    assert kbd.calls == [
        ('write', 'a'),
        ('esc',),
        ('f2', 1, True, False, True, False),
        ('press', 'c', 1, True, False, False, False),
        ('write', '<'), ('write', 'f'), ('write', 'o'), ('write', 'o'),
        ('write', '>')]


def test_keyboard_press_special_key(running_server):
    s = running_server
    s.keyboard = kbd = Keyboard()
    s.keyboard_press('<enter>', repeat=2, session=OWNER)
    s.keyboard_press('x', session=OWNER)
    assert kbd.calls == [('enter', 2, False, False, False, False),
                         ('press', 'x', 1, False, False, False, False)]


def test_input_refused_to_locked_out_sessions(running_server):
    from mtda.access import check, LockDenied
    s = running_server
    s.keyboard = kbd = Keyboard()
    s.target_lock(session='alice#alice')
    with pytest.raises(LockDenied):
        check(s.state, 'bob#bob', 'KeyboardWrite')
    with pytest.raises(LockDenied):
        check(s.state, 'bob#bob', 'KeyboardPress')
    s.keyboard_press('b', session='alice#alice')
    assert kbd.calls == [('press', 'b', 1, False, False, False, False)]


def run_with_timeout(func, timeout=5):
    """Run func in a thread, fail instead of hanging on a deadlock."""
    result = []
    thread = threading.Thread(target=lambda: result.append(func()),
                              daemon=True)
    thread.start()
    thread.join(timeout)
    assert not thread.is_alive(), 'deadlock'
    return result[0]


def lease(service, kind=CONSTS.LEASE.WRITE, session=None):
    """Lease service to session (as if it was opened, mounted...)."""
    from mtda.services.storage import LeaseResources
    resources = LeaseResources(kind, session)
    service._lease = resources
    service.server.state.set_storage(service.name, lease=resources.info)
    return resources


def make_storage_server(make_server, power=True, names=('primary',)):
    s = make_server()
    if power:
        fake_backend(s)
    for name in names:
        attach_storage(s, FakeStorage(s), name)
    return s


@pytest.fixture
def storage_server(make_server):
    """A started server with fake power and shared storage drivers."""
    s = make_storage_server(make_server)
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def test_storage_lock_follows_power(storage_server):
    s = storage_server
    assert run_with_timeout(s.target_on) is True
    assert s.storage_locked() is True
    assert run_with_timeout(s.target_off) is True
    assert s.storage_locked() is False


def test_storage_locked_when_power_off_fails(storage_server, monkeypatch):
    s = storage_server
    s.target_on()

    def off():
        s.machine.backend.state = CONSTS.POWER.UNSURE
        return False

    monkeypatch.setattr(s.machine.backend, 'off', off)
    assert s.target_off() is False
    assert s.storage_locked() is True


def test_storage_locked_without_power_driver(make_server):
    s = make_storage_server(make_server, power=False)
    assert s.start() is True
    assert s.storage_locked() is True
    s.stop()


def test_hotplug_storage_not_locked_by_power(make_server):
    s = make_storage_server(make_server)
    s.storage.hotplug = True
    assert s.start() is True
    assert s.target_on() is True
    assert s.storage_locked() is False
    s.stop()


def test_storage_lock_events_on_change(storage_server):
    s = storage_server
    events = []
    s.notify = lambda what, info: what == CONSTS.EVENTS.STORAGE and \
        info.split()[1] in (CONSTS.STORAGE.LOCKED,
                            CONSTS.STORAGE.UNLOCKED) and \
        events.append(info)
    s.target_on()
    s.target_on()
    assert s.storage_locked() is True
    s.target_off()
    assert events == [f'primary {CONSTS.STORAGE.LOCKED} target is on',
                      f'primary {CONSTS.STORAGE.UNLOCKED} '
                      f'{CONSTS.STORAGE.ON_TARGET}']


def test_storage_swap_waits_for_power_on(storage_server, monkeypatch):
    from mtda.state import Denied
    s = storage_server
    powering, release = threading.Event(), threading.Event()

    def on():
        powering.set()
        release.wait(5)
        s.machine.backend.state = CONSTS.POWER.ON
        return True

    monkeypatch.setattr(s.machine.backend, 'on', on)
    thread = threading.Thread(target=s.target_on, daemon=True)
    thread.start()
    assert powering.wait(5)
    # the driver still reports the target as off
    assert s.machine.backend.status() == CONSTS.POWER.OFF
    swapping = threading.Thread(target=lambda: errors.append(
        pytest.raises(Denied, s.storage_to_host)), daemon=True)
    errors = []
    swapping.start()
    swapping.join(0.2)
    # the swap waits for the power on, then finds the target on
    assert swapping.is_alive()
    release.set()
    thread.join(5)
    swapping.join(5)
    assert errors[0].match('target is on')
    assert s.storage.calls == ['to_target']


def test_power_on_waits_for_storage_switch(storage_server, monkeypatch):
    s = storage_server
    switching, release = threading.Event(), threading.Event()
    log = []

    def to_host():
        switching.set()
        release.wait(5)
        log.append('to_host')
        return True

    monkeypatch.setattr(s.storage, 'to_host', to_host)
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on') or
                        FakeBackend.on(s.machine.backend))
    thread = threading.Thread(target=s.storage_to_host, daemon=True)
    thread.start()
    assert switching.wait(5)
    powering = threading.Thread(target=s.target_on, daemon=True)
    powering.start()
    powering.join(0.2)
    assert log == []
    release.set()
    thread.join(5)
    powering.join(5)
    assert log == ['to_host', 'power.on']


def test_start_reads_storage_position(make_server):
    s = make_storage_server(make_server)
    s.storage.mode = CONSTS.STORAGE.ON_HOST
    assert s.start() is True
    assert s.storage.calls == []
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    s.stop()


def test_storage_closed_on_stop(make_server):
    s = make_storage_server(make_server)
    assert s.start() is True
    lease(s.storage_service)
    s.stop()
    assert s.storage_service.lease is None


def test_storage_attached_on_power_on(storage_server):
    s = storage_server
    assert s.storage_to_host() is True
    assert s.target_on() is True
    assert s.storage.calls == ['to_host', 'to_target']
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    s.target_off()
    s.target_on()
    assert s.storage.calls == ['to_host', 'to_target']


def test_opened_storage_refuses_power_on(storage_server, monkeypatch):
    from mtda.state import Denied
    s = storage_server
    log = []
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    assert s.storage_to_host() is True
    lease(s.storage_service, session=OWNER)
    # refused to the session writing it as well
    for session in (OWNER, OTHER):
        with pytest.raises(Denied, match=r'shared storage in use \(written '
                                         f'by {OWNER}\\)'):
            s.target_on(session=session)
    assert log == []
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST


def test_hotplug_storage_not_attached(make_server):
    s = make_storage_server(make_server)
    s.storage.hotplug = True
    assert s.start() is True
    assert s.storage_to_host() is True
    assert s.target_on() is True
    assert s.storage.calls == ['to_host']
    s.stop()


def configure_storage(s, hotplug):
    parser = configparser.ConfigParser()
    parser.read_string(f'[storage]\nhotplug = {hotplug}\n')
    s.storage_service.load_config(parser)


def test_hotplug_setting_enables_capable_storage(make_server):
    s = make_storage_server(make_server)
    s.storage.capable = True
    configure_storage(s, 'yes')
    assert s.start() is True
    assert s.storage_to_host() is True
    assert s.target_on() is True
    assert s.storage.calls == ['to_host']
    assert s.storage_locked() is False
    s.stop()


def test_capable_storage_not_hotplugged_by_default(make_server):
    s = make_storage_server(make_server)
    s.storage.capable = True
    assert s.start() is True
    assert s.storage_to_host() is True
    assert s.target_on() is True
    assert s.storage.calls == ['to_host', 'to_target']
    assert s.storage_locked() is True
    s.stop()


def test_hotplug_setting_rejected_if_not_capable(make_server, capsys):
    s = make_storage_server(make_server)
    configure_storage(s, 'yes')
    assert 'hotplug is not supported' in capsys.readouterr().err
    assert s.start() is True
    assert s.storage_to_host() is True
    assert s.target_on() is True
    assert s.storage.calls == ['to_host', 'to_target']
    s.stop()


def test_hotplug_setting_disables_hotplug(make_server):
    s = make_storage_server(make_server)
    s.storage.hotplug = True
    configure_storage(s, 'no')
    assert s.start() is True
    assert s.storage_to_host() is True
    assert s.target_on() is True
    assert s.storage.calls == ['to_host', 'to_target']
    assert s.storage_locked() is True
    s.stop()


def test_storage_attached_before_gadget_install(storage_server):
    from test_composite import Function, _fake_gadget
    s = storage_server
    log = s.storage.calls
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log)
    assert s.target_on() is True
    assert log == ['to_target', 'install', 'installed']


def test_start_without_power_driver_keeps_storage(make_server):
    s = make_storage_server(make_server, power=False)
    assert s.start() is True
    assert s.storage.calls == []
    assert s.storage_status()[0] == CONSTS.STORAGE.UNKNOWN
    s.stop()


def test_power_start_without_storage_driver(make_server, capsys):
    s = make_server()
    fake_backend(s)
    assert s.start() is True
    assert 'cannot switch storage' not in capsys.readouterr().err
    s.stop()


def test_storage_event_delegate(make_server):
    s = make_storage_server(make_server, names=('primary', 'data'))
    notified = []
    s.notify = lambda what, info: notified.append((what, info))
    s._storage_event(CONSTS.STORAGE.INITIALIZED)
    s._storage_event(CONSTS.STORAGE.CORRUPTED, 'oops', name='data')
    assert notified == [
        (CONSTS.EVENTS.STORAGE, f'primary {CONSTS.STORAGE.INITIALIZED}'),
        (CONSTS.EVENTS.STORAGE, f'data {CONSTS.STORAGE.CORRUPTED} oops')]


def test_no_storage_configured(running_server):
    s = running_server
    assert s.storage_list() == []
    assert s.storage_status() == (CONSTS.STORAGE.UNKNOWN, False, 0)
    with pytest.raises(RuntimeError, match='no storage configured'):
        s.storage_to_host()


@pytest.fixture
def two_storages(make_server):
    """A started server with fake power and two shared storages: the
    default one ("primary") and "data"."""
    s = make_storage_server(make_server, names=('primary', 'data'))
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def test_storage_list(two_storages):
    assert two_storages.storage_list() == [('primary', 'fake', True),
                                           ('data', 'fake', False)]


def test_storage_selected_by_name(two_storages):
    s = two_storages
    default = s.machine.storages['primary']
    data = s.machine.storages['data']
    assert s.storage_to_host(name='data') is True
    assert data.calls == ['to_host']
    assert default.calls == []
    assert s.storage_status(name='data')[0] == CONSTS.STORAGE.ON_HOST
    assert s.storage_status()[0] != CONSTS.STORAGE.ON_HOST
    assert s.storage_to_host() is True
    assert default.calls == ['to_host']
    assert data.calls == ['to_host']


def test_unknown_storage(two_storages):
    with pytest.raises(RuntimeError, match="unknown storage 'nope'"):
        two_storages.storage_status(name='nope')


def test_no_default_storage_without_storage_section(make_server):
    s = make_storage_server(make_server, names=('data', 'other'))
    assert s.storage_list() == [('data', 'fake', False),
                                ('other', 'fake', False)]
    assert s.storage_service is None
    assert s.storage is None
    assert s.storage_status() == (CONSTS.STORAGE.UNKNOWN, False, 0)
    with pytest.raises(RuntimeError, match='no default storage, select one '
                                           'of: data, other'):
        s.storage_to_host()
    assert s.storage_locked(name='other') is True


def test_opened_storage_does_not_lock_others(two_storages):
    s = two_storages
    s.storage_to_host(session=OWNER)
    s.storage_to_host(session=OWNER, name='data')
    lease(s.storage_services['data'], session=OWNER)
    assert s.storage_locked(session=OTHER, name='data') is True
    assert s.storage_locked(session=OTHER) is False


def test_power_on_attaches_all_storages(two_storages):
    s = two_storages
    s.storage_to_host()
    s.storage_to_host(name='data')
    assert s.target_on() is True
    assert s.machine.storages['primary'].calls == ['to_host', 'to_target']
    assert s.machine.storages['data'].calls == ['to_host', 'to_target']
    assert s.storage_locked() is True
    assert s.storage_locked(name='data') is True


def test_leased_storage_blocks_power_on(two_storages, monkeypatch):
    from mtda.state import Denied
    s = two_storages
    log = []
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    s.storage_to_host(name='data')
    lease(s.storage_services['data'])
    with pytest.raises(Denied, match="shared storage 'data' in use"):
        s.target_on()
    assert log == []
    # nothing was attached to the target
    assert s.machine.storages['primary'].calls == []


def test_storage_failure_blocks_power_on(two_storages, monkeypatch, capsys):
    s = two_storages
    log = []
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    monkeypatch.setattr(s.machine.storages['data'], 'to_target',
                        lambda: False)
    s.storage_to_host(name='data')
    assert s.target_on() is False
    assert log == []
    assert "cannot power on: shared storage 'data' could not be attached" \
        in capsys.readouterr().err
    assert s.storage_status(name='data')[0] == CONSTS.STORAGE.ON_HOST


def test_inactive_session_closes_its_storage_only(two_storages):
    s = two_storages
    s.storage_to_host()
    s.storage_to_host(name='data')
    for name, owner in (('primary', OTHER), ('data', OWNER)):
        lease(s.storage_services[name], session=owner)
    events = []
    s.notify = lambda what, info: events.append(info)
    s.session_event(f'{CONSTS.SESSION.INACTIVE} {OWNER}')
    assert s.storage_services['data'].lease is None
    assert s.storage_services['primary'].lease is not None
    assert f'data {CONSTS.STORAGE.CORRUPTED}' in events


def test_storage_services_follow_consoles(two_storages):
    s = two_storages
    listeners = s.machine.power.listeners
    services = [listeners.index(service)
                for service in s.storage_services.values()]
    assert services == sorted(services)
    assert services[-1] < listeners.index(s.composite_service)


def test_writer_events_name_their_storage(two_storages):
    s = two_storages
    events = []
    s.notify = lambda what, info: events.append(info)
    s.storage_services['data'].writer._event(CONSTS.STORAGE.INITIALIZED)
    s.storage_service.writer._event(CONSTS.STORAGE.CORRUPTED, 'bad')
    assert events == [f'data {CONSTS.STORAGE.INITIALIZED}',
                      f'primary {CONSTS.STORAGE.CORRUPTED} bad']


def test_storage_resources_named_after_storage(monkeypatch):
    from types import SimpleNamespace
    from mtda.services.storage import StorageService
    from mtda.storage.mounts import base_dir, storage_mounts
    monkeypatch.setattr('os.geteuid', lambda: 0)
    assert base_dir('primary') == '/media/mtda/storage'
    assert base_dir('data') == '/media/mtda/storage-data'
    assert storage_mounts('data').mountpoint(1) == \
        '/media/mtda/storage-data/p1'
    for name, sock in (('primary', 'storage.sock'),
                       ('data', 'storage-data.sock')):
        service = SimpleNamespace(name=name)
        assert StorageService.socket_path.fget(service) == \
            f'/run/mtda/nbd/{sock}'


def test_servicer_storage_list(two_storages):
    from test_consoles import FakeContext
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    r = MtdaServicer(two_storages).StorageList(mtda_pb2.Empty(),
                                               FakeContext())
    assert [(i.name, i.driver, i.default) for i in r.storages] == [
        ('primary', 'fake', True), ('data', 'fake', False)]


def test_servicer_routes_storage_by_name(two_storages):
    from test_consoles import FakeContext
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    s = two_storages
    servicer = MtdaServicer(s)
    request = mtda_pb2.StorageRequest(name='data')
    assert servicer.StorageToHost(request, FakeContext()).value is True
    assert s.machine.storages['data'].calls == ['to_host']
    assert s.machine.storages['primary'].calls == []
    r = servicer.StorageStatus(mtda_pb2.StorageRequest(), FakeContext())
    assert r.status == CONSTS.STORAGE.UNKNOWN
    r = servicer.StorageStatus(request, FakeContext())
    assert r.status == CONSTS.STORAGE.ON_HOST
    with pytest.raises(RuntimeError, match="unknown storage 'nope'"):
        servicer.StorageStatus(mtda_pb2.StorageRequest(name='nope'),
                               FakeContext())


def test_servicer_storage_write_named_by_first_chunk(two_storages,
                                                     monkeypatch):
    from test_consoles import FakeContext
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    s = two_storages
    written = []
    monkeypatch.setattr(s, 'storage_write',
                        lambda data, session=None, name=None:
                        written.append((data, name)))
    chunks = [mtda_pb2.StorageChunkRequest(data=b'a', name='data'),
              mtda_pb2.StorageChunkRequest(data=b'b'),
              mtda_pb2.StorageChunkRequest(data=b'')]
    r = MtdaServicer(s).StorageWrite(iter(chunks), FakeContext())
    assert r.ok is True
    assert written == [(b'a', 'data'), (b'b', 'data'), (b'', 'data')]
