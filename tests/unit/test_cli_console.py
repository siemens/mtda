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


def test_console_name_after_verb(client):
    assert invoke(['console', '-n', 'ssh', 'dump'], client).exit_code == 2
    assert client.calls == []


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
    assert client.calls == [('console_wait', ('login:', timeout),
                             {'name': None})]


def test_console_wait_positional_timeout(client):
    assert invoke(['console', 'wait', 'login:', '30'], client).exit_code == 2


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


def test_interactive_menu_keys(client):
    console = interactive.InteractiveConsole(client, 'agent')
    console.consoles, console.active = ['serial', 'ssh'], 'serial'
    client.results.update(target_lock=True, target_unlock=True)
    console.menu_key(b'a')
    console.menu_key('r')
    console.menu_key(b'm')
    assert console.active == 'ssh'
    console.menu_key(b'm')
    assert console.active == 'serial'
    console.menu_key(b'q')
    assert console.exiting is True
    printed = [c[1][0] for c in client.calls if c[0] == 'console_print']
    assert printed == ['\r\n*** Target was acquired ***\r\n',
                       '\r\n*** Target was released ***\r\n']
    assert ('console_select', ('ssh',), {}) in client.calls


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


@pytest.mark.parametrize('argv', [['getenv', 'X'], ['setenv', 'X', 'Y'],
                                  ['keyboard', 'write', 'x'],
                                  ['mouse', 'move', '1', '2', '0'],
                                  ['firmware'], ['config']])
def test_removed_commands(client, argv):
    assert invoke(argv, client).exit_code == 2
    assert client.calls == []


def test_input(client):
    assert invoke(['input', 'key', 'hello'], client).exit_code == 0
    assert invoke(['input', 'mouse', '50', '25.5', '1'], client).exit_code \
        == 0
    assert client.calls == [('keyboard_write', ('hello',), {}),
                            ('mouse_move', (50.0, 25.5, 1), {})]
    client.results['keyboard_write'] = RuntimeError('no keyboard')
    result = invoke(['input', 'key', 'x'], client)
    assert (result.exit_code, result.stderr) == (1, 'no keyboard\n')
