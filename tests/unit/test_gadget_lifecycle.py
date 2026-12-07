# ---------------------------------------------------------------------------
# Unit tests for the lifecycle of the USB composite gadget of the machine
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# The machine builds the gadget from the functions declared by its
# UsbFunction drivers, resets it when activated, its power installs it
# after the before_target_start() hooks and removes it after the
# after_target_stop() hooks (see mtda.machine.power).

import mtda.constants as CONSTS
import pytest
from conftest import (Function, UsbStorage, _fake_gadget, attach_gadget,
                      attach_network, attach_storage, attach_video)
from mtda.machine.power import TargetHooks
from mtda.subsystem import Subsystem


def test_no_gadget_without_function_drivers(running_server):
    s = running_server
    assert s.machine.usb_gadget is None
    assert s.target_on() is True
    assert s.target_off() is True


def test_gadget_follows_power(running_server):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    s.network_service.driver.setup()
    _fake_gadget(attach_gadget(s), log)
    assert s.target_on() is True
    assert s.target_off() is True
    assert log == ['install', 'installed', 'removed', 'remove']


def test_failed_install_cancels_power_on(running_server, capsys):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log, installs=False)
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    assert 'no USB device controller' in capsys.readouterr().err
    # the target is stopped completely (the functions are told)
    assert log == ['install', 'removed', 'remove']
    _fake_gadget(s.machine.usb_gadget, log)
    assert s.target_on() is True


def test_power_on_failure_removes_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log, installs=True)
    monkeypatch.setattr(s.machine.backend, 'on', lambda: False)
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    # the functions are told before the gadget is removed
    assert log == ['install', 'installed', 'removed', 'remove']


def test_power_on_exception_removes_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log, installs=True)

    def broken():
        raise OSError('controller unreachable')

    monkeypatch.setattr(s.machine.backend, 'on', broken)
    assert s.target_on() is False
    assert log == ['install', 'installed', 'removed', 'remove']
    # removed once: a later power on installs it again
    log.clear()
    monkeypatch.undo()
    assert s.target_on() is True
    assert log == ['install', 'installed']


def test_failed_function_removes_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log, installs=True)

    def broken():
        log.append('installed')
        raise RuntimeError('ifname does not exist')

    monkeypatch.setattr(s.network_service.driver, 'gadget_installed', broken)
    assert s.target_on() is False
    assert s.machine.backend.state == CONSTS.POWER.OFF
    # partially set up functions are told too
    assert log == ['install', 'installed', 'removed', 'remove']


@pytest.mark.parametrize('hook,expected', [
    # the gadget is installed after the before_target_start() hooks
    ('before_target_start', ['removed', 'remove']),
    ('on_target_start', ['install', 'installed', 'removed', 'remove']),
    ('after_target_start', ['install', 'installed', 'removed', 'remove']),
])
def test_later_listener_raising_removes_gadget(running_server, hook,
                                               expected):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log, installs=True)

    class Broken(Subsystem):
        def configure(self, conf):
            pass

        def probe(self):
            return True

    def broken():
        raise RuntimeError('not ready')

    video = Broken(s)
    setattr(video, hook, broken)
    attach_video(s, video)
    assert s.target_on() is False
    assert s.machine.backend.state == CONSTS.POWER.OFF
    assert log == expected


def test_failing_power_on_script_removes_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log, installs=True)

    def broken():
        raise RuntimeError('script failed')

    monkeypatch.setattr(s.machine.power, 'run_on_script', broken)
    assert s.target_on() is False
    # the start failed: the target is stopped completely
    assert s.target_status() == CONSTS.POWER.OFF
    assert log == ['install', 'installed', 'removed', 'remove']


def test_unsure_status_keeps_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log, installs=True)
    assert s.target_on() is True
    # the status cannot be told (e.g. power controller unreachable)
    s.machine.backend.state = CONSTS.POWER.UNSURE
    s.machine.power.refresh()
    assert s.state.power_status == CONSTS.POWER.UNSURE
    assert log == ['install', 'installed']


def test_failed_power_off_keeps_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log, installs=True)
    assert s.target_on() is True

    def off():
        s.machine.backend.state = CONSTS.POWER.UNSURE
        return False

    monkeypatch.setattr(s.machine.backend, 'off', off)
    assert s.target_off() is False
    assert s.state.power_status == CONSTS.POWER.UNSURE
    assert log == ['install', 'installed']


def _usbf_network(s, log, monkeypatch):
    from mtda.network.usbf import UsbFunctionController
    network = UsbFunctionController(s.driver_ctx)
    monkeypatch.setattr(network, 'up', lambda: log.append('up'))
    monkeypatch.setattr(network, 'down', lambda: log.append('down'))
    attach_network(s, network)
    _fake_gadget(attach_gadget(s), log, installs=True)
    assert network.usb.path.endswith('/functions/ncm.usb0')
    return network


def test_usbf_network_follows_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    _usbf_network(s, log, monkeypatch)
    assert s.target_on() is True
    assert log == ['install', 'up']
    log.clear()
    assert s.target_off() is True
    # brought down before the target is powered off (again with the
    # gadget, a no-op then)
    assert log == ['down', 'down', 'remove']


def test_usbf_network_down_on_failed_power_on(running_server, monkeypatch):
    s = running_server
    log = []
    _usbf_network(s, log, monkeypatch)
    monkeypatch.setattr(s.machine.backend, 'on', lambda: False)
    assert s.target_on() is False
    # stopped completely: down before the target is powered off and with
    # the gadget
    assert log == ['install', 'up', 'down', 'down', 'remove']


def test_usbf_network_kept_while_unsure(running_server, monkeypatch):
    s = running_server
    log = []
    _usbf_network(s, log, monkeypatch)
    assert s.target_on() is True
    s.machine.backend.state = CONSTS.POWER.UNSURE
    s.machine.power.refresh()
    assert log == ['install', 'up']


def test_usbf_network_down_tolerates_partial_up(make_server, monkeypatch):
    import subprocess
    from mtda import commands
    from mtda.network.usbf import UsbFunctionController
    network = UsbFunctionController(make_server().driver_ctx)
    network.device = 'usb0'
    calls = []

    def check_call(cmd):
        calls.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(commands, 'check_call', check_call)
    network.gadget_removed()
    # every step attempted, the interface forgotten
    assert any('link' in cmd for cmd in calls)
    assert network.device is None


def test_install_error_cancels_power_on(running_server, monkeypatch):
    import errno
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))

    def install():
        raise OSError(errno.ENODEV, 'no UDC')

    monkeypatch.setattr(attach_gadget(s), 'install', install)
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    # the target is not switched, the functions are told it stopped
    assert log == ['removed']


def test_start_resets_gadget(make_server, tmp_path):
    s = make_server()
    attach_network(s, Function(s.driver_ctx, []))
    gadget = attach_gadget(s)
    gadget.path = str(tmp_path / 'gadget')
    resets = []
    gadget.reset = lambda: resets.append('reset') or True
    assert s.start() is True
    s.stop()
    assert resets == ['reset']


def test_start_without_function_drivers(make_server):
    s = make_server()
    assert s.machine.usb_gadget is None
    assert s.start() is True
    s.stop()


def test_power_on_while_unsure_reuses_installed_gadget(running_server,
                                                       monkeypatch):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    gadget = attach_gadget(s)

    def install():
        log.append('install')
        gadget.installed = True
        return True

    def remove():
        log.append('remove')
        gadget.installed = False

    gadget.install = install
    gadget.remove = remove
    assert s.target_on() is True
    assert log == ['install', 'installed']

    # The status cannot be told: gadget stays installed
    log.clear()
    s.machine.backend.state = CONSTS.POWER.UNSURE
    s.machine.power.refresh()
    assert gadget.installed is True
    assert log == []

    # Powering on while the gadget is already installed does not reinstall
    # it or re-run gadget_installed()
    assert s.target_on() is True
    assert log == []
    assert gadget.installed is True

    # A failed power on stops the target completely: once it is known to
    # be off, the gadget is removed
    s.machine.backend.state = CONSTS.POWER.UNSURE
    s.machine.power.refresh()
    monkeypatch.setattr(s.machine.backend, 'on', lambda: False)
    assert s.target_on() is False
    assert log == ['removed', 'remove']
    assert gadget.installed is False


@pytest.mark.parametrize('reverse', [False, True],
                         ids=['services', 'reversed'])
def test_remove_pauses_usbf_console_before_removing_gadget(
        make_server, fake_powers, reverse):
    from mtda.console.usbf import UsbFunctionConsole
    s = make_server('[power.psu]\ndriver = fake\n'
                    '[console]\ndriver = usbf\n')
    console = s.console_services['default'].driver
    assert isinstance(console, UsbFunctionConsole)
    # the machine built the gadget and gave the console its port
    gadget = s.machine.usb_gadget
    assert gadget.ctx is s.driver_ctx
    assert s.machine.usb_functions == [console]
    assert console.port == '/dev/ttyGS0'
    events = []
    assert s.start() is True
    try:
        logger = s.console_services['default'].logger
        logger.pause = lambda: events.append('pause') or True
        logger.resume = lambda: events.append('resume') or True

        def install():
            events.append('install')
            gadget.installed = True
            return True

        def remove():
            events.append('remove')
            gadget.installed = False

        gadget.install = install
        gadget.remove = remove
        if reverse:
            # the order of the listeners does not matter for the gadget
            power = s.machine.power
            power.set_listeners(reversed(power.listeners))
        assert s.target_on() is True
        assert s.target_off() is True
        # the console is closed (before the target is stopped) before the
        # gadget is removed (once it was stopped)
        assert events == ['install', 'resume', 'pause', 'remove']
    finally:
        s.stop()


def _gadget_with_medium(server, tmp_path, monkeypatch, hotplug=True):
    """Hotplugged USB function storage (whose medium is
    tmp_path/medium.img, not created) attached to the target through the
    gadget installed in a directory, along with a network function.
    Returns the medium and the storage."""
    import mtda.support.usb as usb
    medium = tmp_path / 'medium.img'
    storage = UsbStorage(server.driver_ctx, str(medium))
    storage.hotplug = hotplug
    attach_storage(server, storage)
    server.storage_services['default'].location = CONSTS.STORAGE.ON_TARGET
    attach_network(server, Function(server.driver_ctx, []))
    server.network_service.driver.setup()
    gadget = attach_gadget(server)
    gadget.path = str(tmp_path / 'gadget')
    assert storage.usb.set_medium(True) is True
    monkeypatch.setattr(usb, 'write', lambda f, c, mode='w': len(c))
    monkeypatch.setattr(usb.atexit, 'register', lambda func: None)
    monkeypatch.setattr(gadget, '_enable', lambda: True)
    return medium, storage


def test_power_on_without_medium(running_server, tmp_path, monkeypatch):
    s = running_server
    medium, storage = _gadget_with_medium(s, tmp_path, monkeypatch)
    # the target is powered on without its storage, which is reported
    assert s.target_on() is True
    assert storage.usb.attached is False
    assert s.storage_status()[0] == CONSTS.STORAGE.UNKNOWN
    assert s.target_off() is True

    # attached once present
    medium.write_bytes(b'\0' * 512)
    assert s.target_on() is True
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET


@pytest.mark.parametrize('reverse', [False, True],
                         ids=['services', 'reversed'])
def test_power_on_with_medium(running_server, tmp_path, monkeypatch,
                              reverse):
    import os
    import mtda.support.usb as usb
    s = running_server
    medium, storage = _gadget_with_medium(s, tmp_path, monkeypatch,
                                          hotplug=False)
    medium.write_bytes(b'\0' * 512)
    gadget = s.machine.usb_gadget
    writes = {}

    def write(filename, content, mode='w'):
        writes[os.path.relpath(filename, gadget.path)] = content
        return len(content)

    monkeypatch.setattr(usb, 'write', write)
    assert storage.usb.set_medium(False) is True
    s.storage_services['default'].location = CONSTS.STORAGE.ON_HOST
    if reverse:
        # the storage services follow the other services: the medium is
        # still chosen before the gadget is installed
        power = s.machine.power
        power.set_listeners(reversed(power.listeners))
    assert s.target_on() is True
    assert writes['functions/mass_storage.usb0/lun.0/file'] == str(medium)
    assert storage.usb.attached is True
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    assert s.target_off() is True


def test_medium_held_by_target_forced_off(running_server, tmp_path,
                                          monkeypatch):
    """The medium is taken back from the target as it is powered off even
    if it prevents its removal (it may not have released it yet), but not
    while it is on."""
    import errno
    import os
    import mtda.support.usb as usb
    s = running_server
    medium, storage = _gadget_with_medium(s, tmp_path, monkeypatch,
                                          hotplug=True)
    medium.write_bytes(b'\0' * 512)
    gadget = s.machine.usb_gadget
    lun = tmp_path / 'gadget' / 'functions' / 'mass_storage.usb0' / 'lun.0'
    writes = []

    def write(filename, content, mode='w'):
        name = os.path.basename(filename)
        if name == 'file' and content == '\n':
            raise OSError(errno.EBUSY, 'busy')
        writes.append((os.path.relpath(filename, gadget.path), content))
        return len(content)

    monkeypatch.setattr(usb, 'write', write)
    assert s.target_on() is True
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    lun.mkdir(parents=True, exist_ok=True)
    (lun / 'forced_eject').touch()
    assert s.storage_to_host() is False
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    writes.clear()
    assert s.target_off() is True
    assert writes[0] == ('functions/mass_storage.usb0/lun.0/forced_eject',
                         '1')
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST


def test_gadget_installed_between_start_hooks(running_server, monkeypatch):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log)
    s.machine.backend.log = log

    class Listener(TargetHooks):
        def before_target_start(self):
            log.append('before_target_start')

        def on_target_start(self):
            log.append('on_target_start')

        def after_target_stop(self):
            log.append('after_target_stop')

    # the last listener too: the order of the listeners does not matter
    s.machine.power.register(Listener())
    assert s.target_on() is True
    assert log[:5] == ['before_target_start', 'install', 'installed',
                       'target.on', 'on_target_start']
    log.clear()
    assert s.target_off() is True
    # removed once every listener was told the target stopped
    assert log[-3:] == ['after_target_stop', 'removed', 'remove']


def test_failed_gadget_removal_is_reported(running_server, capsys):
    s = running_server
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    gadget = attach_gadget(s)
    _fake_gadget(gadget, log)
    assert s.target_on() is True

    def remove():
        raise OSError('busy')

    gadget.remove = remove
    assert s.target_off() is False
    # the target is off nonetheless
    assert s.target_status() == CONSTS.POWER.OFF
    assert 'the USB gadget could not be removed: busy' in \
        capsys.readouterr().err


def test_failed_gadget_removed_does_not_prevent_removal(running_server,
                                                        monkeypatch):
    s = running_server
    log = []
    network = Function(s.driver_ctx, log)
    attach_network(s, network)
    _fake_gadget(attach_gadget(s), log)
    assert s.target_on() is True
    log.clear()

    def broken():
        log.append('removed')
        raise RuntimeError('interface gone')

    monkeypatch.setattr(network, 'gadget_removed', broken)
    assert s.target_off() is True
    assert log == ['removed', 'remove']


def test_deactivate_removes_gadget(make_server):
    s = make_server()
    log = []
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log)
    s.machine.deactivate()
    assert log == ['remove']
