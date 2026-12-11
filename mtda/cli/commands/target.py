# ---------------------------------------------------------------------------
# target commands of the MTDA command line interface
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

from mtda.cli.errors import CliError, MtdaGroup
from mtda.cli.options import pass_context
from mtda.cli.output import format_uptime
from mtda.utils import lock_until


@click.group('target', cls=MtdaGroup)
def target_group():
    """Power control the device."""


def unpack_owner_info(owner_info):
    """(owner, remaining seconds, reason, whether it is held by the key of
    this client) of the lock of the target."""
    if isinstance(owner_info, tuple) and len(owner_info) >= 4:
        return owner_info[0], owner_info[1], owner_info[2], \
            bool(owner_info[3])
    if isinstance(owner_info, tuple) and len(owner_info) == 3:
        return owner_info[0], owner_info[1], owner_info[2], False
    if isinstance(owner_info, tuple) and len(owner_info) == 2:
        return owner_info[0], owner_info[1], None, False
    return None, 0, None, False


def lock_record(client):
    """Lock of the target: whether it is locked, by which owner, for how
    many seconds and why (None if it is not locked) and whether this client
    holds it (mine: decided by the agent from the session key, since the
    owner may not be named as this client knows itself)."""
    owner, remaining, reason, mine = unpack_owner_info(
        client.target_owner(details=True))
    if not owner:
        return {'locked': False, 'owner': None, 'remaining': None,
                'reason': None, 'mine': False}
    return {'locked': True, 'owner': owner, 'remaining': remaining,
            'reason': reason, 'mine': mine}


def lock_details(lock):
    """"until <time> (<n> minutes remaining[, reason: <reason>])" of lock
    (the remaining seconds told by the agent, from the clock of this
    client)."""
    now = time.time()
    return lock_until(now + lock['remaining'], lock['reason'], now)


def _power(result, failure):
    if result is not True:
        raise CliError(failure)
    return 0


@target_group.command('on')
@pass_context
def target_on(ctx):
    """Power on the device."""
    return _power(ctx.client.target_on(), 'failed to power on the target!')


@target_group.command('off')
@pass_context
def target_off(ctx):
    """Power off the device."""
    return _power(ctx.client.target_off(), 'failed to power off the target!')


@target_group.command('reset')
@pass_context
def target_reset(ctx):
    """Power cycle the device."""
    client = ctx.client
    if client.target_status() != "OFF":
        _power(client.target_off(), 'failed to power off the target!')
        time.sleep(5)
    return _power(client.target_on(), 'failed to power on the target!')


@target_group.command('toggle')
@pass_context
def target_toggle(ctx):
    """Toggle target power."""
    client = ctx.client
    previous_status = client.target_status()
    client.target_toggle()
    new_status = client.target_status()
    if new_status == previous_status:
        raise CliError(f'failed to toggle the target power (still '
                       f'{new_status})!')
    return 0


def _status_text(status):
    if not status['locked']:
        return status['status']
    return f"{status['status']}, locked by {status['owner']} " \
           f"{lock_details(status)}"


@target_group.command('status', json_output=True)
@pass_context
def target_status(ctx):
    """Print the power status (and the lock of the target)."""
    client = ctx.client
    lock = lock_record(client)
    lock.pop('mine')
    status = {'status': client.target_status(), **lock}
    ctx.output.record(status, _status_text)
    return 0


@target_group.command('uptime', json_output=True)
@pass_context
def target_uptime(ctx):
    """Print target uptime."""
    ctx.output.record({'uptime': ctx.client.target_uptime()},
                      lambda record: format_uptime(record['uptime']))
    return 0


@target_group.command('lock')
@click.option('-d', '--duration', metavar='MINUTES',
              type=click.IntRange(1, 240), default=None,
              help='Lock duration in minutes (1..240, default 30)')
@click.option('-r', '--reason', metavar='REASON', default=None,
              help='Reason for the lock (optional)')
@click.option('-f', '--force', is_flag=True,
              help='Lock even if other sessions are using the target '
                   '(does not take over a lock of another key)')
@pass_context
def target_lock(ctx, duration, reason, force):
    """Lock the target for this session (other sessions may then not
    control it). The session key is given with the global -k option: a
    key is required, anonymous sessions may not lock the target. The lock
    is refused while sessions of other keys use the target (active within
    the session timeout or holding a storage) unless --force is given:
    their calls and their uses of the storages are then ended."""
    client = ctx.client
    if client.target_lock(duration=duration, reason=reason, force=force):
        return 0
    lock = lock_record(client)
    if lock['mine']:
        ctx.output.text(f"the target is already locked by this session "
                        f"({lock['owner']}) {lock_details(lock)}")
        return 0
    if lock['locked']:
        raise CliError(f"the target is already locked by {lock['owner']} "
                       f"{lock_details(lock)}")
    raise CliError("the target is already locked (by this or another "
                   "session)")


def _locked_text(lock):
    if lock['this_session']:
        return f"locked by this session ({lock['owner']}) " \
               f"{lock_details(lock)}"
    if lock['locked']:
        return f"locked by {lock['owner']} {lock_details(lock)}"
    return "unlocked"


@target_group.command('locked', json_output=True)
@pass_context
def target_locked(ctx):
    """Print the lock status of the target."""
    client = ctx.client
    lock = lock_record(client)
    lock['this_session'] = lock.pop('mine')
    ctx.output.record(lock, _locked_text)
    return 0


@target_group.command('unlock')
@pass_context
def target_unlock(ctx):
    """Unlock the target."""
    client = ctx.client
    if client.target_unlock():
        return 0
    owner = client.target_owner()
    if owner is None:
        raise CliError("the target is not locked")
    raise CliError(f"the target is locked by {owner}")


@target_group.command('firmware')
@click.argument('mode', required=False, type=click.Choice(['efi', 'legacy']))
@pass_context
def target_firmware(ctx, mode):
    """Get or set (MODE) the boot firmware (qemu machines only)."""
    ctx.output.text(ctx.client.target_firmware(mode))
    return 0
