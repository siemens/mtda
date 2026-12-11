# ---------------------------------------------------------------------------
# Unit tests for the power and target commands of mtda-cli
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import time

import pytest

from cli_fakes import FakeClient, invoke
from mtda.cli.commands import interactive, target

NOW = 1700000000.0


@pytest.fixture
def client():
    return FakeClient()


@pytest.fixture
def frozen_time(monkeypatch):
    monkeypatch.setattr(target.time, 'time', lambda: NOW)


def until(remaining):
    return time.strftime('%Y-%m-%d %H:%M:%S',
                         time.localtime(NOW + remaining))


def test_power_on_off(client):
    client.results.update(power_on=True, power_off=False)
    assert invoke(['power', 'on', '-n', 'psu2'], client).exit_code == 0
    result = invoke(['power', 'off', '--name', 'psu'], client)
    assert result.exit_code == 1
    assert result.stderr == "failed to switch power outlet 'psu' off!\n"
    assert client.calls == [('power_on', ('psu2',), {}),
                            ('power_off', ('psu',), {})]


def test_power_toggle_failure_reported(client):
    client.results.update(power_status='OFF', power_toggle='???')
    result = invoke(['power', 'toggle', '-n', 'probe'], client)
    assert result.exit_code == 1
    assert result.stdout == 'OFF -> OFF\n'
    assert result.stderr == "failed to toggle power outlet 'probe'!\n"


def test_power_status_and_toggle(client):
    statuses = iter(['OFF', 'ON'])
    client.results.update(power_status=lambda name: next(statuses),
                          power_toggle='ON')
    result = invoke(['power', 'toggle', '-n', 'probe'], client)
    assert result.exit_code == 0
    assert result.stdout == 'OFF -> ON\n'
    client.results['power_status'] = 'ON'
    result = invoke(['power', 'status', '-n', 'probe'], client)
    assert result.exit_code == 0
    assert result.stdout == 'ON\n'


def test_power_list(client):
    client.results['power_list'] = [('psu1', 'gpio', True, 'ON'),
                                    ('probe', 'usbrelay', False, 'OFF'),
                                    ('relay', None, False, 'OFF')]
    result = invoke(['power', 'list'], client)
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert [line.split() for line in lines] == [
        ['NAME', 'DRIVER', 'FOLLOW', 'STATUS'],
        ['psu1', 'gpio', 'yes', 'ON'],
        ['probe', 'usbrelay', 'no', 'OFF'],
        ['relay', '-', 'no', 'OFF']]
    # columns are aligned
    assert lines[1].index('gpio') == lines[2].index('usbrelay')


def test_power_unknown_outlet_reported(client):
    client.results['power_on'] = RuntimeError("unknown power outlet 'x'")
    result = invoke(['power', 'on', '-n', 'x'], client)
    assert result.exit_code == 1
    assert result.stderr == "unknown power outlet 'x'\n"


def test_target_commands_take_no_outlet(client):
    client.results.update(target_on=True, target_off=True,
                          target_status='OFF')
    assert invoke(['target', 'on'], client).exit_code == 0
    assert invoke(['target', 'off'], client).exit_code == 0
    assert client.calls == [('target_on', (), {}),
                            ('target_off', (), {})]


def test_target_on_off_failure_reported(client):
    client.results.update(target_on=False, target_off=False)
    result = invoke(['target', 'on'], client)
    assert result.exit_code == 1
    assert result.stderr == 'failed to power on the target!\n'
    result = invoke(['target', 'off'], client)
    assert result.exit_code == 1
    assert result.stderr == 'failed to power off the target!\n'


def test_target_reset(client, monkeypatch):
    sleeps = []
    monkeypatch.setattr(target.time, 'sleep', sleeps.append)
    client.results.update(target_status='ON', target_off=True,
                          target_on=True)
    assert invoke(['target', 'reset'], client).exit_code == 0
    assert [c[0] for c in client.calls] == ['target_status', 'target_off',
                                            'target_on']
    assert sleeps == [5]
    client.results['target_off'] = False
    assert invoke(['target', 'reset'], client).exit_code == 1


def test_target_toggle(client):
    statuses = iter(['OFF', 'ON', 'ON', 'ON'])
    client.results['target_status'] = lambda: next(statuses)
    assert invoke(['target', 'toggle'], client).exit_code == 0
    result = invoke(['target', 'toggle'], client)
    assert result.exit_code == 1
    assert result.stderr == \
        'failed to toggle the target power (still ON)!\n'


def test_target_uptime(client):
    client.results['target_uptime'] = 2 * 86400 + 3 * 3600 + 5
    result = invoke(['target', 'uptime'], client)
    assert result.stdout == '2 days 3 hours 5 seconds\n'


@pytest.mark.parametrize('argv,mode', [([], None), (['efi'], 'efi'),
                                       (['legacy'], 'legacy')])
def test_target_firmware(client, argv, mode):
    client.results['target_firmware'] = 'efi'
    result = invoke(['target', 'firmware'] + argv, client)
    assert result.exit_code == 0
    assert result.stdout == 'efi\n'
    assert client.calls == [('target_firmware', (mode,), {})]


def test_outlet_info(client, capsys):
    client.results['power_list'] = [('psu1', 'gpio', True, 'ON')]
    interactive.InteractiveConsole(client, 'agent').outlet_info()
    assert capsys.readouterr().out == 'power.psu1     : ON\r\n'


def test_storage_info_labels(client, capsys):
    client.results['storage_list'] = [('default', 'usbf', False)]
    client.results['storage_status'] = ('HOST', False, 0)
    interactive.InteractiveConsole(client, 'agent').storage_info('')
    assert capsys.readouterr().out == ('storage.default: HOST  \r\n'
                                       '  writes       : 0 KiB (IDLE)\r\n')


def test_target_lock(client):
    client.results['target_lock'] = True
    result = invoke(['target', 'lock', '-d', '45', '-r', 'flashing'],
                    client)
    assert result.exit_code == 0
    assert client.calls == [('target_lock', (),
                             {'duration': 45, 'reason': 'flashing',
                              'force': False})]


def test_target_lock_force(client):
    client.results['target_lock'] = True
    for flag in ('-f', '--force'):
        client.calls.clear()
        assert invoke(['target', 'lock', flag], client).exit_code == 0
        assert client.calls == [('target_lock', (),
                                 {'duration': None, 'reason': None,
                                  'force': True})]


def test_target_lock_refused(client):
    """Refusals of the agent (anonymous session, target in use) are
    reported as errors."""
    import grpc

    class Refused(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.FAILED_PRECONDITION

        def details(self):
            return 'target in use by bob@pc2 (active 40s ago); force ' \
                   'the lock to take it over'

    client.results['target_lock'] = Refused()
    result = invoke(['target', 'lock'], client)
    assert result.exit_code == 1
    assert 'target in use by bob@pc2 (active 40s ago)' in result.stderr
    assert "mtda-cli target lock --force" in result.stderr


def test_target_lock_key_required(client):
    """The refusal of an anonymous session hints at how to set a key."""
    import grpc
    from mtda.access import KeyRequired

    class Refused(grpc.RpcError):
        def code(self):
            return grpc.StatusCode.PERMISSION_DENIED

        def details(self):
            return KeyRequired.MESSAGE

    client.results['target_lock'] = Refused()
    result = invoke(['target', 'lock'], client)
    assert result.exit_code == 1
    assert KeyRequired.MESSAGE in result.stderr
    assert '$MTDA_SESSION_KEY' in result.stderr


@pytest.mark.parametrize('argv', [['-d', '0'], ['-d', '241']])
def test_target_lock_invalid(client, argv):
    assert invoke(['target', 'lock'] + argv, client).exit_code == 2
    assert client.calls == []


def test_target_lock_key_is_global(monkeypatch):
    """The session key given before the command is used to lock the
    target."""
    import mtda.client
    keys = []

    class Client(FakeClient):
        def __init__(self, remote=None, config_files=None,
                     session_key=None, ssh=None):
            super().__init__(target_lock=True)
            keys.append(session_key)

        def remote(self):
            return 'agent'

    monkeypatch.setattr(mtda.client, 'Client', Client)
    result = invoke(['-k', 'mykey', 'target', 'lock'])
    assert result.exit_code == 0, result.stderr
    assert keys == ['mykey']


def test_target_lock_owned(client, frozen_time):
    # the agent tells whether the lock is held by the key of the client,
    # whatever the name of the owner (e.g. the identity of its certificate)
    client.results.update(target_lock=False, session_identity='me@host',
                          target_owner=('cert:me', 60, None, True))
    result = invoke(['target', 'lock'], client)
    assert result.exit_code == 0
    assert f'already locked by this session (cert:me) until {until(60)} ' \
           f'(1 minute remaining)' in result.stdout
    client.results['target_owner'] = ('me@host', 60, 'flashing', False)
    result = invoke(['target', 'lock'], client)
    assert result.exit_code == 1
    assert result.stderr == f'the target is already locked by me@host ' \
                            f'until {until(60)} (1 minute remaining, ' \
                            f'reason: flashing)\n'
    client.results['target_owner'] = ('bob@pc', 60, 'flashing')
    result = invoke(['target', 'lock'], client)
    assert result.exit_code == 1
    assert result.stderr == f'the target is already locked by bob@pc ' \
                            f'until {until(60)} (1 minute remaining, ' \
                            f'reason: flashing)\n'


def test_target_unlock(client):
    client.results.update(target_unlock=False, target_owner=None)
    result = invoke(['target', 'unlock'], client)
    assert result.exit_code == 1
    assert result.stderr == 'the target is not locked\n'
    client.results['target_unlock'] = True
    assert invoke(['target', 'unlock'], client).exit_code == 0


def test_target_status_output_with_reason(client, frozen_time):
    client.results['target_status'] = 'OFF'
    client.results['target_owner'] = ('alice@host', 120, 'kernel debugging')
    result = invoke(['target', 'status'], client)
    assert result.exit_code == 0
    assert result.stdout == f'OFF, locked by alice@host until {until(120)} ' \
                            f'(2 minutes remaining, reason: kernel ' \
                            f'debugging)\n'


def test_target_status_unlocked(client):
    client.results['target_status'] = 'ON'
    result = invoke(['target', 'status'], client)
    assert result.stdout == 'ON\n'


def test_target_locked_output_with_reason(client, frozen_time):
    client.results['target_owner'] = ('bob@laptop', 300, 'flashing image')
    client.results['session_identity'] = 'bennie@host'
    result = invoke(['target', 'locked'], client)
    assert result.exit_code == 0
    assert result.stdout == f'locked by bob@laptop until {until(300)} ' \
                            f'(5 minutes remaining, reason: flashing ' \
                            f'image)\n'
    # the minutes are rounded up
    client.results['target_owner'] = ('bennie@host', 1691, None, True)
    assert invoke(['target', 'locked'], client).stdout == \
        f'locked by this session (bennie@host) until {until(1691)} ' \
        f'(29 minutes remaining)\n'
    client.results['target_owner'] = None
    assert invoke(['target', 'locked'], client).stdout == 'unlocked\n'
