# ---------------------------------------------------------------------------
# Unit tests for the shell completion of mtda-cli
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os
import subprocess
import sys

import pytest
from click.shell_completion import ShellComplete

from cli_fakes import invoke
from mtda.cli import COMPLETE_VAR, PROG_NAME, cli

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


def complete(args, incomplete):
    completion = ShellComplete(cli, {}, PROG_NAME, COMPLETE_VAR)
    return [c.value for c in completion.get_completions(args, incomplete)]


def test_nouns():
    assert complete([], 'st') == ['storage']
    assert set(complete([], '')) >= {'agent', 'console', 'env', 'input',
                                     'power', 'storage', 'target', 'video',
                                     'completion'}


def test_verbs():
    assert set(complete(['storage'], '')) == {
        'commit', 'connect', 'copy', 'disconnect', 'host', 'info', 'list',
        'mount', 'rollback', 'target', 'umount', 'write'}


def test_options():
    options = complete(['storage', 'mount'], '--')
    assert set(options) >= {'--on-agent', '--ro', '--foreground', '--name'}
    # hidden options are not offered
    assert '--ready-fd' not in options


def test_choices():
    assert complete(['target', 'firmware'], '') == ['efi', 'legacy']
    assert complete(['completion'], '') == ['bash', 'zsh', 'fish']


@pytest.mark.parametrize('shell', ['bash', 'zsh', 'fish'])
def test_completion_script(shell):
    result = invoke(['completion', shell])
    assert result.exit_code == 0
    assert COMPLETE_VAR in result.stdout
    assert 'mtda-cli' in result.stdout


def test_lazy_imports():
    """Building the commands does not import grpc nor the client: the shell
    completion runs mtda-cli for every key press."""
    code = (
        'import sys\n'
        'from mtda.cli import cli\n'
        'cli.to_info_dict(cli.make_context("mtda-cli", [],\n'
        '                                  resilient_parsing=True))\n'
        'for name in ("grpc", "mtda.client", "mtda.tunnel", "requests",\n'
        '             "mtda.blockdev"):\n'
        '    assert name not in sys.modules, f"{name} was imported"\n'
    )
    subprocess.run([sys.executable, '-c', code], check=True, cwd=ROOT,
                   timeout=10)


def test_complete_script():
    env = dict(os.environ, COMP_WORDS='mtda-cli storage mo', COMP_CWORD='2')
    env[COMPLETE_VAR] = 'bash_complete'
    result = subprocess.run([sys.executable, os.path.join(ROOT, 'mtda-cli')],
                            env=env, cwd=ROOT, capture_output=True,
                            text=True, timeout=10)
    assert result.returncode == 0
    assert 'plain,mount' in result.stdout.splitlines()
