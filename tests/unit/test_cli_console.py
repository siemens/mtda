# ---------------------------------------------------------------------------
# Unit tests for the console, env and input commands of mtda-cli
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import pytest

from cli_fakes import FakeClient, invoke
from mtda.cli.commands import interactive
from mtda.cli.commands.console import select_console

CONSOLES = [('serial', 'serial', True), ('ssh', 'ssh', False)]


@pytest.fixture
def client():
    return FakeClient(console_list=CONSOLES)


def test_console_list(client):
    result = invoke(['console', 'list'], client)
    assert result.exit_code == 0
    assert result.stdout.splitlines() == ['  NAME    DRIVER',
                                          '* serial  serial',
                                          '  ssh     ssh']


@pytest.mark.parametrize('verb,method', [
    ('dump', 'console_dump'), ('flush', 'console_flush'),
    ('head', 'console_head'), ('tail', 'console_tail'),
])
def test_console_output(client, verb, method):
    client.results[method] = '\x1b[1mroot@target:~#\x1b[0m   ls\n'
    result = invoke(['console', verb, '-n', 'ssh'], client)
    assert result.exit_code == 0
    assert result.stdout == client.results[method]
    assert client.calls == [(method, (), {'name': 'ssh'})]


@pytest.mark.parametrize('verb', ['dump', 'flush'])
def test_console_condense(client, verb):
    client.results[f'console_{verb}'] = '\x1b[1mroot@target:~#\x1b[0m \t ls\n'
    result = invoke(['console', verb, '-c'], client)
    assert result.exit_code == 0
    assert result.stdout == 'root@target:~# ls\n'


def test_console_clear(client):
    result = invoke(['console', 'clear', '-n', 'ssh'], client)
    assert result.exit_code == 0
    assert client.calls == [('console_clear', (), {'name': 'ssh'})]
    client.results['console_clear'] = RuntimeError('no such console')
    result = invoke(['console', 'clear'], client)
    assert result.exit_code == 1
    assert result.stderr == 'no such console\n'


def test_console_lines(client):
    client.results['console_lines'] = 12
    result = invoke(['console', 'lines'], client)
    assert result.stdout == '12\n'


def test_console_prompt_run_send(client):
    client.results.update(console_prompt='# ', console_run='output\n')
    assert invoke(['console', 'prompt'], client).stdout == '# '
    assert invoke(['console', 'prompt', '$ '], client).exit_code == 0
    assert invoke(['console', 'run', 'ls -l'], client).stdout == 'output\n'
    assert invoke(['console', 'send', 'root\\n', '-n', 'ssh'],
                  client).exit_code == 0
    assert client.calls == [('console_prompt', (None,), {'name': None}),
                            ('console_prompt', ('$ ',), {'name': None}),
                            ('console_run', ('ls -l',), {'name': None}),
                            ('console_send', ('root\\n',), {'name': 'ssh'})]


@pytest.mark.parametrize('argv,timeout,received,code', [
    ([], None, True, 0),
    (['-t', '30'], 30, True, 0),
    (['--timeout', '5'], 5, False, 1),
])
def test_console_wait(client, argv, timeout, received, code):
    client.results['console_wait'] = received
    result = invoke(['console', 'wait', 'login:'] + argv, client)
    assert result.exit_code == code
    assert result.stderr == ('' if received else
                             "'login:' was not received on the console\n")
    assert client.calls == [('console_wait', ('login:', timeout),
                             {'name': None})]


@pytest.mark.parametrize('consoles,name,expected', [
    (CONSOLES, None, 'serial'),
    (CONSOLES, 'ssh', 'ssh'),
])
def test_select_console(consoles, name, expected):
    client = FakeClient(console_list=consoles)
    assert select_console(client, name) == (['serial', 'ssh'], expected)


@pytest.mark.parametrize('consoles,name,error', [
    ([], None, 'no console configured'),
    ([('a', 'x', False), ('b', 'x', False)], None,
     'no default console, select one of: a, b'),
    (CONSOLES, 'usb', "unknown console 'usb'"),
])
def test_select_console_errors(consoles, name, error):
    client = FakeClient(console_list=consoles)
    argv = ['console', 'raw'] + (['-n', name] if name else [])
    result = invoke(argv, client)
    assert result.exit_code == 1
    assert result.stderr == f'{error}\n'


def test_interactive_locked_by_other(client):
    client.results['target_owner'] = ('alice@pc2', 600, None, False)
    result = invoke(['console', 'interactive'], client)
    assert result.exit_code == 1
    assert result.stderr.startswith('the target is locked by alice@pc2 until ')
    assert result.stderr.endswith('; the owner must unlock it\n')
    assert [c[0] for c in client.calls] == ['target_owner']


@pytest.mark.parametrize('owner_info', [
    ('bennie@host', 600, None, True),
    (None, 0, None, False),
])
def test_interactive_lock_check_passes(owner_info):
    # no console configured: fails right after the lock check
    client = FakeClient(console_list=[], target_owner=owner_info)
    result = invoke(['console', 'interactive'], client)
    assert result.exit_code == 1
    assert result.stderr == 'no console configured\n'


def test_interactive_menu_keys(client):
    console = interactive.InteractiveConsole(client, 'agent')
    console.consoles, console.active = ['serial', 'ssh'], 'serial'
    client.results.update(target_lock=True, target_unlock=True)
    console.menu_key(b'l')
    console.menu_key('u')
    console.menu_key(b'm')
    assert console.active == 'ssh'
    console.menu_key(b'm')
    assert console.active == 'serial'
    console.menu_key(b'q')
    assert console.exiting is True
    printed = [c[1][0] for c in client.calls if c[0] == 'console_print']
    assert printed == ['\r\n*** Target was locked ***\r\n',
                       '\r\n*** Target was unlocked ***\r\n']
    assert ('console_select', ('ssh',), {}) in client.calls


def _printed(client):
    return [c[1][0] for c in client.calls if c[0] == 'console_print']


@pytest.mark.parametrize('owner,expected', [
    (None, 'the target is not locked'),
    ('alice@host', 'the target is locked by alice@host'),
])
def test_interactive_unlock_refused(client, owner, expected):
    console = interactive.InteractiveConsole(client, 'agent')
    console.active = 'serial'
    client.results.update(target_unlock=False, target_owner=owner)
    console.menu_key(b'u')
    assert _printed(client) == [f'\r\n*** {expected} ***\r\n']


def test_interactive_unlock_fails(client):
    console = interactive.InteractiveConsole(client, 'agent')
    console.active = 'serial'
    client.results.update(target_unlock=RuntimeError('agent unreachable'))
    console.menu_key(b'u')
    assert _printed(client) == ['\r\n*** agent unreachable ***\r\n']


def test_interactive_lock_forced(client):
    from mtda.access import TargetInUse
    console = interactive.InteractiveConsole(client, 'agent')
    console.active = 'serial'

    def target_lock(force=False):
        if not force:
            raise TargetInUse([('alice@pc2', 'active 40s ago')])
        return True
    client.results.update(target_lock=target_lock)
    console.menu_key(b'l')
    assert [c for c in client.calls if c[0] == 'target_lock'] == [
        ('target_lock', (), {}), ('target_lock', (), {'force': True})]
    assert _printed(client) == [
        '\r\n*** warning: target was in use by alice@pc2 (active 40s ago); '
        'their calls and streams were ended ***\r\n',
        '\r\n*** Target was locked ***\r\n']


@pytest.mark.parametrize('owner_info,expected', [
    (('alice@host', 600, None, False),
     'the target is already locked by alice@host until '),
    (('bennie@host', 600, None, True),
     'the target is already locked by this session (bennie@host) until '),
    ((None, 0, None, False), 'the target could not be locked'),
])
def test_interactive_lock_refused(client, owner_info, expected):
    console = interactive.InteractiveConsole(client, 'agent')
    console.active = 'serial'
    client.results.update(target_lock=False, target_owner=owner_info)
    console.menu_key(b'l')
    printed = _printed(client)
    assert len(printed) == 1
    assert printed[0].startswith(f'\r\n*** {expected}')


def _storage_console(client, storages, statuses=None):
    console = interactive.InteractiveConsole(client, 'agent')
    console.active = 'serial'
    statuses = iter(statuses or [('HOST', False, 0), ('TARGET', False, 0)])
    client.results.update(storage_list=storages,
                          storage_status=lambda *a, **kw: next(statuses))
    return console


@pytest.mark.parametrize('storages,name', [
    ([('data', 'usbf', True), ('foo', 'usbf', False)], 'data'),
    ([('foo', 'usbf', False)], 'foo'),
])
def test_interactive_storage_swap(client, storages, name):
    console = _storage_console(client, storages)
    console.menu_key(b's')
    assert ('storage_swap', (), {'name': name}) in client.calls
    assert 'console_getkey' not in [c[0] for c in client.calls]
    assert _printed(client) == [
        f'\r\n*** Storage {name} now connected to TARGET ***\r\n']


@pytest.mark.parametrize('key', [b'2', '2'])
def test_interactive_storage_swap_choose(client, key):
    console = _storage_console(client, [('foo', 'usbf', False),
                                        ('bar', 'usbf', False)])
    client.results.update(console_getkey=key)
    console.menu_key(b's')
    assert ('storage_swap', (), {'name': 'bar'}) in client.calls
    assert _printed(client) == [
        '\r\n*** Storage swap: 1) foo  2) bar  (other key: cancel) ***\r\n',
        '\r\n*** Storage bar now connected to TARGET ***\r\n']


@pytest.mark.parametrize('key', [b'3', b'0', b'\x1b', b'x'])
def test_interactive_storage_swap_cancel(client, key):
    console = _storage_console(client, [('foo', 'usbf', False),
                                        ('bar', 'usbf', False)])
    client.results.update(console_getkey=key)
    console.menu_key(b's')
    assert 'storage_swap' not in [c[0] for c in client.calls]
    assert console.exiting is False
    assert _printed(client)[-1] == '\r\n*** Storage swap cancelled ***\r\n'


@pytest.mark.parametrize('storages,error,message', [
    ([], None, 'no storage configured'),
    ([('foo', 'usbf', False)], RuntimeError('storage busy'), 'storage busy'),
])
def test_interactive_storage_swap_fails(client, storages, error, message):
    console = _storage_console(client, storages,
                               [('HOST', False, 0)] * 2)
    client.results.update(storage_swap=error)
    console.menu_key(b's')
    assert console.exiting is False
    assert _printed(client) == [f'\r\n*** {message} ***\r\n']


OUTLETS = [('default', 'anel', True, 'OFF'), ('hub', 'gpio', False, 'ON')]


def _power_console(client, outlets):
    console = interactive.InteractiveConsole(client, 'agent')
    console.active = 'serial'
    client.results.update(power_list=outlets, power_toggle='ON')
    return console


def test_interactive_power_toggle_single(client):
    console = _power_console(client, OUTLETS[:1])
    console.menu_key(b'o')
    assert ('power_toggle', ('default',), {}) in client.calls
    assert 'console_getkey' not in [c[0] for c in client.calls]
    assert _printed(client) == ['\r\n*** Power default now ON ***\r\n']


def test_interactive_power_toggle_choose(client):
    console = _power_console(client, OUTLETS)
    client.results.update(console_getkey=b'2', power_toggle='OFF')
    console.menu_key(b'o')
    assert ('power_toggle', ('hub',), {}) in client.calls
    assert _printed(client) == [
        '\r\n*** Power toggle: 1) default (OFF)  2) hub (ON)  '
        '(other key: cancel) ***\r\n',
        '\r\n*** Power hub now OFF ***\r\n']


def test_interactive_power_toggle_cancel(client):
    console = _power_console(client, OUTLETS)
    client.results.update(console_getkey=b'q')
    console.menu_key(b'o')
    assert 'power_toggle' not in [c[0] for c in client.calls]
    assert console.exiting is False
    assert _printed(client)[-1] == '\r\n*** Power toggle cancelled ***\r\n'


@pytest.mark.parametrize('outlets,error,message', [
    ([], None, 'no power outlet configured'),
    (OUTLETS[:1], RuntimeError('agent unreachable'), 'agent unreachable'),
])
def test_interactive_power_toggle_fails(client, outlets, error, message):
    console = _power_console(client, outlets)
    client.results.update(power_toggle=error)
    console.menu_key(b'o')
    assert console.exiting is False
    assert _printed(client) == [f'\r\n*** {message} ***\r\n']


def test_interactive_help(client):
    console = interactive.InteractiveConsole(client, 'agent')
    console.active = 'serial'
    console.menu_key(b'h')
    assert client.calls == [('console_print', (interactive.HELP,),
                             {'name': 'serial'})]


def test_interactive_is_default_command(client, monkeypatch):
    runs = []
    monkeypatch.setattr(interactive.InteractiveConsole, 'run',
                        lambda self, name: runs.append((self.agent, name)))
    result = invoke([], client)
    assert result.exit_code == 0
    assert runs == [('agent', None)]
    result = invoke(['console', 'interactive', '-n', 'ssh'], client)
    assert result.exit_code == 0
    assert runs[-1] == ('agent', 'ssh')


def test_interactive_stops_streaming_on_exit(client):
    # the stream is stopped before exiting (and closing the SSH tunnel)
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt
    client.results.update(target_owner=(None, 0, None, False),
                          console_getkey=b'x', console_send=interrupt)
    console = interactive.InteractiveConsole(client, 'agent')
    with pytest.raises(KeyboardInterrupt):
        console.run()
    names = [c[0] for c in client.calls]
    assert names[-1] == 'console_remote'
    assert client.calls[-1][1] == (None, None)


def test_target_info_remote_name(client, capsys):
    client.results.update(target_status='OFF', console_prefix_key='\x01',
                          power_list=[], storage_list=[],
                          storage_status=('HOST', False, 0),
                          agent_version='0.49')
    interactive.InteractiveConsole(client, 'localhost',
                                   'mtda-home').target_info()
    out = capsys.readouterr().out
    assert 'Remote         : mtda-home (0.49)' in out


def test_target_info_video_hint(client, capsys):
    client.results.update(target_status='OFF', console_prefix_key='\x01',
                          power_list=[], storage_list=[],
                          storage_status=('HOST', False, 0),
                          video_format='MJPG')
    interactive.InteractiveConsole(client, 'agent').target_info()
    out = capsys.readouterr().out
    assert "Video          : MJPG (see 'mtda-cli video view')\r\n" in out
    assert 'Prefix key:    : ctrl-a' in out


def test_env(client):
    client.results['env_get'] = 'value'
    result = invoke(['env', 'get', 'NAME'], client)
    assert (result.exit_code, result.stdout) == (0, 'value\n')
    client.results['env_get'] = None
    assert invoke(['env', 'get', 'NAME'], client).stdout == ''
    assert invoke(['env', 'set', 'NAME', 'v'], client).exit_code == 0
    assert invoke(['env', 'set', 'NAME'], client).exit_code == 0
    assert client.calls[-2:] == [('env_set', ('NAME', 'v'), {}),
                                 ('env_set', ('NAME', None), {})]


def test_input(client):
    assert invoke(['input', 'key', 'hello'], client).exit_code == 0
    assert invoke(['input', 'mouse', '50', '25.5', '1'], client).exit_code \
        == 0
    assert client.calls == [('keyboard_write', ('hello',), {}),
                            ('mouse_move', (50.0, 25.5, 1), {})]
    client.results['keyboard_write'] = RuntimeError('no keyboard')
    result = invoke(['input', 'key', 'x'], client)
    assert (result.exit_code, result.stderr) == (1, 'no keyboard\n')
