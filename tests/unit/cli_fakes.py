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

from mtda.cli import cli
from mtda.cli.context import Context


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
