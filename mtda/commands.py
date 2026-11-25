# ---------------------------------------------------------------------------
# External commands run by MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# Wrappers of subprocess checking that the command to run is installed:
# CommandNotFound ("qemu-nbd: command not found") is raised instead of the
# bare FileNotFoundError of subprocess ("[Errno 2] No such file or
# directory: 'qemu-nbd'").

# System imports
import shutil
import subprocess


class CommandNotFound(FileNotFoundError):
    """A command could not be run as it is not installed."""

    def __init__(self, command):
        self.command = command
        super().__init__(f'{command}: command not found')


def require(command):
    """Raise CommandNotFound if command (a name looked up in $PATH or a
    path) cannot be run, return command otherwise."""
    if shutil.which(command) is None:
        raise CommandNotFound(command)
    return command


def _check(cmd, kwargs):
    if not kwargs.get('shell'):
        require(cmd if isinstance(cmd, str) else cmd[0])


def run(cmd, **kwargs):
    _check(cmd, kwargs)
    return subprocess.run(cmd, **kwargs)


def call(cmd, **kwargs):
    _check(cmd, kwargs)
    return subprocess.call(cmd, **kwargs)


def check_call(cmd, **kwargs):
    _check(cmd, kwargs)
    return subprocess.check_call(cmd, **kwargs)


def check_output(cmd, **kwargs):
    _check(cmd, kwargs)
    return subprocess.check_output(cmd, **kwargs)


def Popen(cmd, **kwargs):
    _check(cmd, kwargs)
    return subprocess.Popen(cmd, **kwargs)
