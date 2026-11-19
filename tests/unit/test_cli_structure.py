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

from cli_fakes import FakeClient, invoke
from mtda.cli import cli


def commands(group=cli, path=()):
    """(path, command) of the commands (not the groups) of mtda-cli."""
    for name, command in sorted(group.commands.items()):
        if isinstance(command, click.Group):
            yield from commands(command, path + (name,))
        else:
            yield path + (name,), command


def options(command):
    return [p for p in command.params if isinstance(p, click.Option)]


def opts(command):
    return {opt for p in options(command) for opt in p.opts + p.secondary_opts}


LAYOUT = {'format': 'raw', 'size': 1024, 'table': None, 'fstype': None,
          'label': None, 'partitions': []}

# arguments of the commands run with a FakeClient
ARGUMENTS = {
    ('agent', 'config'): [],
    ('agent', 'status'): [],
    ('completion',): ['bash'],
    ('console', 'clear'): [],
    ('console', 'dump'): [],
    ('console', 'flush'): [],
    ('console', 'head'): [],
    ('console', 'lines'): [],
    ('console', 'list'): [],
    ('console', 'prompt'): [],
    ('console', 'run'): ['ls'],
    ('console', 'send'): ['x'],
    ('console', 'tail'): [],
    ('console', 'wait'): ['login:'],
    ('env', 'get'): ['X'],
    ('env', 'set'): ['X', 'Y'],
    ('input', 'key'): ['x'],
    ('input', 'mouse'): ['1', '2', '0'],
    ('power', 'list'): [],
    ('power', 'off'): ['-n', 'psu'],
    ('power', 'on'): ['-n', 'psu'],
    ('power', 'status'): ['-n', 'psu'],
    ('power', 'toggle'): ['-n', 'psu'],
    ('storage', 'commit'): [],
    ('storage', 'connect'): [],
    ('storage', 'copy'): ['a', ':b'],
    ('storage', 'disconnect'): [],
    ('storage', 'host'): [],
    ('storage', 'info'): [],
    ('storage', 'list'): [],
    ('storage', 'mount'): [],
    ('storage', 'rollback'): [],
    ('storage', 'target'): [],
    ('storage', 'umount'): [],
    ('storage', 'write'): ['image.wic'],
    ('target', 'firmware'): [],
    ('target', 'lock'): [],
    ('target', 'locked'): [],
    ('target', 'off'): [],
    ('target', 'on'): [],
    ('target', 'reset'): [],
    ('target', 'status'): [],
    ('target', 'toggle'): [],
    ('target', 'unlock'): [],
    ('target', 'uptime'): [],
    ('video', 'proxy'): ['--start'],
    ('video', 'snapshot'): ['-o', 'frame.jpg'],
    ('video', 'view'): [],
}

# commands running until they are interrupted (see test_cli_console.py)
INTERACTIVE = {('console', 'interactive'), ('console', 'raw')}


def test_all_commands_known():
    assert {path for path, _ in commands()} == set(ARGUMENTS) | INTERACTIVE


@pytest.fixture
def client(monkeypatch, tmp_path):
    import shutil
    import mtda.tunnel
    from mtda.cli import background
    from mtda.cli.commands import target
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(target.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(shutil, 'which', lambda cmd: cmd)
    monkeypatch.setattr(mtda.tunnel.LocalMount, 'check_requirements',
                        lambda: None)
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
        storage_list=[], storage_name='storage', storage_release=True,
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
                                    '--config', '-V', '--version', '--json'])
def test_global_options(option):
    """Global options are not used with another meaning by commands (except
    -r/--reason of target lock and -c/--condense of console dump/flush)."""
    assert option in opts(cli)
    allowed = {'-r': {('target', 'lock')},
               '-c': {('console', 'dump'), ('console', 'flush')}}
    used = {path for path, command in commands() if option in opts(command)}
    assert used == allowed.get(option, set())


def test_no_v_option():
    assert all('-v' not in opts(command) for _, command in commands())
    assert '-v' not in opts(cli)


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
