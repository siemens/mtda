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

import time

import pytest
from conftest import attach_console, fake_backend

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


def test_named_console_writes_and_wait(running_server):
    s = running_server
    debug = attach_console(s, 'debug').logger
    default = s.console_services['primary'].logger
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
    try:
        assert timer.is_alive()
        assert timer.daemon is True
        log.clear()
        s.machine.backend.state = CONSTS.POWER.ON
        deadline = time.monotonic() + 5
        while not log and time.monotonic() < deadline:
            time.sleep(0.01)
        assert log == [f'video.target_changed({CONSTS.POWER.ON})']
    finally:
        s.stop()
    timer.join(5)
    assert not timer.is_alive()
    assert s._status_timer is None


def test_status_check_failure_logged(running_server, monkeypatch):
    s = running_server
    logged = []

    def broken():
        raise OSError('gone')

    monkeypatch.setattr(s.machine.power, 'refresh', broken)
    monkeypatch.setattr(s, 'debug',
                        lambda level, msg: logged.append((level, msg)))
    s._status_check()
    assert logged == [(1, 'server._status_check(): gone')]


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
