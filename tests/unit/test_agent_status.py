# ---------------------------------------------------------------------------
# Unit tests for the status of the components of the agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

from types import SimpleNamespace

import pytest

import mtda.constants as CONSTS
from cli_fakes import FakeClient, invoke
from conftest import FakeStorage, attach_storage
from mtda.client import _GrpcImpl
from mtda.grpc import mtda_pb2


@pytest.fixture
def server(running_server):
    s = running_server
    attach_storage(s, FakeStorage(s.driver_ctx))
    attach_storage(s, FakeStorage(s.driver_ctx), 'data')
    s.storage_services['default'].location = CONSTS.STORAGE.ON_HOST
    s.storage_services['data'].location = CONSTS.STORAGE.ON_TARGET
    return s


def _components(server):
    return {(c['kind'], c['name']): c for c in server.agent_status()}


def test_drivers_listed(server):
    components = server.agent_status()
    assert [(c['kind'], c['name'], c['driver']) for c in components] == [
        ('console', 'default', 'fake'), ('storage', 'default', 'fake'),
        ('storage', 'data', 'fake'), ('keyboard', None, 'fake')]
    states = {(c['kind'], c['name']): c['state'] for c in components}
    assert states[('storage', 'default')] == CONSTS.STORAGE.ON_HOST
    assert states[('storage', 'data')] == CONSTS.STORAGE.ON_TARGET
    assert states[('console', 'default')] is None


def test_outlets_listed(make_server, fake_powers):
    s = make_server('[power.psu]\ndriver = fake\n'
                    '[power.probe]\ndriver = fake\nfollow = no\n'
                    'extern = yes\n')
    assert s.start() is True
    s.power_services['probe'].driver.state = CONSTS.POWER.ON
    s.machine.power.refresh()
    states = {(c['kind'], c['name'], c['driver']): c['state']
              for c in s.agent_status()}
    assert states == {('power', 'psu', 'fake'): CONSTS.POWER.OFF,
                      ('power', 'probe', 'fake'): CONSTS.POWER.ON}
    s.stop()


def test_storage_location_in_state(server):
    def state():
        return _components(server)[('storage', 'default')]['state']

    assert state() == 'HOST'
    server.storage_services['default'].location = 'TARGET'
    assert state() == 'TARGET'


class FakeContext:
    def invocation_metadata(self):
        return ()

    def abort(self, code, details):
        raise RuntimeError(details)


def test_agent_system(server):
    info = server.agent_system()
    assert set(info) == {'hostname', 'machine_id', 'os_release', 'kernel',
                         'arch', 'version', 'uptime', 'agent_uptime',
                         'interfaces'}
    assert info['version'] == server.version
    # the configured name ([main] name = unit) does not change the host name
    assert server.name == 'unit'
    assert info['hostname'] == server.system_info.hostname


def test_agent_name_from_system_info(monkeypatch, make_server):
    import mtda.support.sysinfo
    monkeypatch.setattr(mtda.support.sysinfo.socket, 'gethostname',
                        lambda: 'lab-agent')
    s = make_server('')
    assert s.name == 'lab-agent'
    assert s.agent_system()['hostname'] == s.name


def test_servicer(server):
    from mtda.grpc.servicer import MtdaServicer
    r = MtdaServicer(server).AgentStatus(mtda_pb2.Empty(), FakeContext())
    data = next(c for c in r.components if c.name == 'data')
    assert (data.kind, data.driver, data.state) == ('storage', 'fake',
                                                    'TARGET')
    keyboard = next(c for c in r.components if c.kind == 'keyboard')
    assert (keyboard.name, keyboard.state) == ('', '')


def test_client():
    stub = SimpleNamespace(AgentStatus=lambda request, metadata, timeout:
                           mtda_pb2.AgentStatusResponse(components=[
                               mtda_pb2.ComponentStatus(
                                   kind='storage', name='data', driver='usbf',
                                   state='???'),
                               mtda_pb2.ComponentStatus(kind='keyboard',
                                                        driver='hid')]))
    assert _GrpcImpl(stub, 's', 1).agent_status() == [
        {'kind': 'storage', 'name': 'data', 'driver': 'usbf', 'state': '???'},
        {'kind': 'keyboard', 'name': None, 'driver': 'hid', 'state': None}]


SYSTEM = {
    'hostname': 'mtda-home',
    'machine_id': None,
    'os_release': {'NAME': 'Debian GNU/Linux', 'VERSION_ID': '13'},
    'kernel': '6.12.25-v8',
    'arch': 'aarch64',
    'version': '1.2.3',
    'uptime': None,
    'agent_uptime': 321.5,
    'interfaces': [
        {'name': 'eth0', 'mac': 'dc:a6:32:01:02:03',
         'addresses': ['192.168.1.10/24', '2001:db8::5/64']},
        {'name': 'usb0', 'mac': None, 'addresses': []},
    ],
}


def test_servicer_system(monkeypatch, server):
    from mtda.grpc.servicer import MtdaServicer
    monkeypatch.setattr(server.system_info, 'describe', lambda: SYSTEM)
    r = MtdaServicer(server).AgentSystem(mtda_pb2.Empty(), FakeContext())
    assert (r.hostname, r.machine_id, r.kernel, r.arch, r.version) == (
        'mtda-home', '', '6.12.25-v8', 'aarch64', '1.2.3')
    assert dict(r.os_release) == SYSTEM['os_release']
    assert (r.has_uptime, r.uptime, r.agent_uptime) == (False, 0.0, 321.5)
    assert [(i.name, i.mac, list(i.addresses)) for i in r.interfaces] == [
        ('eth0', 'dc:a6:32:01:02:03', ['192.168.1.10/24', '2001:db8::5/64']),
        ('usb0', '', [])]


def test_servicer_system_uptime(monkeypatch, server):
    from mtda.grpc.servicer import MtdaServicer
    monkeypatch.setattr(server.system_info, 'describe',
                        lambda: dict(SYSTEM, uptime=12.5))
    r = MtdaServicer(server).AgentSystem(mtda_pb2.Empty(), FakeContext())
    assert (r.has_uptime, r.uptime) == (True, 12.5)


def test_client_system():
    stub = SimpleNamespace(AgentSystem=lambda request, metadata, timeout:
                           mtda_pb2.SystemInfo(
                               hostname='mtda-home', kernel='6.12.25-v8',
                               os_release={'NAME': 'Debian GNU/Linux'},
                               agent_uptime=3.0,
                               interfaces=[mtda_pb2.NetworkInterface(
                                   name='usb0')]))
    assert _GrpcImpl(stub, 's', 1).agent_system() == {
        'hostname': 'mtda-home', 'machine_id': None,
        'os_release': {'NAME': 'Debian GNU/Linux'},
        'kernel': '6.12.25-v8', 'arch': None, 'version': None,
        'uptime': None, 'agent_uptime': 3.0,
        'interfaces': [{'name': 'usb0', 'mac': None, 'addresses': []}]}


@pytest.mark.parametrize('uptime', [None, 0.0, 12345.6])
def test_system_round_trip(monkeypatch, server, uptime):
    from mtda.grpc.servicer import MtdaServicer
    info = dict(SYSTEM, uptime=uptime)
    monkeypatch.setattr(server.system_info, 'describe', lambda: info)
    servicer = MtdaServicer(server)
    stub = SimpleNamespace(AgentSystem=lambda request, metadata, timeout:
                           servicer.AgentSystem(request, FakeContext()))
    assert _GrpcImpl(stub, 's', 1).agent_system() == info


# -- mtda-cli agent status ----------------------------------------------------

COMPONENTS = [
    {'kind': 'power', 'name': 'psu', 'driver': 'shellcmd', 'state': 'ON'},
    {'kind': 'storage', 'name': 'data', 'driver': 'usbf', 'state': '???'},
    {'kind': 'network', 'name': None, 'driver': 'usbf', 'state': None},
]


def test_cli_agent_status():
    result = invoke(['agent', 'status'], FakeClient(agent_status=COMPONENTS))
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[0].split() == ['COMPONENT', 'DRIVER', 'STATE']
    assert lines[1].split() == ['power.psu', 'shellcmd', 'ON']
    assert lines[2].split() == ['storage.data', 'usbf', '???']
    assert lines[3].split() == ['network', 'usbf', '-']
    # columns are aligned
    assert lines[1].index('shellcmd') == lines[2].index('usbf')


@pytest.mark.parametrize('component,label', [
    ({'kind': 'console', 'name': CONSTS.DEFAULT_INSTANCE}, 'console.default'),
    ({'kind': 'storage', 'name': 'storage'}, 'storage.default'),
    ({'kind': 'storage', 'name': 'data'}, 'storage.data'),
])
def test_component_label(component, label):
    from mtda.cli.commands.agent import component_label
    assert component_label(component) == label


# -- mtda-cli agent status --system -------------------------------------------

SYSTEM_FULL = {
    'hostname': 'mtda-home',
    'machine_id': '3f2a9c',
    'os_release': {'NAME': 'Debian GNU/Linux', 'VERSION_ID': '13',
                   'VERSION_CODENAME': 'trixie',
                   'DEBIAN_VERSION_FULL': '13.2', 'BUILD_ID': '20261120',
                   'VARIANT': 'mtda-image', 'VARIANT_VERSION': '1.2'},
    'kernel': '6.12.25-v8',
    'arch': 'aarch64',
    'version': '1.2.3',
    'uptime': 2 * 86400 + 3 * 3600 + 4 * 60 + 5.5,
    'agent_uptime': 3 * 3600 + 2 * 60 + 1.0,
    'interfaces': [
        {'name': 'eth0', 'mac': 'dc:a6:32:01:02:03',
         'addresses': ['192.168.1.10/24', '2001:db8::5/64']},
        {'name': 'wlan0', 'mac': None, 'addresses': ['10.0.0.2/8']},
        {'name': 'usb0', 'mac': '02:00:00:00:00:01', 'addresses': []},
    ],
}


def _fields(lines):
    """label -> value of the 'label : value' lines."""
    return {line.split(':', 1)[0].strip(): line.split(':', 1)[1].strip()
            for line in lines if not line.startswith(' ')}


@pytest.mark.parametrize('option', ['--system', '-s'])
def test_cli_agent_system(option):
    client = FakeClient(agent_system=SYSTEM_FULL)
    result = invoke(['agent', 'status', option], client)
    assert result.exit_code == 0, result.stderr
    lines = result.stdout.splitlines()
    assert _fields(lines) == {
        'hostname': 'mtda-home',
        'machine-id': '3f2a9c',
        'os': 'Debian GNU/Linux 13 (trixie) 13.2',
        'variant': 'mtda-image 1.2',
        'build': '20261120',
        'kernel': '6.12.25-v8 (aarch64)',
        'mtda': '1.2.3',
        'uptime': '2 days 3 hours 4 minutes 5 seconds',
        'agent uptime': '3 hours 2 minutes 1 seconds',
        'interfaces': 'eth0   dc:a6:32:01:02:03  '
                      '192.168.1.10/24, 2001:db8::5/64'}
    # labels and continuation lines are aligned to the value column
    column = lines[0].index('mtda-home')
    assert all(line.index(': ') + 2 == column
               for line in lines if not line.startswith(' '))
    rows = lines[-3:]
    assert rows[0].startswith('interfaces')
    assert [row[column:].split() for row in rows] == [
        ['eth0', 'dc:a6:32:01:02:03', '192.168.1.10/24,', '2001:db8::5/64'],
        ['wlan0', '-', '10.0.0.2/8'],
        ['usb0', '02:00:00:00:00:01', '-']]
    # name and MAC columns are aligned across the interfaces
    assert len({rows[0].index('dc:a6'), rows[1].index(' - ') + 1,
                rows[2].index('02:00')}) == 1
    assert len({rows[0].index('192.168'), rows[1].index('10.0'),
                len(rows[2]) - 1}) == 1
    # the drivers are not listed
    assert 'COMPONENT' not in result.stdout
    assert [call[0] for call in client.calls] == ['agent_system']


def test_cli_agent_system_missing_values():
    info = {'hostname': 'mtda-home', 'machine_id': None, 'os_release': {},
            'kernel': None, 'arch': None, 'version': None, 'uptime': None,
            'agent_uptime': 0.25, 'interfaces': []}
    result = invoke(['agent', 'status', '--system'],
                    FakeClient(agent_system=info))
    assert result.exit_code == 0, result.stderr
    assert _fields(result.stdout.splitlines()) == {
        'hostname': 'mtda-home', 'machine-id': '-', 'os': '-',
        'kernel': '-', 'mtda': '-', 'uptime': '-',
        'agent uptime': '0 seconds', 'interfaces': '-'}


def test_cli_agent_system_os_release():
    from mtda.cli.commands.agent import system_lines
    # DEBIAN_VERSION_FULL is only shown if it differs from VERSION_ID
    lines = system_lines(dict(SYSTEM, os_release={
        'NAME': 'Debian GNU/Linux', 'VERSION_ID': '13',
        'DEBIAN_VERSION_FULL': '13'}))
    assert _fields(lines)['os'] == 'Debian GNU/Linux 13'
    assert 'variant' not in _fields(lines)
    lines = system_lines(dict(SYSTEM, os_release={'VARIANT_VERSION': '2'}))
    assert _fields(lines)['os'] == '-'
    assert _fields(lines)['variant'] == '2'


def test_cli_agent_status_without_system():
    client = FakeClient(agent_status=COMPONENTS)
    assert invoke(['agent', 'status'], client).exit_code == 0
    assert [call[0] for call in client.calls] == ['agent_status']


# -- SYSTEM event -------------------------------------------------------------

def _system_events(monkeypatch, server, memory):
    events = []
    monkeypatch.setattr(server.system_info, 'memory', lambda: memory)
    monkeypatch.setattr(server, 'notify',
                        lambda what, info: events.append((what, info)))
    server._system_monitor()
    assert len(events) == 1
    assert events[0][0] == CONSTS.EVENTS.SYSTEM
    return events[0][1].split(' ')


def test_system_event_with_memory(monkeypatch, make_server):
    fields = _system_events(monkeypatch, make_server(), (1024, 4096))
    assert len(fields) == 3
    float(fields[0])
    assert fields[1:] == ['1024', '4096']


def test_system_event_without_memory(monkeypatch, make_server):
    fields = _system_events(monkeypatch, make_server(), None)
    assert len(fields) == 1
    float(fields[0])
