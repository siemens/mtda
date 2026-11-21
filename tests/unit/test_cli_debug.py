# ---------------------------------------------------------------------------
# Unit tests for the debug messages of mtda-cli (--debug, $MTDA_DEBUG)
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
import logging
import os

import pytest

from cli_fakes import FakeClient, runner
from mtda.cli import background, cli, logs
from mtda.cli.context import Context


@pytest.fixture
def clients(monkeypatch):
    """Clients created by the commands, logging a message at the info and
    debug levels when created."""
    import mtda.client
    created = []

    class Client(FakeClient):
        def __init__(self, remote=None, **kwargs):
            super().__init__(target_status='OFF')
            log = logging.getLogger('mtda.client')
            log.info('client created')
            log.debug('client details')
            created.append(self)

        def remote(self):
            return 'localhost'

        def ssh_host(self):
            return None

    monkeypatch.setattr(mtda.client, 'Client', Client)
    return created


def run(argv):
    obj = Context()
    result = runner().invoke(cli, argv, obj=obj, prog_name='mtda-cli')
    return result, obj


@pytest.mark.parametrize('argv,env,level', [
    (['target', 'status'], None, 0),
    (['--debug', 'target', 'status'], None, 1),
    (['--debug=', 'target', 'status'], None, 1),
    (['--debug=2', 'target', 'status'], None, 2),
    (['--debug=0', 'target', 'status'], None, 0),
    (['target', 'status'], '2', 2),
    (['target', 'status'], '', 0),
    (['--debug=0', 'target', 'status'], '2', 0),
    (['--debug', 'target', 'status'], '2', 1),
])
def test_debug_level(clients, monkeypatch, argv, env, level):
    if env is not None:
        monkeypatch.setenv('MTDA_DEBUG', env)
    result, obj = run(argv)
    assert result.exit_code == 0, result.output
    assert obj.debug == level
    assert ('target_status', (), {}) in clients[0].calls
    assert logging.getLogger('mtda').level == logs.LEVELS[level]


@pytest.mark.parametrize('argv,env,source', [
    (['--debug=x', 'target', 'status'], None, '--debug'),
    (['--debug=3', 'target', 'status'], None, '--debug'),
    (['target', 'status'], 'yes', '$MTDA_DEBUG'),
])
def test_invalid_debug_level(clients, monkeypatch, argv, env, source):
    if env is not None:
        monkeypatch.setenv('MTDA_DEBUG', env)
    result, _ = run(argv)
    assert result.exit_code == 2
    assert f'for {source}' in result.stderr
    assert '--debug-level' not in result.stderr
    assert clients == []


@pytest.mark.parametrize('argv,shown,hidden', [
    (['target', 'status'], [], ['client created', 'client details']),
    (['--debug', 'target', 'status'], ['client created'], ['client details']),
    (['--debug=2', 'target', 'status'], ['client created', 'client details'],
     []),
])
def test_messages(clients, argv, shown, hidden):
    result, _ = run(argv)
    assert result.exit_code == 0, result.output
    for message in shown:
        assert f'mtda-cli: {message}\n' in result.stderr
    for message in hidden:
        assert message not in result.stderr
    assert 'mtda-cli:' not in result.stdout


def test_messages_on_terminal(monkeypatch, capsys):
    """Lines end with CR LF on a terminal (left in raw mode by the
    interactive console)."""
    class Terminal(io.StringIO):
        def isatty(self):
            return True

    terminal = Terminal()
    monkeypatch.setattr('sys.stderr', terminal)
    logs.setup(1)
    logging.getLogger('mtda.test').info('hello')
    assert terminal.getvalue() == 'mtda-cli: hello\r\n'


def test_warnings_shown_by_default(capsys):
    logs.setup(0)
    logging.getLogger('mtda.test').info('not shown')
    logging.getLogger('mtda.test').warning('shown')
    assert capsys.readouterr().err == 'mtda-cli: shown\n'


def test_setup_twice(capsys):
    logs.setup(1)
    logs.setup(1)
    logging.getLogger('mtda.test').info('once')
    assert capsys.readouterr().err == 'mtda-cli: once\n'


def test_run_detached_passes_debug(monkeypatch, tmp_path):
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
    ctx = Context(remote='localhost', debug=2)
    ctx.client = FakeClient(session='alice@laptop')
    background.run_detached(ctx, str(tmp_path / 'log'), 'failed',
                            timeout=5, task='storage.mount')
    assert specs[0]['debug'] == 2


def test_worker_debug_level(monkeypatch):
    from mtda.cli.commands import storage_local
    contexts = []

    def fake_mount(ctx, ready_fd=None, **params):
        contexts.append(ctx)
        background.report_ready(ready_fd, {})
        return 0

    monkeypatch.setattr(storage_local, 'run_mount', fake_mount)
    r, w = os.pipe()
    stdin = io.StringIO(json.dumps({
        'task': 'storage.mount', 'remote': 'localhost', 'debug': 2,
        'ready_fd': w}))
    assert background._run_worker(stdin=stdin) == 0
    os.close(r)
    assert contexts[0].debug == 2
    assert logging.getLogger('mtda').level == logging.DEBUG
