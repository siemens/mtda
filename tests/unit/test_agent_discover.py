# ---------------------------------------------------------------------------
# Unit tests for the discovery of agents on the network
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import json
import socket
from types import SimpleNamespace

import pytest

import mtda.constants as CONSTS
import mtda.discovery
from cli_fakes import invoke

TYPE = CONSTS.MDNS.TYPE


def service(address, port=5556):
    addresses = [socket.inet_aton(address)] if address else []
    return SimpleNamespace(addresses=addresses, port=port)


class FakeZeroconf:

    def __init__(self, interfaces=None):
        self.services = {}
        self.closed = False

    def get_service_info(self, type_, name):
        return self.services.get(name)

    def close(self):
        self.closed = True


@pytest.fixture
def network(monkeypatch):
    """Announcements (event, short name, info) the browser reports."""
    events = []
    zeroconfs = []

    def make_zeroconf(interfaces=None):
        zc = FakeZeroconf(interfaces)
        zeroconfs.append(zc)
        return zc

    class FakeBrowser:

        def __init__(self, zc, type_, handlers):
            self.cancelled = False
            for event, name, info in events:
                name = f'{name}.{type_}'
                zc.services[name] = info
                if event == 'ADD':
                    handlers.add_service(zc, type_, name)
                elif event == 'UPDATE':
                    handlers.update_service(zc, type_, name)
                else:
                    handlers.remove_service(zc, type_, name)

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(mtda.discovery.zeroconf, 'Zeroconf', make_zeroconf)
    monkeypatch.setattr(mtda.discovery.zeroconf, 'ServiceBrowser',
                        FakeBrowser)
    monkeypatch.setattr(mtda.discovery.time, 'sleep', lambda seconds: None)
    return SimpleNamespace(events=events, zeroconfs=zeroconfs)


def test_discover_sorted(network):
    network.events += [('ADD', 'rpi4', service('192.168.1.20')),
                       ('ADD', 'bbb', service('192.168.1.10', 5000))]
    watcher = mtda.discovery.Watcher(TYPE)
    assert watcher.discover(0) == [
        {'name': 'bbb', 'address': '192.168.1.10', 'port': 5000},
        {'name': 'rpi4', 'address': '192.168.1.20', 'port': 5556}]
    assert watcher.browser.cancelled
    assert network.zeroconfs[0].closed


def test_discover_update_and_remove(network):
    network.events += [('ADD', 'a', service('10.0.0.1')),
                       ('ADD', 'b', service('10.0.0.2')),
                       ('UPDATE', 'a', service('10.0.0.3')),
                       ('REMOVE', 'b', None)]
    assert mtda.discovery.Watcher(TYPE).discover(0) == [
        {'name': 'a', 'address': '10.0.0.3', 'port': 5556}]


def test_discover_unresolved(network):
    """Agents whose service could not be resolved are skipped, those
    without an IPv4 address are listed without address."""
    network.events += [('ADD', 'gone', None),
                       ('ADD', 'v6', service(None))]
    assert mtda.discovery.Watcher(TYPE).discover(0) == [
        {'name': 'v6', 'address': None, 'port': 5556}]


def test_cli_table(network):
    network.events += [('ADD', 'rpi4', service('192.168.1.20')),
                       ('ADD', 'qemu', service('192.168.1.140', 5000))]
    result = invoke(['agent', 'discover', '-t', '0'])
    assert result.exit_code == 0, result.stderr
    assert result.stdout.splitlines() == [
        'NAME  ADDRESS        PORT',
        'qemu  192.168.1.140  5000',
        'rpi4  192.168.1.20   5556']


def test_cli_json(network):
    network.events += [('ADD', 'rpi4', service('192.168.1.20'))]
    result = invoke(['--json', 'agent', 'discover', '-t', '0'])
    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == [
        {'name': 'rpi4', 'address': '192.168.1.20', 'port': 5556}]


def test_cli_none_found(network):
    result = invoke(['agent', 'discover', '-t', '0'])
    assert result.exit_code == 0
    assert result.stdout == ''
    assert result.stderr == 'no agent found\n'
    result = invoke(['--json', 'agent', 'discover', '-t', '0'])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == []
    assert result.stderr == ''


def test_cli_needs_no_agent(network, monkeypatch):
    """Discovering agents does not connect to one."""
    import mtda.client

    def fail(*args, **kwargs):
        raise AssertionError('client created')
    monkeypatch.setattr(mtda.client, 'Client', fail)
    assert invoke(['agent', 'discover', '-t', '0']).exit_code == 0


def test_cli_negative_timeout(network):
    assert invoke(['agent', 'discover', '-t', '-1']).exit_code == 2
