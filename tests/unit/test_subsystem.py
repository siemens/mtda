# ---------------------------------------------------------------------------
# Unit tests for the subsystem (driver) registry and loader
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import configparser
import os
import subprocess
import sys

import pytest

from conftest import FakeDriverContext, console_drivers
from mtda.power.controller import PowerController
from mtda.subsystem import (Subsystem, SubsystemManager,
                            default_instance, instance_section,
                            instance_sections, lookup)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


class Recorder(PowerController):
    """Power driver recording the calls made by the base class."""

    def __init__(self, ctx, config=None, role=None):
        super().__init__(ctx, config, role)
        self.calls = []

    def pre_configure(self):
        self.calls.append('pre')

    def configure(self, conf):
        self.calls.append(('configure', conf))

    def post_configure(self):
        self.calls.append('post')

    def probe(self):
        return self.config.get('probe', 'yes') == 'yes'

    def activate(self):
        self.calls.append('activate')

    def deactivate(self):
        self.calls.append('deactivate')

    def on(self):
        return True

    def off(self):
        return True

    def status(self):
        return self.POWER_OFF


def _section(text, name):
    parser = configparser.ConfigParser()
    parser.read_string(text)
    return parser[name]


def test_driver_registers_driver():
    from mtda.power.shellcmd import ShellCmdPowerController
    assert lookup('power', 'shellcmd') is ShellCmdPowerController
    assert ShellCmdPowerController.kind == 'power'
    assert ShellCmdPowerController.driver == 'shellcmd'


def test_subclass_overrides_driver():
    from mtda.console.serial import SerialConsole
    from mtda.console.usbf import UsbFunctionConsole
    assert lookup('console', 'usbf') is UsbFunctionConsole
    assert lookup('console', 'serial') is SerialConsole
    assert issubclass(UsbFunctionConsole, SerialConsole)


def test_lookup_unknown_driver():
    with pytest.raises(ImportError):
        lookup('power', 'does-not-exist')


def test_lookup_module_without_driver():
    with pytest.raises(ImportError, match='does not provide a driver'):
        lookup('power', 'controller')


def test_lookup_is_lazy():
    # a fresh interpreter: drivers may already be imported by other tests
    code = ('import sys\n'
            'from mtda.subsystem import lookup\n'
            'assert "mtda.power.anel" not in sys.modules\n'
            'lookup("power", "anel")\n'
            'assert "mtda.power.anel" in sys.modules\n')
    subprocess.run([sys.executable, '-c', code], check=True, cwd=ROOT,
                   timeout=10)


class _IncompletePower(PowerController):
    def configure(self, conf):
        pass


@pytest.mark.parametrize('cls', [Subsystem, _IncompletePower])
def test_abstract_methods_enforced(cls):
    with pytest.raises(TypeError):
        cls(FakeDriverContext())


def test_constructor_stores_config_and_role():
    section = _section('[console.debug]\ndriver = x\nport = /dev/ttyS1\n',
                       'console.debug')
    driver = Recorder(FakeDriverContext(), section, 'console')
    assert driver.config == {'driver': 'x', 'port': '/dev/ttyS1'}
    assert driver.parser is section.parser
    assert driver.role == 'console'
    assert driver.name == 'console'
    # configure() is only called by setup()
    assert driver.calls == []


def test_setup_calls_hooks_in_order():
    driver = Recorder(FakeDriverContext(), _section('[power]\na = 1\n', 'power'))
    driver.setup()
    assert driver.calls == ['pre', ('configure', {'a': '1'}), 'post']


def test_manager_loads_configured_subsystems():
    parser = configparser.ConfigParser()
    parser.read_string('[power.psu]\ndriver = shellcmd\n'
                       '[console]\ndriver = serial\nport = /dev/ttyS0\n'
                       '[console.debug]\ndriver = serial\n'
                       'port = /dev/ttyS1\n')
    manager = SubsystemManager(FakeDriverContext())
    manager.load(parser)
    console, debug = manager.instances('console')['default'], manager.instances('console')['debug']
    power = manager.instances('power')['psu']
    assert power.driver == 'shellcmd'
    assert (power.role, power.name) == ('power', 'psu')
    # there is no default power
    assert manager.get('power') is None
    # the default console
    assert manager.get('console') is console
    assert type(console) is type(debug)
    assert (console.role, console.name, console.port) == \
        ('console', 'default', '/dev/ttyS0')
    assert (debug.role, debug.name, debug.port) == \
        ('console', 'debug', '/dev/ttyS1')
    assert [name for name, _ in manager.items()] == \
        ['power.psu', 'console.default', 'console.debug']


def test_usbf_console_port_follows_order():
    parser = configparser.ConfigParser()
    parser.read_string('[console]\ndriver = usbf\n'
                       '[console.debug]\ndriver = usbf\n')
    from mtda.support.usb import build_gadget
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    manager.load(parser)
    # the port is given by the gadget built from the declarations
    assert manager.instances('console')['default'].port is None
    gadget = build_gadget(agent, manager)
    assert manager.instances('console')['default'].port == '/dev/ttyGS0'
    assert manager.instances('console')['debug'].port == '/dev/ttyGS1'
    functions = gadget.functions
    assert functions['console:default']['name'] == 'acm.GS0'
    assert functions['console:debug']['name'] == 'acm.GS1'
    assert not any(key.startswith('storage') for key in functions)


def test_usbf_console_keeps_configured_port():
    from mtda.support.usb import build_gadget
    parser = configparser.ConfigParser()
    parser.read_string('[console]\ndriver = usbf\nport = /dev/ttyGS3\n')
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    manager.load(parser)
    build_gadget(agent, manager)
    assert manager.get('console').port == '/dev/ttyGS3'


def test_manager_resolves_driver_config():
    calls = []

    def resolve(kind, name, cls, conf):
        calls.append((kind, name, cls.driver))
        return dict(conf, port='/dev/resolved')

    parser = configparser.ConfigParser()
    parser.read_string('[console.debug]\ndriver = serial\n')
    manager = SubsystemManager(FakeDriverContext(), resolve=resolve)
    manager.load(parser)
    debug = manager.instances('console')['debug']
    assert calls == [('console', 'debug', 'serial')]
    assert debug.port == '/dev/resolved'
    assert debug.parser is parser


def _parser(text):
    parser = configparser.ConfigParser()
    parser.read_string(text)
    return parser


def test_storage_sections():
    parser = _parser('[storage.data]\ndriver = fake\n'
                     '[storage]\ndriver = fake\n'
                     '[storagex]\n[storage.b-2_x]\ndriver = fake\n')
    assert instance_sections(parser, 'storage') == [
        ('data', 'storage.data'), ('default', 'storage'),
        ('b-2_x', 'storage.b-2_x')]
    assert instance_section('storage', 'default') == 'storage.default'
    assert instance_section('storage', 'data') == 'storage.data'
    assert instance_section('console', 'debug') == 'console.debug'


@pytest.mark.parametrize('section, match', [
    ('storage.storage', r'use \[storage.default\] for the default storage'),
    ('storage.a b', 'names may only use letters'),
    ('storage.', 'names may only use letters'),
])
def test_invalid_storage_sections(section, match):
    parser = _parser(f'[{section}]\ndriver = fake\n')
    with pytest.raises(RuntimeError, match=match):
        instance_sections(parser, 'storage')
    with pytest.raises(RuntimeError, match=match):
        SubsystemManager(FakeDriverContext()).load(parser)


def test_default_instance():
    assert default_instance('storage', []) is None
    assert default_instance('storage', ['data', 'default']) == 'default'
    # only the instance configured in [<kind>] is the default one
    assert default_instance('storage', ['data', 'other']) is None
    assert default_instance('console', ['debug']) is None


def test_manager_loads_storages(fake_storages):
    calls = []

    def resolve(kind, name, cls, conf):
        calls.append((kind, name))
        return dict(conf)

    parser = _parser('[storage.data]\ndriver = fake\n'
                     '[power.psu]\ndriver = shellcmd\n'
                     '[storage]\ndriver = fake\n')
    manager = SubsystemManager(FakeDriverContext(), resolve=resolve)
    manager.load(parser)
    assert list(manager.instances('storage')) == ['data', 'default']
    data, default = manager.instances('storage')['data'], manager.instances('storage')['default']
    assert (data.role, data.name) == ('storage', 'data')
    assert (default.role, default.name) == ('storage', 'default')
    assert ('storage', 'data') in calls and ('storage', 'default') in calls
    assert [name for name, _ in manager.items()] == \
        ['power.psu', 'storage.data', 'storage.default']
    # the default storage is the one configured in [storage]
    assert manager.get('storage') is default


def test_manager_without_default_storage(fake_storages):
    manager = SubsystemManager(FakeDriverContext())
    manager.load(_parser('[storage.b]\ndriver = fake\n'
                         '[storage.a]\ndriver = fake\n'))
    assert default_instance('storage', manager.instances('storage')) is None
    assert manager.get('storage') is None
    replacement = Recorder(FakeDriverContext())
    manager._set('storage', replacement)
    assert manager.instances('storage')['default'] is replacement
    assert manager.get('storage') is replacement
    assert default_instance('storage', manager.instances('storage')) == 'default'
    other = Recorder(FakeDriverContext())
    manager._set('storage', other, 'a')
    assert manager.instances('storage')['a'] is other
    # replaced drivers come last
    assert list(manager.instances('storage')) == ['b', 'default', 'a']


def test_manager_set_instance_of_plain_subsystem():
    with pytest.raises(ValueError, match='network has no instances'):
        SubsystemManager(FakeDriverContext())._set('network', Recorder(FakeDriverContext()), 'x')


def test_single_instance_storage_driver():
    parser = _parser('[storage]\ndriver = docker\n'
                     '[storage.data]\ndriver = docker\n')
    agent = FakeDriverContext()
    with pytest.raises(RuntimeError, match=r"driver 'docker' supports a "
                       r"single storage, found: \[storage\], "
                       r"\[storage.data\]"):
        SubsystemManager(agent).load(parser)


def test_single_instance_console_driver():
    parser = _parser('[console]\ndriver = docker\n'
                     '[console.debug]\ndriver = docker\n')
    with pytest.raises(RuntimeError, match=r"driver 'docker' supports a "
                       r"single console, found: \[console\], "
                       r"\[console.debug\]"):
        SubsystemManager(FakeDriverContext()).load(parser)


def test_single_instance_rejected_by_agent(make_server):
    with pytest.raises(RuntimeError, match="supports a single storage"):
        make_server('[storage]\ndriver = docker\n'
                    '[storage.data]\ndriver = docker\n')


def test_physical_machine_rejects_virtual_drivers(make_server):
    from mtda.machine.physical import PhysicalBackend

    class VirtualPower(Recorder):
        machine = 'qemu'
        driver = 'virtual'

    backend = PhysicalBackend(FakeDriverContext())
    with pytest.raises(ValueError, match="power driver 'virtual' requires "
                                         "a qemu machine"):
        backend.resolve('power', 'power', VirtualPower, {})
    assert backend.resolve('power', 'power', Recorder, {'a': '1'}) == \
        {'a': '1'}


def test_machine_type(make_server):
    s = make_server('[machine]\ntype = physical\n')
    assert s.machine.type == 'physical'
    assert s.machine.backend.type == 'physical'
    assert s.machine.backend.supports_firmware is False


def test_unknown_machine_type(make_server):
    with pytest.raises(ValueError, match="unknown machine type 'vax'"):
        make_server('[machine]\ntype = vax\n')


def test_machine_backend_wraps_drivers(make_server):
    s = make_server()
    events = []
    power = Recorder(s.driver_ctx)
    power.activate = lambda: events.append('power on')
    power.deactivate = lambda: events.append('power off')
    s.machine.subsystems._set('power', power, 'psu')
    s.machine.backend.activate = lambda: events.append('backend on')
    s.machine.backend.deactivate = lambda: events.append('backend off')
    assert s.start() is True
    s.stop()
    assert events[:2] == ['backend on', 'power on']
    assert events[-2:] == ['power off', 'backend off']


def test_network_usbf_driver():
    from mtda.network.usbf import UsbFunctionController
    assert lookup('network', 'usbf') is UsbFunctionController
    assert UsbFunctionController.kind == 'network'
    assert UsbFunctionController.driver == 'usbf'


def test_manager_loads_network_usbf():
    parser = configparser.ConfigParser()
    parser.read_string('[network]\n'
                       'driver = usbf\n'
                       'ipv4 = 192.168.10.1/24\n'
                       'dhcp = yes\n'
                       'gateway = no\n')
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    manager.load(parser)
    net = manager.get('network')
    assert net is not None
    assert net.driver == 'usbf'
    assert net.ipv4 == '192.168.10.1/24'
    assert net.dhcp is True
    assert net.gateway is False
    from mtda.support.usb import NetworkFunction
    assert net.usb_function() == NetworkFunction()


def test_network_usbf_imports_without_distutils():
    # Verify that mtda.network.usbf does not require distutils
    code = ('import sys\n'
            'sys.modules["distutils"] = None\n'
            'sys.modules["distutils.util"] = None\n'
            'import mtda.network.usbf\n')
    subprocess.run([sys.executable, '-c', code], check=True, cwd=ROOT,
                   timeout=10)


def test_manager_rejects_missing_driver():
    manager = SubsystemManager(FakeDriverContext())
    with pytest.raises(RuntimeError, match=r'\[power\.psu\]: no driver '
                                           r'configured'):
        manager.load(_parser('[power.psu]\nfoo = bar\n'))
    with pytest.raises(RuntimeError, match=r'\[video\]: no driver configured'):
        manager.load(_parser('[video]\nport = 8080\n'))


def test_manager_rejects_unknown_driver():
    manager = SubsystemManager(FakeDriverContext())
    with pytest.raises(RuntimeError,
                       match=r"\[console\]: unknown console driver "
                             r"'does-not-exist'"):
        manager.load(_parser('[power.psu]\ndriver = shellcmd\n'
                             '[console]\ndriver = does-not-exist\n'))
    assert list(manager) == []
    with pytest.raises(RuntimeError,
                       match=r"\[video\]: unknown video driver 'nope'"):
        manager.load(_parser('[video]\ndriver = nope\n'))


def test_manager_reports_driver_import_error(monkeypatch):
    import mtda.subsystem

    def broken_lookup(kind, driver):
        raise ImportError('No module named foo')

    monkeypatch.setattr(mtda.subsystem, 'lookup', broken_lookup)
    manager = SubsystemManager(FakeDriverContext())
    with pytest.raises(RuntimeError,
                       match=r"\[power\.psu\]: power driver 'broken' could "
                             r"not be loaded: No module named foo"):
        manager.load(_parser('[power.psu]\ndriver = broken\n'))


def test_manager_order_and_lifecycle():
    manager = SubsystemManager(FakeDriverContext())
    video = Recorder(FakeDriverContext())
    power = Recorder(FakeDriverContext())
    manager._set('video', video)
    manager._set('power', power)
    assert list(manager) == [power, video]
    events = []
    power.activate = lambda: events.append('power on')
    video.activate = lambda: events.append('video on')
    power.deactivate = lambda: events.append('power off')
    video.deactivate = lambda: events.append('video off')
    manager.activate()
    manager.deactivate()
    assert events == ['power on', 'video on', 'video off', 'power off']
    manager._set('video', None)
    assert manager.get('video') is None


def test_manager_probe_failure():
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    manager._set('power', Recorder(agent, {'probe': 'no'}))
    assert manager.probe() is False
    assert agent.errors == ['probe of the power.default (None) failed!']


def test_manager_load_reports_missing_command():
    from mtda import commands
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)

    def create(*args, **kwargs):
        # a driver running a command to configure itself
        commands.check_output(['mtda-no-such-command'])

    manager.create = create
    section = _section('[power.psu]\ndriver = shellcmd\n', 'power.psu')
    assert manager._load('power', section, 'power', 'psu') is None
    assert agent.errors == ['configuration of power.psu failed: '
                            'mtda-no-such-command: command not found']


def test_create_driver_with_role_and_name():
    manager = SubsystemManager(FakeDriverContext())
    section = _section('[console.debug]\ndriver = serial\n'
                       'port = /dev/ttyS1\n', 'console.debug')
    console = manager.create('console', section, 'console', 'debug')
    assert (console.role, console.name, console.port) == \
        ('console', 'debug', '/dev/ttyS1')


def test_server_exposes_drivers(make_server):
    s = make_server('[power.psu]\ndriver = shellcmd\n')
    psu = s.power_services['psu'].driver
    assert psu.driver == 'shellcmd'
    assert s.power_services['psu'].driver is psu
    assert not hasattr(s, 'power')
    assert console_drivers(s) == {}


def test_no_video_console_driver():
    manager = SubsystemManager(FakeDriverContext())
    with pytest.raises(RuntimeError,
                       match=r"\[console\.video\]: unknown console driver "
                             r"'video'"):
        manager.load(_parser('[console.video]\ndriver = video\n'))
    assert list(manager) == []


def test_server_start_fails_on_probe(make_server, capsys):
    s = make_server()
    s.machine.subsystems._set('power', Recorder(s.driver_ctx, {'probe': 'no'}), 'psu')
    assert s.start() is False
    assert 'probe of the power.psu' in capsys.readouterr().err


def test_shellcmd_logs_errors_on_failure(make_server, capsys, monkeypatch):
    import subprocess
    s = make_server('[main]\ndebug = 1\n'
                    '[power.psu]\ndriver = shellcmd\n'
                    'on-cmd = /bin/true\n'
                    'off-cmd = /bin/true\n'
                    'check-on = /bin/true\n')
    power = s.power_services['psu'].driver

    def fail_proc(cmd, shell=True, capture_output=True):
        return subprocess.CompletedProcess(cmd, 2, stdout=b'', stderr=b'device failure')

    monkeypatch.setattr(subprocess, 'run', fail_proc)

    assert power.on() is False
    assert 'power.shellcmd.on() failed (2): device failure' in capsys.readouterr().err

    assert power.off() is False
    assert 'power.shellcmd.off() failed (2): device failure' in capsys.readouterr().err

    assert power.status() == power.POWER_UNSURE
    assert 'power.shellcmd.status() failed (2): device failure' in capsys.readouterr().err


# -- devices of the drivers ---------------------------------------------------

class Needs(Recorder):
    """Power driver needing the given device nodes."""

    def __init__(self, mtda, paths=()):
        super().__init__(mtda)
        self.paths = list(paths)
        self.probed = False

    def devices(self):
        return self.paths

    def probe(self):
        self.probed = True
        return True


def test_devices_default_empty():
    assert Recorder(FakeDriverContext()).devices() == []


def test_wait_for_devices_created_during_wait(tmp_path):
    import threading
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    first, second = tmp_path / 'ttyUSB0', tmp_path / 'sda'
    manager._set('power', Needs(agent, [str(first)]), 'a')
    manager._set('power', Needs(agent, [str(second)]), 'b')
    timers = [threading.Timer(0.05, first.write_bytes, (b'',)),
              threading.Timer(0.1, second.write_bytes, (b'',))]
    for timer in timers:
        timer.start()
    try:
        assert manager.wait_for_devices(2) is True
    finally:
        for timer in timers:
            timer.cancel()
    assert agent.errors == []


def test_wait_for_devices_missing(tmp_path):
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    present = tmp_path / 'present'
    present.write_bytes(b'')
    missing = str(tmp_path / 'missing')
    manager._set('power', Needs(agent, [str(present)]), 'a')
    manager._set('power', Needs(agent, [missing]), 'b')
    assert manager.wait_for_devices(0.1) is False
    assert agent.errors == [f'device {missing} of the power.b (None) '
                            'not found after 0.1s']


def test_wait_for_devices_deduplicated(tmp_path, monkeypatch):
    import mtda.subsystem
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    path = str(tmp_path / 'ttyUSB0')
    manager._set('power', Needs(agent, [path]), 'a')
    manager._set('power', Needs(agent, [path]), 'b')
    calls = []
    monkeypatch.setattr(mtda.subsystem, 'wait_for_paths',
                        lambda paths, timeout, debug: calls.append(paths)
                        or list(paths))
    assert manager.wait_for_devices(0) is False
    assert calls == [[path]]
    # reported once, for the first driver needing it
    assert agent.errors == [f'device {path} of the power.a (None) '
                            'not found after 0s']


def test_wait_for_devices_without_devices(monkeypatch):
    import mtda.subsystem
    monkeypatch.setattr(mtda.subsystem, 'wait_for_paths',
                        lambda *args: pytest.fail('not expected'))
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    manager._set('power', Needs(agent), 'a')
    assert manager.wait_for_devices(30) is True


def test_activation_failure_deactivates_activated_drivers():
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    power, video = Recorder(agent), Recorder(agent)
    manager._set('power', power, 'psu')
    manager._set('video', video)

    def fail():
        raise subprocess.CalledProcessError(1, 'dmsetup')

    video.activate = fail
    assert manager.activate() is False
    assert power.calls == ['activate', 'deactivate']
    assert video.calls == []
    assert len(agent.errors) == 1
    assert agent.errors[0].startswith('activation of the video (None) '
                                      'failed: ')


def test_activation_returning_false_fails():
    agent = FakeDriverContext()
    manager = SubsystemManager(agent)
    power = Recorder(agent)
    power.activate = lambda: False
    manager._set('power', power, 'psu')
    assert manager.activate() is False
    assert agent.errors == ['activation of the power.psu (None) failed!']


def test_server_start_fails_on_driver_activation(make_server, capsys):
    s = make_server()
    psu = Recorder(s.driver_ctx)

    def fail():
        raise RuntimeError('no such device')

    psu.activate = fail
    s.machine.subsystems._set('power', psu, 'psu')
    assert s.start() is False
    assert 'activation of the power.psu' in capsys.readouterr().err


def test_server_start_waits_for_devices(make_server, tmp_path, capsys):
    s = make_server()
    s.device_wait_timeout = 0
    missing = str(tmp_path / 'ttyUSB0')
    psu = Needs(s, [missing])
    s.machine.subsystems._set('power', psu, 'psu')
    assert s.start() is False
    assert psu.probed is False
    assert f'device {missing} of the power.psu' in capsys.readouterr().err


def test_serial_console_devices():
    manager = SubsystemManager(FakeDriverContext())
    manager.load(_parser('[console]\ndriver = serial\n'
                         '[console.debug]\ndriver = serial\n'
                         'port = /dev/ttyS1\n'
                         '[console.usb]\ndriver = usbf\n'))
    assert manager.instances('console')['default'].devices() == ['/dev/ttyUSB0']
    assert manager.instances('console')['debug'].devices() == ['/dev/ttyS1']
    # hotplugged consoles may show up at any time
    assert manager.instances('console')['usb'].devices() == []
    manager.instances('console')['debug'].hotplug = True
    assert manager.instances('console')['debug'].devices() == []


def test_ustreamer_devices(tmp_path):
    manager = SubsystemManager(FakeDriverContext())
    manager.load(_parser('[video]\ndriver = ustreamer\n'))
    assert manager.get('video').devices() == ['/dev/video0']
    manager = SubsystemManager(FakeDriverContext())
    manager.load(_parser('[video]\ndriver = ustreamer\n'
                         'device = /dev/video2\n'))
    video = manager.get('video')
    assert video.devices() == ['/dev/video2']
    # a vanished device is reported by probe()
    video.dev = str(tmp_path / 'video2')
    assert video.probe() is False


@pytest.fixture
def usbf_commands(monkeypatch):
    """Commands run by the usbf storage driver (blockdev and dmsetup
    succeed, losetup returns /dev/loop7, losetup -j the lines of
    commands.loops for the file). The device-mapper devices created and
    removed with dmsetup are tracked (see _dm_exists())."""
    import atexit
    import mtda.storage.usbf as usbf

    class Commands(list):
        loops = {}

    commands = Commands()
    mapped = set()

    def check_output(cmd, text=None):
        commands.append(cmd)
        if 'losetup' in cmd[0] and cmd[1] == '-j':
            return ''.join(f'{loop}: [2049]:12 ({cmd[2]})\n'
                           for loop in commands.loops.get(cmd[2], []))
        return '/dev/loop7\n' if 'losetup' in cmd[0] else '2048\n'

    def check_call(cmd):
        commands.append(cmd)
        if cmd[0] == '/sbin/dmsetup' and cmd[1] == 'create':
            mapped.add(cmd[2])
        elif cmd[0] == '/sbin/dmsetup' and cmd[1] == 'remove':
            mapped.discard(cmd[2])

    monkeypatch.setattr(usbf.commands, 'check_output', check_output)
    monkeypatch.setattr(usbf.commands, 'check_call', check_call)
    monkeypatch.setattr(usbf.commands, 'run', check_call)
    monkeypatch.setattr(usbf.UsbFunctionController, '_dm_exists',
                        lambda self, name: name in mapped)
    monkeypatch.setattr(atexit, 'register', lambda func: None)
    return commands


def _usbf_storage(text):
    manager = SubsystemManager(FakeDriverContext())
    manager.load(_parser(text))
    return list(manager.instances('storage').values())[0]


def test_usbf_storage_devices(usbf_commands, tmp_path):
    storage = _usbf_storage('[storage]\ndriver = usbf\n'
                            'device = /dev/sda\n')
    assert storage.devices() == ['/dev/sda']
    storage = _usbf_storage('[storage]\ndriver = usbf\n'
                            'device = /dev/sda\ncow = /dev/sdb\n')
    assert storage.devices() == ['/dev/sda', '/dev/sdb']
    image = tmp_path / 'disk.img'
    image.write_bytes(b'\0' * 512)
    storage = _usbf_storage(f'[storage]\ndriver = usbf\ndevice = {image}\n')
    assert storage.devices() == []
    assert storage.file == '/dev/loop7'


def test_usbf_cow_set_up_on_activation(usbf_commands, tmp_path):
    storage = _usbf_storage('[storage.data]\ndriver = usbf\n'
                            'device = /dev/sda\ncow = /dev/sdb\n')
    # only settings are parsed when configured
    assert usbf_commands == []
    assert storage.file == '/dev/mapper/mtda-cow-data'
    assert storage.base_device == '/dev/sda'
    from mtda.support.usb import StorageFunction
    assert storage.usb_function() == \
        StorageFunction('data', '/dev/mapper/mtda-cow-data')
    storage.activate()
    assert usbf_commands == [
        ['/sbin/blockdev', '--getsz', '/dev/sda'],
        ['/sbin/dmsetup', 'create', 'mtda-base-data', '--table',
         '0 2048 snapshot-origin /dev/sda'],
        ['/sbin/dmsetup', 'create', 'mtda-cow-data', '--table',
         '0 2048 snapshot /dev/sda /dev/sdb P 8'],
    ]
    assert storage.base_size == '2048'


def test_usbf_cow_activation_failure(usbf_commands, monkeypatch):
    import mtda.storage.usbf as usbf
    storage = _usbf_storage('[storage]\ndriver = usbf\n'
                            'device = /dev/sda\ncow = /dev/sdb\n')

    def fail(cmd, text=None):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(usbf.commands, 'check_output', fail)
    cleanups = []
    monkeypatch.setattr(storage, 'cleanup_cow',
                        lambda: cleanups.append('cleanup'))
    with pytest.raises(subprocess.CalledProcessError):
        storage.activate()
    assert cleanups == ['cleanup', 'cleanup']


def test_usbf_leftover_loops_detached_on_configure(usbf_commands, tmp_path):
    image = tmp_path / 'disk.img'
    image.write_bytes(b'\0' * 512)
    usbf_commands.loops[str(image)] = ['/dev/loop2', '/dev/loop5']
    storage = _usbf_storage(f'[storage]\ndriver = usbf\ndevice = {image}\n')
    assert usbf_commands == [
        ['/usr/sbin/losetup', '-j', str(image)],
        ['/usr/sbin/losetup', '-d', '/dev/loop2'],
        ['/usr/sbin/losetup', '-d', '/dev/loop5'],
        ['/usr/sbin/losetup', '-f', '--show', str(image)],
    ]
    assert storage.loop_device == '/dev/loop7'


def test_usbf_leftover_loops_detach_failures_ignored(usbf_commands,
                                                     monkeypatch, tmp_path):
    import mtda.storage.usbf as usbf
    image = tmp_path / 'disk.img'
    image.write_bytes(b'\0' * 512)
    usbf_commands.loops[str(image)] = ['/dev/loop2']

    def fail(cmd):
        usbf_commands.append(cmd)
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(usbf.commands, 'check_call', fail)
    storage = _usbf_storage(f'[storage]\ndriver = usbf\ndevice = {image}\n')
    assert usbf_commands[-2:] == [
        ['/usr/sbin/losetup', '-d', '/dev/loop2'],
        ['/usr/sbin/losetup', '-f', '--show', str(image)],
    ]
    assert storage.loop_device == '/dev/loop7'


def test_usbf_loops_released_on_deactivation(usbf_commands, tmp_path):
    image = tmp_path / 'disk.img'
    image.write_bytes(b'\0' * 512)
    cow = tmp_path / 'cow.img'
    storage = _usbf_storage('[storage.data]\ndriver = usbf\n'
                            f'device = {image}\ncow = {cow}\n')
    usbf_commands.clear()
    usbf_commands.loops[str(cow)] = ['/dev/loop3']
    storage.activate()
    assert usbf_commands[:4] == [
        ['/sbin/blockdev', '--getsz', '/dev/loop7'],
        ['/usr/sbin/losetup', '-j', str(cow)],
        ['/usr/sbin/losetup', '-d', '/dev/loop3'],
        ['/usr/sbin/losetup', '-f', '--show', str(cow)],
    ]
    assert storage.cow_loop == '/dev/loop7'
    usbf_commands.clear()
    storage.deactivate()
    assert usbf_commands == [
        ['/sbin/dmsetup', 'remove', 'mtda-cow-data'],
        ['/sbin/dmsetup', 'remove', 'mtda-base-data'],
        ['/usr/sbin/losetup', '-d', '/dev/loop7'],
        ['/usr/sbin/losetup', '-d', '/dev/loop7'],
    ]
    assert storage.cow_loop is None
    assert storage.loop_device is None
    # again when the agent exits (atexit): nothing left to release
    usbf_commands.clear()
    storage.cleanup()
    assert usbf_commands == []


def test_usbf_loop_released_on_deactivation_without_cow(usbf_commands,
                                                        tmp_path):
    image = tmp_path / 'disk.img'
    image.write_bytes(b'\0' * 512)
    storage = _usbf_storage(f'[storage]\ndriver = usbf\ndevice = {image}\n')
    storage.activate()
    usbf_commands.clear()
    storage.deactivate()
    assert usbf_commands == [['/usr/sbin/losetup', '-d', '/dev/loop7']]


def test_usbf_device_deactivation_runs_no_command(usbf_commands):
    storage = _usbf_storage('[storage]\ndriver = usbf\ndevice = /dev/sda\n')
    storage.activate()
    storage.deactivate()
    assert usbf_commands == []


def _usbf_cow_storage(usbf_commands, monkeypatch, tmp_path):
    """Activated usbf storage with a copy-on-write device, images are
    written to a file of tmp_path (opened paths are recorded)."""
    import mtda.storage.helpers.image as image
    storage = _usbf_storage('[storage.data]\ndriver = usbf\n'
                            'device = /dev/sda\ncow = /dev/sdb\n')
    storage.activate()
    usbf_commands.clear()
    medium = tmp_path / 'medium'
    medium.write_bytes(b'\0' * 1024)
    storage.opened = []

    def fake_open(path, mode):
        storage.opened.append(path)
        return open(medium, mode)

    monkeypatch.setattr(image, 'open', fake_open, raising=False)
    return storage


DD_COW = ['/bin/dd', 'if=/dev/zero', 'of=/dev/sdb', 'bs=1M', 'count=4',
          'conv=fsync']
REMOVE_COW = ['/sbin/dmsetup', 'remove', 'mtda-cow-data']
CREATE_COW = ['/sbin/dmsetup', 'create', 'mtda-cow-data', '--table',
              '0 2048 snapshot /dev/sda /dev/sdb P 8']


def test_usbf_cow_removed_while_writing(usbf_commands, monkeypatch,
                                        tmp_path):
    storage = _usbf_cow_storage(usbf_commands, monkeypatch, tmp_path)
    assert storage.open() is True
    # written to the origin without the snapshot: no copy-on-write
    assert storage.opened == ['/dev/mapper/mtda-base-data']
    assert usbf_commands == [REMOVE_COW, DD_COW]
    assert storage.write(b'data') == 4
    usbf_commands.clear()
    # the snapshot is created again (empty) once closed
    assert storage.close() is True
    assert usbf_commands == [DD_COW, CREATE_COW]
    assert storage._dm_exists('mtda-cow-data')


def test_usbf_cow_restored_when_written_to_target(usbf_commands, monkeypatch,
                                                  tmp_path):
    storage = _usbf_cow_storage(usbf_commands, monkeypatch, tmp_path)
    storage.usb = type('Usb', (), {'set_medium': lambda self, on: True})()
    assert storage.open() is True
    assert not storage._dm_exists('mtda-cow-data')
    assert storage.to_target() is True
    assert storage._dm_exists('mtda-cow-data')


def test_usbf_cow_restored_when_open_fails(usbf_commands, monkeypatch,
                                           tmp_path):
    import mtda.storage.helpers.image as image
    storage = _usbf_cow_storage(usbf_commands, monkeypatch, tmp_path)

    def fail(path, mode):
        raise PermissionError(13, 'denied', path)

    monkeypatch.setattr(image, 'open', fail, raising=False)
    with pytest.raises(PermissionError):
        storage.open()
    assert usbf_commands == [REMOVE_COW, DD_COW, CREATE_COW]
    assert storage.handle is None
    assert storage._dm_exists('mtda-cow-data')


def test_usbf_cow_restored_when_reset_fails(usbf_commands, monkeypatch,
                                            tmp_path):
    import mtda.storage.usbf as usbf
    storage = _usbf_cow_storage(usbf_commands, monkeypatch, tmp_path)
    check_call = usbf.commands.check_call

    def fail_dd(cmd):
        if cmd[0] == '/bin/dd':
            raise subprocess.CalledProcessError(1, cmd)
        check_call(cmd)

    monkeypatch.setattr(usbf.commands, 'check_call', fail_dd)
    with pytest.raises(subprocess.CalledProcessError):
        storage.open()
    assert usbf_commands == [REMOVE_COW, CREATE_COW]
    assert storage._dm_exists('mtda-cow-data')
    assert storage.opened == []


def test_usbf_cow_rollback_and_commit(usbf_commands, monkeypatch, tmp_path):
    storage = _usbf_cow_storage(usbf_commands, monkeypatch, tmp_path)
    assert storage.rollback() is True
    assert usbf_commands == [REMOVE_COW, DD_COW, CREATE_COW]
    usbf_commands.clear()
    assert storage.commit() is True
    assert usbf_commands == [
        ['/sbin/dmsetup', 'suspend', 'mtda-base-data'],
        REMOVE_COW,
        ['/sbin/dmsetup', 'reload', 'mtda-base-data', '--table',
         '0 2048 snapshot-merge /dev/sda /dev/sdb P 8'],
        ['/sbin/dmsetup', 'resume', 'mtda-base-data'],
        ['/sbin/dmsetup', 'status', 'mtda-base-data'],
        ['/sbin/dmsetup', 'suspend', 'mtda-base-data'],
        ['/sbin/dmsetup', 'reload', 'mtda-base-data', '--table',
         '0 2048 snapshot-origin /dev/sda'],
        ['/sbin/dmsetup', 'resume', 'mtda-base-data'],
        CREATE_COW,
    ]
    # without the copy-on-write device, it is only created
    storage._remove_cow()
    usbf_commands.clear()
    assert storage.rollback() is True
    assert usbf_commands == [DD_COW, CREATE_COW]


def test_usbf_image_file_cow_rebuilt_after_write(usbf_commands, monkeypatch,
                                                 tmp_path):
    import mtda.storage.helpers.image as image
    image_file = tmp_path / 'disk.img'
    image_file.write_bytes(b'\0' * 1024)
    storage = _usbf_storage('[storage.data]\ndriver = usbf\n'
                            f'device = {image_file}\ncow = /dev/sdb\n')
    storage.activate()
    usbf_commands.clear()
    monkeypatch.setattr(image, 'open', open, raising=False)
    assert storage.open() is True
    assert storage.handle.name == str(image_file)
    assert usbf_commands == [REMOVE_COW, DD_COW]
    usbf_commands.clear()
    assert storage.close() is True
    assert usbf_commands == [
        DD_COW,
        ['/sbin/dmsetup', 'create', 'mtda-cow-data', '--table',
         '0 2048 snapshot /dev/loop7 /dev/sdb P 8'],
        # _refresh(): the devices pick up the new image
        REMOVE_COW,
        ['/sbin/dmsetup', 'remove', 'mtda-base-data'],
        ['/usr/sbin/losetup', '-c', '/dev/loop7'],
        ['/sbin/blockdev', '--flushbufs', '/dev/loop7'],
        ['/sbin/blockdev', '--getsz', '/dev/loop7'],
        ['/sbin/dmsetup', 'create', 'mtda-base-data', '--table',
         '0 2048 snapshot-origin /dev/loop7'],
        ['/sbin/dmsetup', 'create', 'mtda-cow-data', '--table',
         '0 2048 snapshot /dev/loop7 /dev/sdb P 8'],
    ]


# -- driver context ----------------------------------------------------------

def test_driver_context_members():
    from mtda.subsystem import DriverContext
    logged = []
    ctx = DriverContext(lambda level, msg: logged.append((level, msg)),
                        lambda msg: logged.append(msg))
    ctx.debug(2, 'hello')
    ctx.error('oops')
    assert logged == [(2, 'hello'), 'oops']
    # nothing else of the agent
    for name in ('notify_write', 'publish', 'target_on', 'keyboard',
                 'usb_gadget'):
        assert not hasattr(ctx, name)


def test_server_gives_drivers_the_context(make_server):
    from mtda.subsystem import DriverContext
    s = make_server('[power.psu]\ndriver = shellcmd\non-cmd = true\n'
                    'off-cmd = true\n')
    assert isinstance(s.driver_ctx, DriverContext)
    assert s.power_services['psu'].driver.ctx is s.driver_ctx
    assert s.machine.backend.ctx is s.driver_ctx
    # no USB function driver: no gadget
    assert s.machine.usb_gadget is None
    assert not hasattr(s, 'usb_gadget')
    assert not hasattr(s, 'notify_write')


def test_assistant_gets_the_agent(monkeypatch):
    import mtda.subsystem

    class FakeAssistant(Recorder):
        kind = 'assistant'
        driver = 'fake'

    lookup = mtda.subsystem.lookup
    monkeypatch.setattr(
        mtda.subsystem, 'lookup',
        lambda kind, driver: FakeAssistant
        if (kind, driver) == ('assistant', 'fake') else lookup(kind, driver))
    ctx, agent = FakeDriverContext(), object()
    manager = SubsystemManager(ctx, agent=agent)
    manager.load(_parser('[assistant]\ndriver = fake\n'
                         '[power.psu]\ndriver = shellcmd\n'))
    # homekit uses the agent API: documented exception
    assert manager.get('assistant').ctx is agent
    assert manager.instances('power')['psu'].ctx is ctx


# -- progress of storage writes ----------------------------------------------

def test_storage_driver_reports_writes_to_its_owner():
    from mtda.storage.controller import StorageController

    class Storage(StorageController):
        def write(self, data):
            self.notify_write(size=len(data))

    # only the progress reporting is used
    Storage.__abstractmethods__ = frozenset()
    storage = Storage(FakeDriverContext())
    # no owner: ignored
    storage.write(b'abc')
    progress = []
    storage.on_write = lambda **kwargs: progress.append(kwargs)
    storage.write(b'abc')
    storage.notify_write(seek=4, mapped=8)
    assert progress == [{'size': 3, 'seek': 0, 'mapped': 0},
                        {'size': 0, 'seek': 4, 'mapped': 8}]


def test_storage_service_receives_write_progress(make_server):
    from conftest import FakeStorage, attach_storage
    s = make_server()
    driver = FakeStorage(s.driver_ctx)
    service = attach_storage(s, driver, 'data')
    progress = []
    service.writer.notify_write = \
        lambda **kwargs: progress.append(kwargs)
    assert driver.on_write == service.notify_write
    driver.on_write(size=3, seek=0, mapped=0)
    assert progress == [{'size': 3, 'seek': 0, 'mapped': 0}]
