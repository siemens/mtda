# ---------------------------------------------------------------------------
# Unit tests for the structure of the commands of mtda-cli
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import click
import pytest

from cli_fakes import ARGUMENTS, FakeClient, commands, invoke
from mtda.cli import cli


def options(command):
    return [p for p in command.params if isinstance(p, click.Option)]


def opts(command):
    return {opt for p in options(command) for opt in p.opts + p.secondary_opts}


LAYOUT = {'format': 'raw', 'size': 1024, 'table': None, 'fstype': None,
          'label': None, 'partitions': []}

# commands running until they are interrupted (see test_cli_console.py)
INTERACTIVE = {('console', 'interactive'), ('console', 'raw')}


def test_all_commands_known():
    assert {path for path, _ in commands()} == set(ARGUMENTS) | INTERACTIVE


@pytest.fixture
def client(monkeypatch, tmp_path):
    import shutil
    import mtda.discovery
    import mtda.tunnel
    from mtda.cli import background
    from mtda.cli.commands import target
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mtda.discovery.Watcher, 'discover',
                        lambda self, timeout: [])
    monkeypatch.setattr(target.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(shutil, 'which', lambda cmd: cmd)
    monkeypatch.setattr(mtda.tunnel.LocalMount, 'check_requirements',
                        lambda: None)
    # the storage is mounted / connected locally (storage disconnect only
    # acts on local connections)
    monkeypatch.setattr(mtda.tunnel.LocalMount, 'load',
                        lambda agent, storage: {})
    monkeypatch.setattr(mtda.tunnel.LocalMount, 'unmount',
                        lambda agent, storage, force=False: True)
    monkeypatch.setattr(mtda.tunnel.LocalVideoProxy, 'stop_proxy',
                        lambda agent: True)
    monkeypatch.setattr(background, 'run_detached',
                        lambda *args, **kwargs:
                        {'device': '/dev/nbd0', 'mountpoints': [],
                         'address': '127.0.0.1:5900'})
    return FakeClient(
        agent_status=[], config_get={'source': 'defaults', 'files': [],
                                     'content': ''},
        console_list=[('serial', 'serial', True)], console_lines=0,
        console_wait=True, power_list=[], power_on=True, power_off=True,
        power_status='ON', storage_copy=(':b/a', 1), storage_layout=LAYOUT,
        storage_list=[], storage_name='storage', storage_unmount=True,
        storage_status=('HOST', False, 0), target_firmware='efi',
        target_lock=True, target_off=True, target_on=True,
        target_status='ON', target_unlock=True, target_uptime=0,
        video_format='MJPG', video_snapshot=(b'jpeg', 'image/jpeg'),
        video_viewer='vncviewer')


@pytest.mark.parametrize('path', sorted(ARGUMENTS))
def test_commands_return_status(client, path):
    """Commands return their exit status (0 or 1) and handle failures."""
    result = invoke(list(path) + ARGUMENTS[path], client)
    assert result.exception is None or isinstance(result.exception,
                                                  SystemExit)
    assert result.exit_code in (0, 1)
    assert 'internal error' not in result.stderr
    # toggles fail with a client whose status does not change
    if path[-1] != 'toggle':
        assert result.exit_code == 0, result.stderr


@pytest.mark.parametrize('path,command', [
    (path, command) for path, command in commands()
    if path[0] in ('console', 'power', 'storage') and path[-1] != 'list'])
def test_instance_option(path, command):
    """-n/--name selects the console, power outlet or storage after the
    verb."""
    option = next(p for p in options(command) if p.name == 'name')
    assert option.opts == ['-n', '--name']
    assert option.required is (path[0] == 'power')


def test_groups_take_no_options():
    for group in cli.commands.values():
        if isinstance(group, click.Group):
            assert opts(group) <= {'-h', '--help'}


@pytest.mark.parametrize('option', ['--remote', '-r', '-k', '--key', '-c',
                                    '--config', '-V', '--version', '--json',
                                    '--ssh', '--debug'])
def test_global_options(option):
    """Global options are not used with another meaning by commands (except
    -r/--reason of target lock and -c/--condense of console dump/flush)."""
    assert option in opts(cli)
    allowed = {'-r': {('target', 'lock')},
               '-c': {('console', 'dump'), ('console', 'flush')}}
    used = {path for path, command in commands() if option in opts(command)}
    assert used == allowed.get(option, set())


def test_no_v_option():
    for opt in ('-v', '--verbose'):
        assert all(opt not in opts(command) for _, command in commands())
        assert opt not in opts(cli)


def test_background_options():
    expected = {('storage', 'mount'), ('storage', 'connect'),
                ('video', 'view'), ('video', 'proxy')}
    assert {path for path, command in commands()
            if '--foreground' in opts(command)} == expected
    assert not any('--ready-fd' in opts(command)
                   for _, command in commands())


def test_groups_require_verb(client):
    for name, group in cli.commands.items():
        if isinstance(group, click.Group):
            result = invoke([name], client)
            assert 'Commands:' in result.output
    assert client.calls == []


@pytest.mark.parametrize('argv', [
    ['getenv', 'X'],
    ['setenv', 'X', 'Y'],
    ['keyboard', 'write', 'x'],
    ['mouse', 'move', '1', '2', '0'],
    ['firmware'],
    ['config'],
    ['agent', 'config', '--local'],
    ['agent', 'config', '--remote'],
    ['console', '-n', 'ssh', 'dump'],
    ['console', 'wait', 'login:', '30'],
    ['storage', '-n', 'data', 'info'],
    ['storage', 'mount', '--remote', 'x'],
    ['power', 'on'],
    ['power', 'on', 'psu2'],
    ['power', 'toggle'],
    ['target', 'on', '-n', 'psu'],
    ['target', 'list'],
    ['target', 'firmware', 'bios'],
    ['target', 'lock', '-k', 'key'],
    ['target', 'lock', '--show'],
    ['video', '--snapshot'],
    ['video', '--proxy'],
    ['video', '--stop'],
    ['video', 'snapshot', '--foreground'],
    ['video', 'stop'],
    ['video', 'proxy', '--start', '--stop'],
    ['video', 'proxy', '--stop', '--foreground'],
    ['video', 'proxy', '--stop', '--port', '5900'],
])
def test_rejected_cli_grammar(argv):
    client = FakeClient()
    assert invoke(argv, client).exit_code == 2
    assert client.calls == []
