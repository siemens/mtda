# ---------------------------------------------------------------------------
# Unit tests for the USB composite gadget service
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import mtda.constants as CONSTS
from conftest import FakeStorage, attach_storage
from mtda.support.usb import CompositeGadget, UsbFunction
from mtda.subsystem import Subsystem


class Function(UsbFunction, Subsystem):
    """Driver implemented as a function of the gadget."""

    def __init__(self, mtda, log):
        super().__init__(mtda)
        self.log = log

    def configure(self, conf):
        self.gadget.register('network')

    def probe(self):
        return True

    def gadget_installed(self):
        self.log.append('installed')

    def gadget_removed(self):
        self.log.append('removed')


def _fake_gadget(gadget, log, installs=True):
    gadget.install = lambda: log.append('install') or installs
    gadget.remove = lambda: log.append('remove')


def test_gadget_per_agent(make_server):
    a, b = make_server(), make_server()
    a.usb_gadget.register('network')
    assert a.usb_gadget.functions['network']['configured']
    assert not b.usb_gadget.functions['network']['configured']


def test_console_functions_follow_registration_order(make_server):
    gadget = CompositeGadget(make_server())
    assert gadget.register('console', name='primary') == 0
    assert gadget.register('console', name='debug') == 1
    assert gadget.register('console', name='primary') == 0
    functions = gadget.functions
    assert functions['console:primary']['name'] == 'acm.GS0'
    assert functions['console:debug']['name'] == 'acm.GS1'
    assert functions['console:debug']['configured'] is True
    assert 'monitor' not in functions


def test_register_unknown_function(make_server):
    gadget = CompositeGadget(make_server())
    assert gadget.register('printer') is False


def test_set_enabled_needs_registration(make_server):
    gadget = CompositeGadget(make_server())
    gadget.set_enabled('storage', True)
    gadget.set_enabled('keyboard', True)
    assert 'storage:primary' not in gadget.functions
    assert gadget.functions['keyboard']['enabled'] is False
    gadget.register('storage', '/dev/loop0')
    gadget.set_enabled('storage', False)
    function = gadget.functions['storage:primary']
    assert function['enabled'] is False
    assert function['configured'] is True


def test_storage_functions_follow_registration_order(make_server):
    gadget = CompositeGadget(make_server())
    assert gadget.register('storage', '/dev/loop0') is True
    assert gadget.register('storage', '/dev/loop1', name='data') is True
    assert gadget.register('storage', '/dev/loop2') is True
    functions = gadget.functions
    assert functions['storage:primary']['name'] == 'mass_storage.usb0'
    assert functions['storage:data']['name'] == 'mass_storage.usb1'
    assert gadget._storages['primary']['file'] == '/dev/loop2'


def test_no_gadget_without_function_drivers(running_server):
    s = running_server
    assert s.target_on() is True
    assert s.target_off() is True
    assert s._usb_gadget is None


def test_gadget_follows_power(running_server):
    s = running_server
    log = []
    s.network = Function(s, log)
    s.network.setup()
    _fake_gadget(s.usb_gadget, log)
    assert s.target_on() is True
    assert s.target_off() is True
    assert log == ['install', 'installed', 'removed', 'remove']


def test_failed_install_cancels_power_on(running_server):
    s = running_server
    log = []
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log, installs=False)
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    # the target is stopped completely (the functions are told)
    assert log == ['install', 'removed', 'remove']


def test_power_on_failure_removes_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log, installs=True)
    monkeypatch.setattr(s.machine.backend, 'on', lambda: False)
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    # the functions are told before the gadget is removed
    assert log == ['install', 'installed', 'removed', 'remove']


def test_power_on_exception_removes_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log, installs=True)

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
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log, installs=True)

    def broken():
        log.append('installed')
        raise RuntimeError('ifname does not exist')

    monkeypatch.setattr(s.network, 'gadget_installed', broken)
    assert s.target_on() is False
    assert s.machine.backend.state == CONSTS.POWER.OFF
    # partially set up functions are told too
    assert log == ['install', 'installed', 'removed', 'remove']


def test_later_listener_raising_removes_gadget(running_server):
    s = running_server
    log = []
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log, installs=True)

    class Broken(Subsystem):
        def configure(self, conf):
            pass

        def probe(self):
            return True

        def before_target_start(self):
            raise RuntimeError('not ready')

    s.video = Broken(s)
    assert s.target_on() is False
    assert s.machine.backend.state == CONSTS.POWER.OFF
    assert log == ['install', 'installed', 'removed', 'remove']


def test_failing_power_on_script_removes_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log, installs=True)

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
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log, installs=True)
    assert s.target_on() is True
    # the status cannot be told (e.g. power controller unreachable)
    s.machine.backend.state = CONSTS.POWER.UNSURE
    s.machine.power.refresh()
    assert s.state.snapshot().power.status == CONSTS.POWER.UNSURE
    assert log == ['install', 'installed']


def test_failed_power_off_keeps_gadget(running_server, monkeypatch):
    s = running_server
    log = []
    s.network = Function(s, log)
    _fake_gadget(s.usb_gadget, log, installs=True)
    assert s.target_on() is True

    def off():
        s.machine.backend.state = CONSTS.POWER.UNSURE
        return False

    monkeypatch.setattr(s.machine.backend, 'off', off)
    assert s.target_off() is False
    assert s.state.snapshot().power.status == CONSTS.POWER.UNSURE
    assert log == ['install', 'installed']


def _usbf_network(s, log, monkeypatch):
    from mtda.network.usbf import UsbFunctionController
    network = UsbFunctionController(s)
    monkeypatch.setattr(network, 'up', lambda: log.append('up'))
    monkeypatch.setattr(network, 'down', lambda: log.append('down'))
    s.network = network
    _fake_gadget(s.usb_gadget, log, installs=True)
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
    from mtda.network.usbf import UsbFunctionController
    network = UsbFunctionController(make_server())
    network.device = 'usb0'
    calls = []

    def check_call(cmd):
        calls.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(subprocess, 'check_call', check_call)
    network.gadget_removed()
    # every step attempted, the interface forgotten
    assert any('link' in cmd for cmd in calls)
    assert network.device is None


def _medium_file(tmp_path):
    medium = tmp_path / 'medium.img'
    medium.write_bytes(b'\0' * 512)
    return str(medium)


def _installed_gadget(make_server, tmp_path):
    gadget = CompositeGadget(make_server())
    gadget.path = str(tmp_path)
    gadget.register('storage', _medium_file(tmp_path))
    lun = tmp_path / 'functions' / 'mass_storage.usb0' / 'lun.0'
    lun.mkdir(parents=True)
    gadget.installed = True
    return gadget, lun / 'file'


def test_medium_recorded_until_installed(make_server, monkeypatch):
    import mtda.support.usb as usb
    writes = []
    monkeypatch.setattr(usb, 'write', lambda f, c: writes.append((f, c)))
    gadget = CompositeGadget(make_server())
    gadget.register('storage', '/dev/loop0')
    assert gadget.set_medium(True) is True
    assert writes == []
    assert gadget._storages['primary']['medium'] is True


def test_medium_of_unknown_storage(make_server):
    gadget = CompositeGadget(make_server())
    assert gadget.set_medium(True) is False
    gadget.register('storage', '/dev/loop0')
    assert gadget.set_medium(True, name='data') is False


def test_medium_inserted_and_ejected(make_server, tmp_path):
    gadget, lun_file = _installed_gadget(make_server, tmp_path)
    assert gadget.set_medium(True) is True
    assert lun_file.read_text() == str(tmp_path / 'medium.img')
    assert gadget.set_medium(False) is True
    # an empty line ejects the medium
    assert lun_file.read_text() == '\n'


def test_medium_removal_prevented(make_server, tmp_path, monkeypatch):
    import errno
    import mtda.support.usb as usb
    gadget, lun_file = _installed_gadget(make_server, tmp_path)
    assert gadget.set_medium(True) is True

    def busy(filename, content):
        raise OSError(errno.EBUSY, 'busy')

    monkeypatch.setattr(usb, 'write', busy)
    assert gadget.set_medium(False) is False
    assert gadget._storages['primary']['medium'] is True


def test_usbf_storage_follows_medium(make_server, monkeypatch):
    from mtda.storage.usbf import UsbFunctionController
    s = make_server()
    storage = UsbFunctionController(s)
    assert storage.supports_hotplug() is True
    assert storage.hotplug_by_default() is False
    media = []
    storage.name = 'data'
    monkeypatch.setattr(s.usb_gadget, 'set_medium',
                        lambda inserted, name: media.append((inserted, name))
                        or True)
    assert storage.to_target() is True
    assert storage.status() == CONSTS.STORAGE.ON_TARGET
    monkeypatch.setattr(s.usb_gadget, 'set_medium',
                        lambda inserted, name: bool(
                            media.append((inserted, name))))
    assert storage.to_host() is False
    assert storage.status() == CONSTS.STORAGE.ON_TARGET
    assert media == [(True, 'data'), (False, 'data')]


def test_usbf_resources_named_after_storage(make_server):
    from mtda.storage.usbf import UsbFunctionController
    storage = UsbFunctionController(make_server())
    assert (storage.dm_base, storage.dm_cow) == ('mtda-base', 'mtda-cow')
    storage.name = 'data'
    assert (storage.dm_base, storage.dm_cow) == \
        ('mtda-base-data', 'mtda-cow-data')


def test_medium_attachment_error_handled(make_server, tmp_path, monkeypatch):
    import mtda.support.usb as usb
    gadget, lun_file = _installed_gadget(make_server, tmp_path)

    def write_error(filename, content):
        raise OSError(525, 'Unknown error 525')

    monkeypatch.setattr(usb, 'write', write_error)
    assert gadget.set_medium(True) is False
    assert gadget._storages['primary']['medium'] is False


def test_medium_skips_unready_storage(make_server, tmp_path, monkeypatch):
    import mtda.support.usb as usb
    gadget, lun_file = _installed_gadget(make_server, tmp_path)
    # e.g. a card reader without card: the storage is empty
    (tmp_path / 'medium.img').write_bytes(b'')
    writes = []
    monkeypatch.setattr(usb, 'write', lambda f, c: writes.append((f, c)))
    assert gadget.set_medium(True) is False
    assert writes == []


def test_storage_ready_for_files(tmp_path):
    ready = CompositeGadget._is_storage_ready
    assert ready(None) is False
    assert ready(str(tmp_path / 'missing.img')) is False
    empty = tmp_path / 'empty.img'
    empty.write_bytes(b'')
    assert ready(str(empty)) is False
    assert ready(_medium_file(tmp_path)) is True


def test_storage_ready_for_block_devices(tmp_path, monkeypatch):
    import os
    import stat
    node = tmp_path / 'sdz'
    node.touch()
    real_stat = os.stat

    def blk_stat(path, *args, **kwargs):
        if str(path) == str(node):
            return os.stat_result((stat.S_IFBLK | 0o660,) + (0,) * 9)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, 'stat', blk_stat)
    sysfs = tmp_path / 'sys'
    monkeypatch.setattr(CompositeGadget, 'sysfs_block', str(sysfs))
    ready = CompositeGadget._is_storage_ready
    # size unknown
    assert ready(str(node)) is True
    size = sysfs / 'sdz' / 'size'
    size.parent.mkdir(parents=True)
    size.write_text('0\n')
    assert ready(str(node)) is False
    size.write_text('8\n')
    assert ready(str(node)) is True


def _configfs_gadget(make_server, tmp_path, monkeypatch, storage,
                     **storages):
    """Gadget installed into a directory instead of configfs (which
    creates the LUN of the storage function on its own)."""
    import os
    import mtda.support.usb as usb
    gadget = CompositeGadget(make_server())
    gadget.path = str(tmp_path / 'gadget')
    gadget.register('storage', storage)
    for name, file in storages.items():
        gadget.register('storage', file, name=name)
    writes = {}

    def write(filename, content, mode='w'):
        writes[os.path.relpath(filename, gadget.path)] = content
        return len(content)

    monkeypatch.setattr(usb, 'write', write)
    monkeypatch.setattr(usb.atexit, 'register', lambda func: None)
    monkeypatch.setattr(gadget, '_enable', lambda: True)
    return gadget, writes


LUN_FILE = 'functions/mass_storage.usb0/lun.0/file'
DATA_LUN_FILE = 'functions/mass_storage.usb1/lun.0/file'


def test_install_inserts_medium(make_server, tmp_path, monkeypatch):
    medium = _medium_file(tmp_path)
    gadget, writes = _configfs_gadget(make_server, tmp_path, monkeypatch,
                                      medium)
    assert gadget.set_medium(True) is True
    assert gadget.install() is True
    assert writes['functions/mass_storage.usb0/lun.0/removable'] == '1'
    assert writes[LUN_FILE] == medium


def test_install_several_storages(make_server, tmp_path, monkeypatch):
    medium = _medium_file(tmp_path)
    data = tmp_path / 'data.img'
    data.write_bytes(b'\0' * 512)
    gadget, writes = _configfs_gadget(make_server, tmp_path, monkeypatch,
                                      medium, data=str(data))
    assert gadget.set_medium(True, name='data') is True
    assert gadget.install() is True
    path = tmp_path / 'gadget'
    for function in ('mass_storage.usb0', 'mass_storage.usb1'):
        assert (path / 'configs' / 'c.1' / function).is_symlink()
        assert writes[f'functions/{function}/lun.0/removable'] == '1'
    # only the medium of data is inserted
    assert LUN_FILE not in writes
    assert writes[DATA_LUN_FILE] == str(data)
    # and ejected on its own
    assert gadget.set_medium(False, name='data') is True
    assert writes[DATA_LUN_FILE] == '\n'
    assert LUN_FILE not in writes
    assert gadget.set_medium(True) is True
    assert writes[LUN_FILE] == medium
    assert writes[DATA_LUN_FILE] == '\n'


def test_install_without_ready_medium(make_server, tmp_path, monkeypatch):
    # the gadget (and hence the target) does not wait for the storage: the
    # medium gets inserted on the next swap
    gadget, writes = _configfs_gadget(make_server, tmp_path, monkeypatch,
                                      str(tmp_path / 'missing.img'))
    assert gadget.set_medium(True) is True
    assert gadget.install() is True
    assert gadget.installed is True
    assert writes['functions/mass_storage.usb0/lun.0/removable'] == '1'
    assert LUN_FILE not in writes


def test_network_uses_ncm_function(make_server, tmp_path, monkeypatch):
    gadget, writes = _configfs_gadget(make_server, tmp_path, monkeypatch,
                                      _medium_file(tmp_path))
    gadget.register('network')
    assert gadget.install() is True
    path = tmp_path / 'gadget'
    assert (path / 'functions' / 'ncm.usb0').is_dir()
    assert (path / 'configs' / 'c.1' / 'ncm.usb0').is_symlink()
    assert not (path / 'functions' / 'ecm.usb0').exists()


def test_install_error_cancels_power_on(running_server, monkeypatch):
    import errno
    s = running_server
    log = []
    s.network = Function(s, log)

    def install():
        raise OSError(errno.ENODEV, 'no UDC')

    monkeypatch.setattr(s.usb_gadget, 'install', install)
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    assert s.target_on() is False
    assert s.target_status() == CONSTS.POWER.OFF
    # the target is not switched, the functions are told it stopped
    assert log == ['removed']


def test_composite_gadget_reset(make_server, tmp_path):
    gadget = CompositeGadget(make_server())
    gadget.path = str(tmp_path / 'gadget')
    (tmp_path / 'gadget' / 'functions').mkdir(parents=True)
    gadget.register('storage', '/dev/loop0')
    gadget.installed = True
    gadget._storages['primary']['medium'] = True
    assert gadget.reset() is True
    assert gadget.installed is False
    assert gadget._storages['primary']['medium'] is False
    assert not (tmp_path / 'gadget').exists()


def test_reset_removes_stale_gadgets(make_server, tmp_path):
    base = tmp_path / 'usb_gadget'
    gadget = CompositeGadget(make_server())
    gadget.path = str(base / 'usb_functions_for_multi-tenant_device_access')
    stale = base / 'old_multi-tenant_device_access'
    (stale / 'functions' / 'ecm.usb0').mkdir(parents=True)
    (stale / 'configs' / 'c.1' / 'strings' / '0x409').mkdir(parents=True)
    other = base / 'other'
    (other / 'functions').mkdir(parents=True)
    assert gadget.reset() is True
    assert not stale.exists()
    assert (other / 'functions').exists()


def test_start_resets_gadget(make_server, tmp_path):
    s = make_server()
    s.usb_gadget.path = str(tmp_path / 'gadget')
    resets = []
    s.usb_gadget.reset = lambda: resets.append('reset') or True
    s.network = Function(s, [])
    assert s.start() is True
    s.stop()
    assert resets == ['reset']


def test_start_keeps_gadget_without_function_drivers(make_server):
    s = make_server()
    resets = []
    s.usb_gadget.reset = lambda: resets.append('reset') or True
    assert s.start() is True
    s.stop()
    assert resets == []


def test_usbf_probe_allows_missing_file_when_hotplug(make_server):
    from mtda.storage.usbf import UsbFunctionController
    s = make_server()
    storage = UsbFunctionController(s)
    storage.file = '/nonexistent/device/path'
    assert storage.supports_hotplug() is True
    assert storage.probe() is True


def test_usbf_probe_rejects_missing_file_without_hotplug(make_server,
                                                         tmp_path,
                                                         monkeypatch):
    from mtda.storage.usbf import UsbFunctionController
    storage = UsbFunctionController(make_server())
    monkeypatch.setattr(storage, 'supports_hotplug', lambda: False)
    storage.file = str(tmp_path / 'missing.img')
    assert storage.probe() is False
    storage.file = _medium_file(tmp_path)
    assert storage.probe() is True


def test_usbf_probe_needs_storage(make_server):
    from mtda.storage.usbf import UsbFunctionController
    storage = UsbFunctionController(make_server())
    assert storage.file is None
    assert storage.probe() is False


def test_usbf_probe_reports_missing_medium(make_server, capsys):
    from mtda.storage.usbf import UsbFunctionController
    s = make_server()
    storage = UsbFunctionController(s)
    storage.name = 'primary'
    storage.file = '/nonexistent/sda'
    assert storage.probe() is True
    assert 'warning: medium /nonexistent/sda' in capsys.readouterr().err


def test_medium_attachment_errors(make_server, tmp_path, monkeypatch,
                                  capsys):
    import mtda.support.usb as usb
    gadget, lun_file = _installed_gadget(make_server, tmp_path)

    def write_error(filename, content):
        raise OSError(525, 'Unknown error 525')

    monkeypatch.setattr(usb, 'write', write_error)
    assert gadget.set_medium(True) is False
    assert 'Unknown error 525' in capsys.readouterr().err
    # failing to eject is not an error of the storage
    assert gadget.set_medium(False) is False
    assert 'error:' not in capsys.readouterr().err
    monkeypatch.undo()
    assert gadget.set_medium(True) is True


def test_missing_medium(make_server, tmp_path, capsys):
    gadget, lun_file = _installed_gadget(make_server, tmp_path)
    (tmp_path / 'medium.img').unlink()
    assert gadget.set_medium(True) is False
    assert 'not found' in capsys.readouterr().err


def test_power_on_while_unsure_reuses_installed_gadget(running_server,
                                                       monkeypatch):
    s = running_server
    log = []
    s.network = Function(s, log)

    def install():
        log.append('install')
        s.usb_gadget.installed = True
        return True

    def remove():
        log.append('remove')
        s.usb_gadget.installed = False

    s.usb_gadget.install = install
    s.usb_gadget.remove = remove
    assert s.target_on() is True
    assert log == ['install', 'installed']

    # The status cannot be told: gadget stays installed
    log.clear()
    s.machine.backend.state = CONSTS.POWER.UNSURE
    s.machine.power.refresh()
    assert s.usb_gadget.installed is True
    assert log == []

    # Powering on while the gadget is already installed does not reinstall
    # it or re-run gadget_installed()
    assert s.target_on() is True
    assert log == []
    assert s.usb_gadget.installed is True

    # A failed power on stops the target completely: once it is known to
    # be off, the gadget is removed
    s.machine.backend.state = CONSTS.POWER.UNSURE
    s.machine.power.refresh()
    monkeypatch.setattr(s.machine.backend, 'on', lambda: False)
    assert s.target_on() is False
    assert log == ['removed', 'remove']
    assert s.usb_gadget.installed is False


def test_remove_pauses_usbf_console_before_removing_gadget(
        make_server, fake_powers):
    from mtda.console.usbf import UsbFunctionConsole
    s = make_server('[power.psu]\ndriver = fake\n'
                    '[console]\ndriver = usbf\n')
    assert isinstance(s.console_services['primary'].driver,
                      UsbFunctionConsole)
    events = []
    assert s.start() is True
    logger = s.console_services['primary'].logger
    logger.pause = lambda: events.append('pause') or True
    s.usb_gadget.remove = lambda: events.append('remove')
    s.composite_service._remove()
    assert events == ['pause', 'remove']
    s.stop()


def _gadget_with_medium(server, tmp_path, monkeypatch, hotplug=True):
    """Hotplugged storage (whose medium is tmp_path/medium.img, not
    created) attached to the target through the gadget installed in a
    directory, along with a network function."""
    import mtda.support.usb as usb
    storage = FakeStorage(server)
    storage.hotplug = hotplug
    attach_storage(server, storage)
    server.state.set_storage('primary', location=CONSTS.STORAGE.ON_TARGET)
    server.network = Function(server, [])
    server.network.setup()
    gadget = server.usb_gadget
    gadget.path = str(tmp_path / 'gadget')
    medium = tmp_path / 'medium.img'
    gadget.register('storage', str(medium), name='primary')
    assert gadget.set_medium(True) is True
    monkeypatch.setattr(usb, 'write', lambda f, c, mode='w': len(c))
    monkeypatch.setattr(usb.atexit, 'register', lambda func: None)
    monkeypatch.setattr(gadget, '_enable', lambda: True)
    return medium


def test_power_on_without_medium(running_server, tmp_path, monkeypatch):
    s = running_server
    medium = _gadget_with_medium(s, tmp_path, monkeypatch)
    # the target is powered on without its storage, which is reported
    assert s.target_on() is True
    assert s.usb_gadget.attached == {'primary': False}
    assert s.storage_status()[0] == CONSTS.STORAGE.UNKNOWN
    assert s.target_off() is True

    # attached once present
    medium.write_bytes(b'\0' * 512)
    assert s.target_on() is True
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET


def test_gadget_install_failure(running_server, monkeypatch, capsys):
    s = running_server
    s.network = Function(s, [])
    _fake_gadget(s.usb_gadget, [], installs=False)
    assert s.target_on() is False
    assert 'no USB device controller' in capsys.readouterr().err
    _fake_gadget(s.usb_gadget, [])
    assert s.target_on() is True
