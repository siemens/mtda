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

from cli_fakes import ARGUMENTS, FakeClient, commands, invoke
from mtda.cli import cli

# commands printing their result as JSON with --json
JSON_COMMANDS = {('agent', 'discover'), ('agent', 'status'),
                 ('console', 'list'), ('power', 'list'),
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


def run_json(argv, client):
    """JSON output of the command."""
    result = invoke(['--json'] + argv, client)
    assert result.exit_code == 0, result.stderr
    return json.loads(result.stdout)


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
    client = FakeClient(**{method: []})
    text = invoke(argv, client)
    assert text.exit_code == 0, text.stderr
    assert text.stdout == ''
    assert run_json(argv, client) == []


def test_console_list():
    client = FakeClient(console_list=[('serial', 'serial', True),
                                      ('monitor', '', False)])
    assert run_json(['console', 'list'], client) == [
        {'name': 'serial', 'driver': 'serial', 'default': True},
        {'name': 'monitor', 'driver': None, 'default': False}]


def test_power_list():
    client = FakeClient(power_list=[('psu1', 'gpio', True, 'ON'),
                                    ('relay', None, False, 'OFF')])
    assert run_json(['power', 'list'], client) == [
        {'name': 'psu1', 'driver': 'gpio', 'follow': True, 'status': 'ON'},
        {'name': 'relay', 'driver': None, 'follow': False, 'status': 'OFF'}]


def test_storage_list():
    status = {'default': 'HOST', 'data': 'TARGET', 'backup': 'HOST'}
    layout = {'default': PARTITIONED, 'backup': UNPARTITIONED}
    client = FakeClient(
        storage_list=lambda details=False: [
            ('default', 'qemu', True, True, True, False),
            ('data', 'qemu', False, False, True, False),
            ('backup', 'usbf', False, False, False, True),
            ('broken', 'usbf', False, False, False, False)],
        storage_status=lambda name: (status[name], False, 0),
        storage_layout=lambda name: layout[name])
    assert run_json(['storage', 'list'], client) == [
        {'name': 'default', 'driver': 'qemu', 'default': True,
         'hotplug': True, 'follow': False, 'attached': 'host',
         'layout': PARTITIONED},
        {'name': 'data', 'driver': 'qemu', 'default': False,
         'hotplug': True, 'follow': False, 'attached': 'target',
         'layout': None},
        {'name': 'backup', 'driver': 'usbf', 'default': False,
         'hotplug': False, 'follow': True, 'attached': 'host',
         'layout': UNPARTITIONED},
        {'name': 'broken', 'driver': 'usbf', 'default': False,
         'hotplug': False, 'follow': False, 'attached': 'unknown',
         'layout': None}]
    assert ('storage_list', (), {'details': True}) in client.calls


@pytest.mark.parametrize('layout', [PARTITIONED, UNPARTITIONED])
def test_storage_info(layout):
    client = FakeClient(storage_layout=dict(layout, extra='ignored'))
    assert run_json(['storage', 'info', '-n', 'data'], client) == layout


def test_target_status():
    client = FakeClient(target_status='OFF',
                        target_owner=('alice@host', 120, 'debugging'))
    assert run_json(['target', 'status'], client) == {
        'status': 'OFF', 'locked': True, 'owner': 'alice@host',
        'remaining': 120, 'reason': 'debugging'}


def test_target_status_unlocked():
    client = FakeClient(target_status='ON', target_owner=None)
    assert run_json(['target', 'status'], client) == {
        'status': 'ON', 'locked': False, 'owner': None,
        'remaining': None, 'reason': None}


@pytest.mark.parametrize('owner,expected', [
    (('bob@pc', 300, 'flashing', False),
     {'locked': True, 'owner': 'bob@pc', 'remaining': 300,
      'reason': 'flashing', 'this_session': False}),
    (('me@host', 60, None, True),
     {'locked': True, 'owner': 'me@host', 'remaining': 60, 'reason': None,
      'this_session': True}),
    # held by the key of this client under the identity of its certificate
    (('cert:me', 60, None, True),
     {'locked': True, 'owner': 'cert:me', 'remaining': 60, 'reason': None,
      'this_session': True}),
    # same name, other key
    (('me@host', 60, None, False),
     {'locked': True, 'owner': 'me@host', 'remaining': 60, 'reason': None,
      'this_session': False}),
    (None,
     {'locked': False, 'owner': None, 'remaining': None, 'reason': None,
      'this_session': False})])
def test_target_locked(owner, expected):
    client = FakeClient(target_owner=owner, session_identity='me@host')
    assert run_json(['target', 'locked'], client) == expected


def test_target_uptime():
    client = FakeClient(target_uptime=2 * 86400 + 5.5)
    assert run_json(['target', 'uptime'], client) == {
        'uptime': 2 * 86400 + 5.5}


def test_agent_status():
    client = FakeClient(agent_status=[
        {'kind': 'power', 'name': 'psu', 'driver': 'shellcmd', 'state': 'ON'},
        {'kind': 'network', 'name': None, 'driver': 'usbf', 'state': None}])
    assert run_json(['agent', 'status'], client) == [
        {'component': 'power.psu', 'kind': 'power', 'name': 'psu',
         'driver': 'shellcmd', 'state': 'ON'},
        {'component': 'network', 'kind': 'network', 'name': None,
         'driver': 'usbf', 'state': None}]


def test_agent_status_system():
    info = {'hostname': 'mtda-home', 'machine_id': '3f2a9c',
            'os_release': {'NAME': 'Debian GNU/Linux', 'VERSION_ID': '13'},
            'kernel': '6.12.25-v8', 'arch': 'aarch64', 'version': '1.2.3',
            'uptime': None, 'agent_uptime': 321.5,
            'interfaces': [{'name': 'eth0', 'mac': 'dc:a6:32:01:02:03',
                            'addresses': ['192.168.1.10/24']},
                           {'name': 'usb0', 'mac': None, 'addresses': []}]}
    client = FakeClient(agent_system=info)
    assert run_json(['agent', 'status', '--system'], client) == info
    assert [call[0] for call in client.calls] == ['agent_system']
