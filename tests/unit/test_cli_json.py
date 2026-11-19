# ---------------------------------------------------------------------------
# Unit tests for the JSON output of mtda-cli (--json)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import json

import pytest

from cli_fakes import FakeClient, invoke
from mtda.cli import cli
from test_cli_structure import ARGUMENTS, commands

# commands printing their result as JSON with --json
JSON_COMMANDS = {('agent', 'status'), ('console', 'list'), ('power', 'list'),
                 ('storage', 'info'), ('storage', 'list'),
                 ('target', 'locked'), ('target', 'status'),
                 ('target', 'uptime')}

PARTITIONED = {
    'format': 'qcow2', 'size': 8 * 1024**3, 'table': 'gpt', 'fstype': None,
    'label': None, 'partitions': [
        {'number': 1, 'size': 256 * 1024**2, 'fstype': 'vfat',
         'label': 'BOOT'},
        {'number': 2, 'size': 1024**2, 'fstype': None, 'label': None}]}

UNPARTITIONED = {'format': 'raw', 'size': 1024**3, 'table': None,
                 'fstype': 'ext4', 'label': 'data', 'partitions': []}


def run(argv, client):
    """(text output, JSON output) of the command."""
    text = invoke(argv, client)
    assert text.exit_code == 0, text.stderr
    result = invoke(['--json'] + argv, client)
    assert result.exit_code == 0, result.stderr
    return text.stdout, json.loads(result.stdout)


def table(text):
    return [line.split() for line in text.splitlines()]


def test_json_commands():
    assert {path for path, command in commands()
            if command.json_output} == JSON_COMMANDS
    for path, command in commands():
        assert ('--json' in (command.epilog or '')) is (path in
                                                        JSON_COMMANDS)


@pytest.mark.parametrize('path', sorted(set(ARGUMENTS) - JSON_COMMANDS))
def test_json_rejected(path):
    """Commands without structured output (e.g. raw data such as console
    dump or video snapshot) reject --json before doing anything."""
    client = FakeClient()
    result = invoke(['--json'] + list(path) + ARGUMENTS[path], client)
    assert result.exit_code == 2
    assert 'does not support --json' in result.stderr
    assert result.stdout == ''
    assert client.calls == []


@pytest.mark.parametrize('argv', [[], ['console', 'interactive'],
                                  ['console', 'raw']])
def test_json_rejected_interactive(argv):
    client = FakeClient()
    result = invoke(['--json'] + argv, client)
    assert result.exit_code == 2
    assert client.calls == []


def test_json_option_is_global():
    assert '--json' in [opt for p in cli.params for opt in p.opts]
    assert invoke(['console', 'list', '--json'], FakeClient()).exit_code == 2


def test_json_errors_on_stderr():
    client = FakeClient(storage_layout=RuntimeError('not attached'))
    result = invoke(['--json', 'storage', 'info'], client)
    assert result.exit_code == 1
    assert result.stdout == ''
    assert result.stderr == 'not attached\n'


@pytest.mark.parametrize('argv,method', [(['console', 'list'], 'console_list'),
                                         (['power', 'list'], 'power_list'),
                                         (['storage', 'list'], 'storage_list'),
                                         (['agent', 'status'], 'agent_status')])
def test_json_empty_list(argv, method):
    text, data = run(argv, FakeClient(**{method: []}))
    assert text == ''
    assert data == []


def test_console_list():
    client = FakeClient(console_list=[('serial', 'serial', True),
                                      ('monitor', '', False)])
    text, data = run(['console', 'list'], client)
    assert data == [
        {'name': 'serial', 'driver': 'serial', 'default': True},
        {'name': 'monitor', 'driver': None, 'default': False}]
    assert table(text) == [['NAME', 'DRIVER'], ['*', 'serial', 'serial'],
                           ['monitor', '-']]


def test_power_list():
    client = FakeClient(power_list=[('psu1', 'gpio', True, 'ON'),
                                    ('relay', None, False, 'OFF')])
    text, data = run(['power', 'list'], client)
    assert data == [
        {'name': 'psu1', 'driver': 'gpio', 'follow': True, 'status': 'ON'},
        {'name': 'relay', 'driver': None, 'follow': False, 'status': 'OFF'}]
    assert table(text) == [['NAME', 'DRIVER', 'FOLLOW', 'STATUS'],
                           ['psu1', 'gpio', 'yes', 'ON'],
                           ['relay', '-', 'no', 'OFF']]


def test_storage_list():
    status = {'primary': 'HOST', 'data': 'TARGET', 'backup': 'HOST'}
    layout = {'primary': PARTITIONED, 'backup': UNPARTITIONED}
    client = FakeClient(
        storage_list=[('primary', 'qemu', True), ('data', 'qemu', False),
                      ('backup', 'usbf', False), ('broken', 'usbf', False)],
        storage_status=lambda name: (status[name], False, 0),
        storage_layout=lambda name: layout[name])
    text, data = run(['storage', 'list'], client)
    assert data == [
        {'name': 'primary', 'driver': 'qemu', 'default': True,
         'attached': 'host', 'layout': PARTITIONED},
        {'name': 'data', 'driver': 'qemu', 'default': False,
         'attached': 'target', 'layout': None},
        {'name': 'backup', 'driver': 'usbf', 'default': False,
         'attached': 'host', 'layout': UNPARTITIONED},
        {'name': 'broken', 'driver': 'usbf', 'default': False,
         'attached': 'unknown', 'layout': None}]
    assert table(text) == [
        ['NAME', 'DRIVER', 'ATTACHED', 'SIZE', 'PARTITIONS'],
        ['*', 'primary', 'qemu', 'host', '8.00', 'GiB', '2', '(p1:', '256',
         'MiB,', 'p2:', '1', 'MiB)'],
        ['data', 'qemu', 'target', '-', '-'],
        ['backup', 'usbf', 'host', '1.00', 'GiB', 'none', '(ext4', '(data))'],
        ['broken', 'usbf', 'unknown', '-', '-']]


@pytest.mark.parametrize('layout,lines', [
    (PARTITIONED, [['Format', ':', 'qcow2'], ['Size', ':', '8.00', 'GiB'],
                   ['Partitions', ':', 'gpt'],
                   ['p1', '256', 'MiB', 'vfat', 'BOOT'],
                   ['p2', '1', 'MiB', '-']]),
    (UNPARTITIONED, [['Format', ':', 'raw'], ['Size', ':', '1.00', 'GiB'],
                     ['File', 'system:', 'ext4', '(data)']])])
def test_storage_info(layout, lines):
    client = FakeClient(storage_layout=dict(layout, extra='ignored'))
    text, data = run(['storage', 'info', '-n', 'data'], client)
    assert data == layout
    assert table(text) == lines


def test_target_status():
    client = FakeClient(target_status='OFF',
                        target_owner=('alice@host', 120, 'debugging'))
    text, data = run(['target', 'status'], client)
    assert data == {'status': 'OFF', 'locked': True, 'owner': 'alice@host',
                    'remaining': 120, 'reason': 'debugging'}
    assert text == 'OFF (locked by alice@host, 120s remaining, reason: ' \
                   'debugging)\n'


def test_target_status_unlocked():
    client = FakeClient(target_status='ON', target_owner=None)
    text, data = run(['target', 'status'], client)
    assert data == {'status': 'ON', 'locked': False, 'owner': None,
                    'remaining': None, 'reason': None}
    assert text == 'ON\n'


@pytest.mark.parametrize('owner,identity,expected,line', [
    (('bob@pc', 300, 'flashing'), 'me@host',
     {'locked': True, 'owner': 'bob@pc', 'remaining': 300,
      'reason': 'flashing', 'this_session': False},
     'locked by bob@pc (300s remaining, reason: flashing)'),
    (('me@host', 60, None), 'me@host',
     {'locked': True, 'owner': 'me@host', 'remaining': 60, 'reason': None,
      'this_session': True},
     'locked by this session (me@host, 60s remaining)'),
    (None, 'me@host',
     {'locked': False, 'owner': None, 'remaining': None, 'reason': None,
      'this_session': False},
     'unlocked')])
def test_target_locked(owner, identity, expected, line):
    client = FakeClient(target_owner=owner, session_identity=identity)
    text, data = run(['target', 'locked'], client)
    assert data == expected
    assert text == f'{line}\n'


def test_target_uptime():
    client = FakeClient(target_uptime=2 * 86400 + 5.5)
    text, data = run(['target', 'uptime'], client)
    assert data == {'uptime': 2 * 86400 + 5.5}
    assert text == '2 days 5 seconds\n'


def test_agent_status():
    client = FakeClient(agent_status=[
        {'kind': 'power', 'name': 'psu', 'driver': 'shellcmd', 'state': 'ON'},
        {'kind': 'network', 'name': None, 'driver': 'usbf', 'state': None}])
    text, data = run(['agent', 'status'], client)
    assert data == [
        {'component': 'power.psu', 'kind': 'power', 'name': 'psu',
         'driver': 'shellcmd', 'state': 'ON'},
        {'component': 'network', 'kind': 'network', 'name': None,
         'driver': 'usbf', 'state': None}]
    assert table(text) == [['COMPONENT', 'DRIVER', 'STATE'],
                           ['power.psu', 'shellcmd', 'ON'],
                           ['network', 'usbf', '-']]
