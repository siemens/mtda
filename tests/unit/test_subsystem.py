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

from mtda.power.controller import PowerController
from mtda.subsystem import (SUBSYSTEMS, Subsystem, SubsystemManager,
                            default_instance, instance_section,
                            instance_sections, lookup)
from mtda.support.usb import CompositeGadget

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


class Agent:
    """Minimal "mtda" object drivers call back into."""

    power = None

    def __init__(self):
        self.errors = []
        self.usb_gadget = CompositeGadget(self)

    def debug(self, level, msg):
        pass

    def error(self, msg):
        self.errors.append(msg)


class Recorder(PowerController):
    """Power driver recording the calls made by the base class."""

    def __init__(self, mtda, config=None, role=None):
        super().__init__(mtda, config, role)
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


def test_driver_subclass_declaration():
    class DummyController(PowerController, driver='dummy'):
        pass
    assert DummyController.driver == 'dummy'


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
    subprocess.run([sys.executable, '-c', code], check=True, cwd=ROOT)


def test_abstract_methods_enforced():
    class Incomplete(PowerController):
        def configure(self, conf):
            pass

    with pytest.raises(TypeError):
        Incomplete(Agent())


def test_constructor_stores_config_and_role():
    section = _section('[console.debug]\ndriver = x\nport = /dev/ttyS1\n',
                       'console.debug')
    driver = Recorder(Agent(), section, 'console')
    assert driver.config == {'driver': 'x', 'port': '/dev/ttyS1'}
    assert driver.parser is section.parser
    assert driver.role == 'console'
    assert driver.name == 'console'
    # configure() is only called by setup()
    assert driver.calls == []


def test_role_defaults_to_kind():
    driver = Recorder(Agent())
    assert driver.role == 'power'
    assert driver.name == 'power'
    assert driver.machine is None
    assert driver.config == {}
    assert driver.parser is None


def test_setup_calls_hooks_in_order():
    driver = Recorder(Agent(), _section('[power]\na = 1\n', 'power'))
    driver.setup()
    assert driver.calls == ['pre', ('configure', {'a': '1'}), 'post']


def test_power_comes_first():
    assert SUBSYSTEMS[0].name == 'power'


def test_no_monitor_subsystem():
    assert [s.name for s in SUBSYSTEMS if s.kind == 'console'] == \
        ['console']


def test_manager_loads_configured_subsystems():
    parser = configparser.ConfigParser()
    parser.read_string('[power.psu]\ndriver = shellcmd\n'
                       '[console]\ndriver = serial\nport = /dev/ttyS0\n'
                       '[console.debug]\ndriver = serial\n'
                       'port = /dev/ttyS1\n')
    manager = SubsystemManager(Agent())
    manager.load(parser)
    console, debug = manager.consoles['primary'], manager.consoles['debug']
    power = manager.instances('power')['psu']
    assert power.driver == 'shellcmd'
    assert (power.role, power.name) == ('power', 'psu')
    # there is no default power
    assert manager.get('power') is None
    # the default console
    assert manager.get('console') is console
    assert type(console) is type(debug)
    assert (console.role, console.name, console.port) == \
        ('console', 'primary', '/dev/ttyS0')
    assert (debug.role, debug.name, debug.port) == \
        ('console', 'debug', '/dev/ttyS1')
    assert [name for name, _ in manager.items()] == \
        ['power.psu', 'console', 'console.debug']


@pytest.mark.parametrize('section, match', [
    ('power', r'invalid power section \[power\]: power outlets are '
              r'configured in \[power\.<name>\]'),
    ('power.primary', r'invalid power section \[power.primary\]: reserved '
                      r'name'),
    ('power.power', r'invalid power section \[power.power\]: reserved name'),
])
def test_power_sections_rejected(section, match):
    with pytest.raises(RuntimeError, match=match):
        SubsystemManager(Agent()).load(_parser(f'[{section}]\n'
                                               'driver = shellcmd\n'))


def test_usbf_console_port_follows_order():
    parser = configparser.ConfigParser()
    parser.read_string('[console]\ndriver = usbf\n'
                       '[console.debug]\ndriver = usbf\n')
    agent = Agent()
    manager = SubsystemManager(agent)
    manager.load(parser)
    assert manager.consoles['primary'].port == '/dev/ttyGS0'
    assert manager.consoles['debug'].port == '/dev/ttyGS1'
    functions = agent.usb_gadget.functions
    assert functions['console:primary']['configured'] is True
    assert functions['console:debug']['configured'] is True
    assert not any(key.startswith('storage') for key in functions)


def test_serial_console_dropin_named_after_instance(tmp_path):
    parser = configparser.ConfigParser()
    parser.read_string('[console.debug]\ndriver = serial\n'
                       'port = /dev/ttyS1\n')
    manager = SubsystemManager(Agent())
    manager.load(parser)
    manager.consoles['debug'].configure_systemd(str(tmp_path))
    assert os.listdir(tmp_path) == ['auto-dep-console-debug.conf']


def test_manager_resolves_driver_config():
    calls = []

    def resolve(kind, name, cls, conf):
        calls.append((kind, name, cls.driver))
        return dict(conf, port='/dev/resolved')

    parser = configparser.ConfigParser()
    parser.read_string('[console.debug]\ndriver = serial\n')
    manager = SubsystemManager(Agent(), resolve=resolve)
    manager.load(parser)
    debug = manager.consoles['debug']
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
        ('data', 'storage.data'), ('primary', 'storage'),
        ('b-2_x', 'storage.b-2_x')]
    assert instance_section('storage', 'primary') == 'storage'
    assert instance_section('storage', 'data') == 'storage.data'
    assert instance_section('console', 'debug') == 'console.debug'


@pytest.mark.parametrize('section, match', [
    ('storage.primary', r'use \[storage\] for the default storage'),
    ('storage.storage', r'use \[storage\] for the default storage'),
    ('storage.a b', 'names may only use letters'),
    ('storage.', 'names may only use letters'),
])
def test_invalid_storage_sections(section, match):
    parser = _parser(f'[{section}]\ndriver = fake\n')
    with pytest.raises(RuntimeError, match=match):
        instance_sections(parser, 'storage')
    with pytest.raises(RuntimeError, match=match):
        SubsystemManager(Agent()).load(parser)


def test_default_instance():
    assert default_instance('storage', []) is None
    assert default_instance('storage', ['data', 'primary']) == 'primary'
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
    manager = SubsystemManager(Agent(), resolve=resolve)
    manager.load(parser)
    assert list(manager.storages) == ['data', 'primary']
    data, default = manager.storages['data'], manager.storages['primary']
    assert (data.role, data.name) == ('storage', 'data')
    assert (default.role, default.name) == ('storage', 'primary')
    assert ('storage', 'data') in calls and ('storage', 'primary') in calls
    assert [name for name, _ in manager.items()] == \
        ['power.psu', 'storage.data', 'storage']
    # the default storage is the one configured in [storage]
    assert manager.get('storage') is default


def test_manager_without_default_storage(fake_storages):
    manager = SubsystemManager(Agent())
    manager.load(_parser('[storage.b]\ndriver = fake\n'
                         '[storage.a]\ndriver = fake\n'))
    assert manager.default_instance('storage') is None
    assert manager.get('storage') is None
    replacement = Recorder(Agent())
    manager.set('storage', replacement)
    assert manager.storages['primary'] is replacement
    assert manager.get('storage') is replacement
    assert manager.default_instance('storage') == 'primary'
    other = Recorder(Agent())
    manager.set('storage', other, 'a')
    assert manager.storages['a'] is other
    # replaced drivers come last
    assert list(manager.storages) == ['b', 'primary', 'a']


def test_manager_set_instance_of_plain_subsystem():
    with pytest.raises(ValueError, match='network has no instances'):
        SubsystemManager(Agent()).set('network', Recorder(Agent()), 'x')


def test_single_instance_storage_driver():
    parser = _parser('[storage]\ndriver = docker\n'
                     '[storage.data]\ndriver = docker\n')
    agent = Agent()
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
        SubsystemManager(Agent()).load(parser)


def test_single_instance_rejected_by_agent(make_server):
    with pytest.raises(RuntimeError, match="supports a single storage"):
        make_server('[storage]\ndriver = docker\n'
                    '[storage.data]\ndriver = docker\n')


def test_physical_machine_rejects_virtual_drivers(make_server):
    from mtda.machine.physical import PhysicalBackend

    class VirtualPower(Recorder):
        machine = 'qemu'
        driver = 'virtual'

    backend = PhysicalBackend(Agent())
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
    with pytest.raises(NotImplementedError):
        s.machine.backend.firmware()


def test_unknown_machine_type(make_server):
    with pytest.raises(ValueError, match="unknown machine type 'vax'"):
        make_server('[machine]\ntype = vax\n')


def test_machine_backend_wraps_drivers(make_server):
    s = make_server()
    events = []
    power = Recorder(s)
    power.activate = lambda: events.append('power on')
    power.deactivate = lambda: events.append('power off')
    s.machine.set('power', power, 'psu')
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
    agent = Agent()
    manager = SubsystemManager(agent)
    manager.load(parser)
    net = manager.get('network')
    assert net is not None
    assert net.driver == 'usbf'
    assert net.ipv4 == '192.168.10.1/24'
    assert net.dhcp is True
    assert net.gateway is False
    assert agent.usb_gadget.functions['network']['configured'] is True


def test_network_usbf_imports_without_distutils():
    # Verify that mtda.network.usbf does not require distutils
    code = ('import sys\n'
            'sys.modules["distutils"] = None\n'
            'sys.modules["distutils.util"] = None\n'
            'import mtda.network.usbf\n')
    subprocess.run([sys.executable, '-c', code], check=True, cwd=ROOT)


def test_manager_rejects_missing_driver():
    manager = SubsystemManager(Agent())
    with pytest.raises(RuntimeError, match=r'\[power\.psu\]: no driver '
                                           r'configured'):
        manager.load(_parser('[power.psu]\nfoo = bar\n'))
    with pytest.raises(RuntimeError, match=r'\[video\]: no driver configured'):
        manager.load(_parser('[video]\nport = 8080\n'))


def test_manager_rejects_unknown_driver():
    manager = SubsystemManager(Agent())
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
    manager = SubsystemManager(Agent())
    with pytest.raises(RuntimeError,
                       match=r"\[power\.psu\]: power driver 'broken' could "
                             r"not be loaded: No module named foo"):
        manager.load(_parser('[power.psu]\ndriver = broken\n'))


def test_manager_order_and_lifecycle():
    manager = SubsystemManager(Agent())
    video = Recorder(Agent())
    power = Recorder(Agent())
    manager.set('video', video)
    manager.set('power', power)
    assert list(manager) == [power, video]
    events = []
    power.activate = lambda: events.append('power on')
    video.activate = lambda: events.append('video on')
    power.deactivate = lambda: events.append('power off')
    video.deactivate = lambda: events.append('video off')
    manager.activate()
    manager.deactivate()
    assert events == ['power on', 'video on', 'video off', 'power off']
    manager.set('video', None)
    assert manager.get('video') is None


def test_manager_probe_failure():
    agent = Agent()
    manager = SubsystemManager(agent)
    manager.set('power', Recorder(agent, {'probe': 'no'}))
    assert manager.probe() is False
    assert agent.errors == ['probe of the power (None) failed!']


def test_create_driver_with_role_and_name():
    manager = SubsystemManager(Agent())
    section = _section('[console.debug]\ndriver = serial\n'
                       'port = /dev/ttyS1\n', 'console.debug')
    console = manager.create('console', section, 'console', 'debug')
    assert (console.role, console.name, console.port) == \
        ('console', 'debug', '/dev/ttyS1')


def test_server_exposes_drivers(make_server):
    s = make_server('[power.psu]\ndriver = shellcmd\n')
    psu = s.machine.instances('power')['psu']
    assert psu.driver == 'shellcmd'
    assert s.power_services['psu'].driver is psu
    assert not hasattr(s, 'power')
    assert s.machine.consoles == {}


def test_no_video_console_driver():
    manager = SubsystemManager(Agent())
    with pytest.raises(RuntimeError,
                       match=r"\[console\.video\]: unknown console driver "
                             r"'video'"):
        manager.load(_parser('[console.video]\ndriver = video\n'))
    assert list(manager) == []


def test_server_start_fails_on_probe(make_server, capsys):
    s = make_server()
    s.machine.set('power', Recorder(s, {'probe': 'no'}), 'psu')
    assert s.start() is False
    assert 'probe of the power.psu' in capsys.readouterr().err


def test_subsystem_is_abstract():
    with pytest.raises(TypeError):
        Subsystem(Agent())


def test_shellcmd_logs_errors_on_failure(make_server, capsys, monkeypatch):
    import subprocess
    s = make_server('[main]\ndebug = 1\n'
                    '[power.psu]\ndriver = shellcmd\n'
                    'on-cmd = /bin/true\n'
                    'off-cmd = /bin/true\n'
                    'check-on = /bin/true\n')
    power = s.machine.instances('power')['psu']

    def fail_proc(cmd, shell=True, capture_output=True):
        return subprocess.CompletedProcess(cmd, 2, stdout=b'', stderr=b'device failure')

    monkeypatch.setattr(subprocess, 'run', fail_proc)

    assert power.on() is False
    assert 'power.shellcmd.on() failed (2): device failure' in capsys.readouterr().err

    assert power.off() is False
    assert 'power.shellcmd.off() failed (2): device failure' in capsys.readouterr().err

    assert power.status() == power.POWER_UNSURE
    assert 'power.shellcmd.status() failed (2): device failure' in capsys.readouterr().err
