# ---------------------------------------------------------------------------
# Unit tests for the wrappers of subprocess checking the commands to run
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import subprocess
import sys

import pytest

from mtda import commands
from mtda.commands import CommandNotFound

MISSING = 'mtda-no-such-command'


def test_require():
    assert commands.require('sh') == 'sh'
    assert commands.require(sys.executable) == sys.executable
    with pytest.raises(CommandNotFound) as info:
        commands.require(MISSING)
    assert str(info.value) == f'{MISSING}: command not found'
    assert info.value.command == MISSING
    # still handled like the error of subprocess
    assert isinstance(info.value, FileNotFoundError)


@pytest.mark.parametrize('run', [commands.run, commands.call,
                                 commands.check_call, commands.check_output,
                                 commands.Popen])
def test_wrappers_check_command(run):
    with pytest.raises(CommandNotFound, match=f'^{MISSING}: command not '
                                              'found$'):
        run([MISSING, '--version'])


def test_wrappers_run_command():
    assert commands.check_output([sys.executable, '-c', 'print(42)'],
                                 text=True) == '42\n'
    assert commands.run(['sh', '-c', 'exit 3']).returncode == 3
    with pytest.raises(subprocess.CalledProcessError):
        commands.check_call(['sh', '-c', 'exit 1'])


def test_shell_commands_are_not_checked():
    result = commands.run(f'{MISSING} 2>/dev/null', shell=True)
    assert result.returncode == 127
