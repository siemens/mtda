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

import dataclasses
from types import SimpleNamespace

import pytest

import mtda.constants as CONSTS
from cli_fakes import FakeClient, invoke
from conftest import FakeStorage, attach_storage
from mtda.client import _GrpcImpl
from mtda.grpc import mtda_pb2
from mtda.state import LeaseInfo


@pytest.fixture
def server(running_server):
    s = running_server
    attach_storage(s, FakeStorage(s))
    attach_storage(s, FakeStorage(s), 'data')
    s.state.set_storage('primary', location=CONSTS.STORAGE.ON_HOST)
    s.state.set_storage('data', location=CONSTS.STORAGE.ON_TARGET)
    return s


def _components(server):
    return {(c['kind'], c['name']): c for c in server.agent_status()}


def test_drivers_listed(server):
    components = server.agent_status()
    assert [(c['kind'], c['name'], c['driver']) for c in components] == [
        ('console', 'primary', 'fake'), ('storage', 'primary', 'fake'),
        ('storage', 'data', 'fake'), ('keyboard', None, 'fake')]
    states = {(c['kind'], c['name']): c['state'] for c in components}
    assert states[('storage', 'primary')] == CONSTS.STORAGE.ON_HOST
    assert states[('storage', 'data')] == CONSTS.STORAGE.ON_TARGET
    assert states[('console', 'primary')] is None


def test_outlets_listed(make_server, fake_powers):
    s = make_server('[power.psu]\ndriver = fake\n'
                    '[power.probe]\ndriver = fake\nfollow = no\n'
                    'extern = yes\n')
    assert s.start() is True
    s.machine.instances('power')['probe'].state = CONSTS.POWER.ON
    s.machine.power.refresh()
    states = {(c['kind'], c['name'], c['driver']): c['state']
              for c in s.agent_status()}
    assert states == {('power', 'psu', 'fake'): CONSTS.POWER.OFF,
                      ('power', 'probe', 'fake'): CONSTS.POWER.ON}
    s.stop()


def test_storage_lease_in_state(server):
    def lease(value):
        def change(state):
            storages = dict(state.storages)
            storages['primary'] = dataclasses.replace(storages['primary'],
                                                      lease=value)
            return dataclasses.replace(state, storages=storages)
        server.state.update(change)

    lease(LeaseInfo(CONSTS.LEASE.MOUNT, 'alice'))
    state = _components(server)[('storage', 'primary')]['state']
    assert state == 'HOST (mounted by alice)'
    lease(None)


class FakeContext:
    def invocation_metadata(self):
        return ()

    def abort(self, code, details):
        raise RuntimeError(details)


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


# -- mtda-cli agent status ----------------------------------------------------

COMPONENTS = [
    {'kind': 'power', 'name': 'psu', 'driver': 'shellcmd', 'state': 'ON'},
    {'kind': 'storage', 'name': 'data', 'driver': 'usbf', 'state': '???'},
    {'kind': 'network', 'name': None, 'driver': 'usbf', 'state': None},
]


def test_cli_target_status():
    client = FakeClient(target_status=CONSTS.POWER.ON)
    result = invoke(['target', 'status'], client)
    assert result.exit_code == 0
    assert result.stdout == 'ON\n'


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
    ({'kind': 'console', 'name': CONSTS.DEFAULT_INSTANCE}, 'console'),
    ({'kind': 'storage', 'name': 'storage'}, 'storage'),
    ({'kind': 'storage', 'name': 'data'}, 'storage.data'),
])
def test_component_label(component, label):
    from mtda.cli.commands.agent import component_label
    assert component_label(component) == label


@pytest.mark.parametrize('argv', [['target', 'status', '-v'],
                                  ['target', 'status', '--verbose']])
def test_cli_no_verbose_status(argv):
    client = FakeClient()
    assert invoke(argv, client).exit_code == 2
    assert client.calls == []
