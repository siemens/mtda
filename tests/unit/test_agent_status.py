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
import importlib.util
import os
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace

import pytest

import mtda.constants as CONSTS
from conftest import FakeStorage, attach_storage
from mtda.client import _GrpcImpl
from mtda.grpc import mtda_pb2
from mtda.state import LeaseInfo

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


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


# -- mtda-cli -----------------------------------------------------------------

@pytest.fixture(scope='module')
def mtda_cli():
    loader = SourceFileLoader('mtda_cli', os.path.join(ROOT, 'mtda-cli'))
    spec = importlib.util.spec_from_loader('mtda_cli', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakeClient:
    def __init__(self, components):
        self.components = components

    def target_status(self):
        return CONSTS.POWER.ON

    def agent_status(self):
        return self.components


COMPONENTS = [
    {'kind': 'power', 'name': 'psu', 'driver': 'shellcmd', 'state': 'ON'},
    {'kind': 'storage', 'name': 'data', 'driver': 'usbf', 'state': '???'},
    {'kind': 'network', 'name': None, 'driver': 'usbf', 'state': None},
]


def test_cli_target_status(mtda_cli, capsys):
    app = mtda_cli.Application()
    app.agent = FakeClient(COMPONENTS)
    assert app.target_status(SimpleNamespace(verbose=False)) == 0
    assert capsys.readouterr().out == 'ON\n'


def test_cli_target_status_verbose(mtda_cli, capsys):
    app = mtda_cli.Application()
    app.agent = FakeClient(COMPONENTS)
    assert app.target_status(SimpleNamespace(verbose=True)) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ['COMPONENT', 'DRIVER', 'STATE']
    assert lines[1].split() == ['power.psu', 'shellcmd', 'ON']
    assert lines[2].split() == ['storage.data', 'usbf', '???']
    assert lines[3].split() == ['network', 'usbf', '-']
    # columns are aligned
    assert lines[1].index('shellcmd') == lines[2].index('usbf')


def test_cli_parses_verbose(mtda_cli, monkeypatch):
    import sys
    app = mtda_cli.Application()
    calls = []
    monkeypatch.setattr(app, 'target_status',
                        lambda args: calls.append(args.verbose) or 0)
    monkeypatch.setattr(sys, 'argv', ['mtda-cli', '-r', '192.0.2.1',
                                      'target', 'status', '-v'])
    with pytest.raises(SystemExit) as e:
        app.main()
    assert e.value.code == 0
    assert calls == [True]
