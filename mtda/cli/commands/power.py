# ---------------------------------------------------------------------------
# power commands of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import click

from mtda.cli.errors import CliError, MtdaGroup
from mtda.cli.options import instance_option, pass_context

outlet_option = instance_option('power outlet', required=True)


@click.group('power', cls=MtdaGroup)
def power_group():
    """Switch the power outlets ([power.<name>] sections) on their own."""


@power_group.command('list', json_output=True)
@pass_context
def power_list(ctx):
    """List the power outlets (whether they follow the target and their
    status)."""
    rows = [{'name': name, 'driver': driver or None, 'follow': bool(follow),
             'status': status}
            for name, driver, follow, status in ctx.client.power_list()]
    ctx.output.table([('name', 'NAME'), ('driver', 'DRIVER'),
                      ('follow', 'FOLLOW',
                       lambda row: 'yes' if row['follow'] else 'no'),
                      ('status', 'STATUS')], rows)
    return 0


def _switch(result, failure):
    if result is not True:
        raise CliError(failure)
    return 0


@power_group.command('on')
@outlet_option
@pass_context
def power_on(ctx, name):
    """Switch a power outlet on."""
    return _switch(ctx.client.power_on(name),
                   f"failed to switch power outlet '{name}' on!")


@power_group.command('off')
@outlet_option
@pass_context
def power_off(ctx, name):
    """Switch a power outlet off."""
    return _switch(ctx.client.power_off(name),
                   f"failed to switch power outlet '{name}' off!")


@power_group.command('status')
@outlet_option
@pass_context
def power_status(ctx, name):
    """Print the status of a power outlet."""
    ctx.output.text(ctx.client.power_status(name))
    return 0


@power_group.command('toggle')
@outlet_option
@pass_context
def power_toggle(ctx, name):
    """Toggle a power outlet."""
    client = ctx.client
    previous_status = client.power_status(name)
    client.power_toggle(name)
    new_status = client.power_status(name)
    ctx.output.text(f"{previous_status} -> {new_status}")
    if new_status == previous_status:
        raise CliError(f"failed to toggle power outlet '{name}'!")
    return 0
