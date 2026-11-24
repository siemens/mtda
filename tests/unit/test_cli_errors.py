# ---------------------------------------------------------------------------
# Unit tests for the error handling of mtda-cli
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import time

import click
import grpc
import pytest

from cli_fakes import FakeClient, invoke, runner
import mtda.cli.errors as errors
import mtda.constants as CONSTS
from mtda.cli.errors import CliError, MtdaGroup

NOW = 1700000000.0


class RpcError(grpc.RpcError):
    def details(self):
        return 'permission denied'


def make_cli(failure=None, result=0):
    @click.group(cls=MtdaGroup)
    def root():
        pass

    @root.group()
    def noun():
        pass

    @noun.command()
    def verb():
        if failure is not None:
            raise failure
        return result

    return root


@pytest.mark.parametrize('failure,message,code', [
    (RpcError(), 'permission denied', 1),
    (RuntimeError('no storage configured'), 'no storage configured', 1),
    (OSError('address in use'), 'address in use', 1),
    (ValueError('invalid size'), 'invalid size', 1),
    (CliError('the target is not locked'), 'the target is not locked', 1),
    (CliError('custom', code=3), 'custom', 3),
])
def test_failures(failure, message, code):
    result = runner().invoke(make_cli(failure), ['noun', 'verb'])
    assert result.exit_code == code
    assert result.stderr == f'{message}\n'
    assert result.stdout == ''


def test_interrupted():
    result = runner().invoke(make_cli(KeyboardInterrupt()), ['noun', 'verb'])
    assert result.exit_code == 130


def test_bugs_not_hidden():
    result = runner().invoke(make_cli(KeyError('x')), ['noun', 'verb'])
    assert isinstance(result.exception, KeyError)


@pytest.mark.parametrize('value,code', [(0, 0), (1, 1), (True, 1)])
def test_exit_status(value, code):
    assert runner().invoke(make_cli(result=value),
                           ['noun', 'verb']).exit_code == code


def test_no_exit_status():
    result = runner().invoke(make_cli(result=None), ['noun', 'verb'])
    assert result.exit_code == 1
    assert 'internal error: the command returned no exit status' in \
        result.stderr


def test_usage_error():
    result = runner().invoke(make_cli(), ['noun', 'verb', '--bad'])
    assert result.exit_code == 2
    assert 'No such option' in result.stderr


def test_storage_refusal_without_hint():
    message = "shared storage in use (mounted by me@host#3f9a1c2b4d5e6f70)"
    client = FakeClient(session='me@host#key', target_on=RuntimeError(message))
    result = invoke(['target', 'on'], client)
    assert result.exit_code == 1
    assert result.stderr.splitlines() == [message]


def test_rpc_error_of_command():
    client = FakeClient(power_on=RpcError())
    result = invoke(['power', 'on', '-n', 'psu'], client)
    assert (result.exit_code, result.stderr) == (1, 'permission denied\n')


class LockedError(grpc.RpcError):
    """Call refused because of the target lock: the agent sends the
    remaining seconds of the lock, in its trailing metadata."""

    def details(self):
        return 'target is locked by bob@pc (2 minutes remaining)'

    def trailing_metadata(self):
        return ((CONSTS.SESSION.LOCK_OWNER, b'bob@pc'),
                (CONSTS.SESSION.LOCK_REMAINING, '90'),
                (CONSTS.SESSION.LOCK_REASON, b'flashing'))


def test_lock_refusal_in_local_time(monkeypatch):
    monkeypatch.setattr(errors.time, 'time', lambda: NOW)
    until = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(NOW + 90))
    client = FakeClient(power_on=LockedError())
    result = invoke(['power', 'on', '-n', 'psu'], client)
    assert result.exit_code == 1
    assert result.stderr == f'target is locked by bob@pc until {until} ' \
                            f'(2 minutes remaining, reason: flashing)\n'
