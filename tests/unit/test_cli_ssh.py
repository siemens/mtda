# ---------------------------------------------------------------------------
# Unit tests for the --ssh option of mtda-cli
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import io
import json
import os

import pytest

from cli_fakes import FakeClient, invoke, runner
from mtda.cli import background, cli
from mtda.cli.context import Context
from mtda.cli.errors import rewrite_optional_values


@pytest.fixture
def clients(monkeypatch):
    """Clients created by the commands: ssh is the argument they got, the
    SSH host of True being lab0 (as if read from the configuration)."""
    import mtda.client
    created = []

    class Client(FakeClient):
        def __init__(self, remote=None, ssh=None, **kwargs):
            super().__init__(target_status='OFF')
            self.ssh = ssh
            created.append(self)

        def remote(self):
            return 'localhost'

        def ssh_host(self):
            return 'lab0' if self.ssh is True else self.ssh

    monkeypatch.setattr(mtda.client, 'Client', Client)
    return created


def run(argv):
    obj = Context()
    result = runner().invoke(cli, argv, obj=obj, prog_name='mtda-cli')
    return result, obj


@pytest.mark.parametrize('argv,ssh,resolved', [
    (['--ssh', 'target', 'status'], True, 'lab0'),
    (['--ssh=user@lab1', 'target', 'status'], 'user@lab1', 'user@lab1'),
    (['--ssh=', 'target', 'status'], True, 'lab0'),
    (['-r', 'agent', '--ssh=lab1', 'target', 'status'], 'lab1', 'lab1'),
    (['target', 'status'], None, None),
])
def test_ssh_option(clients, argv, ssh, resolved):
    result, obj = run(argv)
    assert result.exit_code == 0, result.output
    assert [c.ssh for c in clients] == [ssh]
    assert ('target_status', (), {}) in clients[0].calls
    assert obj.ssh == resolved


def test_remote_rejects_option_as_host(clients):
    """-r without a HOST must not take the next option as the host."""
    result, obj = run(['-r', '--ssh=mtda-home', 'target', 'status'])
    assert result.exit_code == 2
    assert "'--ssh=mtda-home' looks like an option" in result.output
    assert clients == []


def test_ssh_flag_keeps_command(clients):
    """'target' after --ssh is the command, not the SSH host."""
    result, obj = run(['--ssh', 'target', 'on'])
    assert 'No such command' not in result.output
    assert clients[0].ssh is True
    assert 'target_on' in [name for name, _, _ in clients[0].calls]


@pytest.mark.parametrize('args,expected', [
    (['--ssh=lab1', 'x'], ['--ssh-host', 'lab1', 'x']),
    (['--ssh=', 'x'], ['--ssh', 'x']),
    (['--ssh', 'x'], ['--ssh', 'x']),
    # option values and arguments of the commands are left alone
    (['-r', '--ssh=lab1', 'x'], ['-r', '--ssh=lab1', 'x']),
    (['-c', 'cfg', '--ssh=lab1', 'console', 'send', '--ssh=lab2'],
     ['-c', 'cfg', '--ssh-host', 'lab1', 'console', 'send', '--ssh=lab2']),
    (['--json', '--', '--ssh=lab1'], ['--json', '--', '--ssh=lab1']),
    (['--debug=2', 'x'], ['--debug-level', '2', 'x']),
    (['--debug=', 'x'], ['--debug', 'x']),
    (['--debug', 'x'], ['--debug', 'x']),
    (['--ssh=lab1', '--debug=1', 'x', '--debug=2'],
     ['--ssh-host', 'lab1', '--debug-level', '1', 'x', '--debug=2']),
])
def test_rewrite_optional_values(args, expected):
    assert rewrite_optional_values(cli, args) == expected


def test_help_shows_ssh_value():
    result = runner().invoke(cli, ['--help'], prog_name='mtda-cli')
    assert result.exit_code == 0
    assert '--ssh[=HOST]' in result.stdout
    assert '--ssh-host' not in result.stdout
    assert '--debug[=LEVEL]' in result.stdout
    assert '--debug-level' not in result.stdout


def test_ssh_without_host_fails(write_config):
    cfg = write_config('[remote]\nhost = 192.0.2.1\n')
    result = invoke(['-c', cfg, '--ssh', 'target', 'status'])
    assert result.exit_code == 1
    assert 'no ssh host given' in result.stderr
    assert 'Traceback' not in result.output


def test_ssh_failure_reported(monkeypatch, write_config):
    import mtda.ssh

    class Tunnel:
        def __init__(self, host, *args, **kwargs):
            self.host = host

        def open(self):
            raise mtda.ssh.SshError(
                f'ssh tunnel to {self.host} failed (exit 255): ssh: Could '
                'not resolve hostname')

    monkeypatch.setattr(mtda.ssh, 'SshTunnel', Tunnel)
    cfg = write_config('')
    result = invoke(['-c', cfg, '--ssh=nope.invalid', 'target', 'status'])
    assert result.exit_code == 1
    assert 'ssh tunnel to nope.invalid failed (exit 255)' in result.stderr
    assert 'Could not resolve hostname' in result.stderr


def test_agent_id():
    ctx = Context(remote='localhost')
    ctx.client = FakeClient(agent_name='lab1')
    assert ctx.agent_id == 'localhost'
    assert ctx.client.calls == []
    ctx = Context(remote='localhost', ssh='lab1')
    ctx.client = FakeClient(agent_name='lab1')
    assert ctx.agent_id == 'lab1'


def test_run_detached_passes_ssh(monkeypatch, tmp_path):
    specs = []

    class Stdin(io.BytesIO):
        def close(self):
            specs.append(json.loads(self.getvalue()))
            super().close()

    class Popen:
        def __init__(self, cmd, stdin=None, **kwargs):
            self.stdin = Stdin()

        def kill(self):
            pass

    monkeypatch.setattr(background.subprocess, 'Popen', Popen)
    ctx = Context(remote='localhost', ssh='user@lab1')
    ctx.client = FakeClient(session='alice@laptop')
    result = background.run_detached(ctx, str(tmp_path / 'log'), 'failed',
                                     timeout=5, task='storage.mount')
    assert 'error' in result
    assert specs[0]['ssh'] == 'user@lab1'
    assert specs[0]['remote'] == 'localhost'


def test_worker_tunnels_again(monkeypatch):
    from mtda.cli.commands import storage_local
    contexts = []

    def fake_mount(ctx, ready_fd=None, **params):
        contexts.append(ctx)
        background.report_ready(ready_fd, {})
        return 0

    monkeypatch.setattr(storage_local, 'run_mount', fake_mount)
    r, w = os.pipe()
    stdin = io.StringIO(json.dumps({
        'task': 'storage.mount', 'remote': 'localhost', 'ssh': 'lab1',
        'ready_fd': w}))
    assert background._run_worker(stdin=stdin) == 0
    os.close(r)
    assert contexts[0].ssh == 'lab1'
    assert contexts[0].remote == 'localhost'
