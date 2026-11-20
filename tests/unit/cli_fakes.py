# ---------------------------------------------------------------------------
# Fakes for the unit tests of mtda-cli
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

from click.testing import CliRunner
import click

from mtda.cli import cli
from mtda.cli.context import Context


def commands(group=cli, path=()):
    """(path, command) of the commands (not the groups) of mtda-cli."""
    for name, command in sorted(group.commands.items()):
        if isinstance(command, click.Group):
            yield from commands(command, path + (name,))
        else:
            yield path + (name,), command


# arguments of the commands run with a FakeClient
ARGUMENTS = {
    ('agent', 'config'): [],
    ('agent', 'discover'): ['-t', '0'],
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


class FakeClient:
    """Records the calls made by the commands: results maps the methods to
    their results (an exception to raise, a callable to call)."""

    def __init__(self, **results):
        self.calls = []
        self.results = results

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)

        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            result = self.results.get(name)
            if callable(result):
                result = result(*args, **kwargs)
            elif isinstance(result, Exception):
                raise result
            return result
        return call


def runner():
    """CliRunner keeping stdout and stderr apart (click 8.1 and 8.2+)."""
    try:
        return CliRunner(mix_stderr=False)
    except TypeError:
        return CliRunner()


def invoke(argv, client=None, remote='agent'):
    """Run mtda-cli with the argv arguments: the commands use client (and
    connect to remote) unless None. Returns the click Result (exit_code,
    stdout, stderr)."""
    obj = None
    if client is not None:
        obj = Context(remote=remote)
        obj.client = client
    return runner().invoke(cli, list(argv), obj=obj, prog_name='mtda-cli')
