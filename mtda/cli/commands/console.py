# ---------------------------------------------------------------------------
# console commands of the MTDA command line interface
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
from mtda.cli.options import condense_option, instance_option, \
    pass_context
from mtda.cli.output import ProgressOutput, condense as condense_data

console_option = instance_option('console')


@click.group('console', cls=MtdaGroup)
def console_group():
    """Interact with the device console."""


def select_console(client, name=None):
    """Names of the consoles and the one to use: name or the default
    console."""
    consoles = client.console_list()
    names = [console for console, _, _ in consoles]
    if name is None:
        if not names:
            raise CliError('no console configured')
        name = next((console for console, _, default in consoles if default),
                    None)
        if name is None:
            raise CliError('no default console, select one of: '
                           f'{", ".join(names)}')
    elif name not in names:
        raise CliError(f"unknown console '{name}'")
    return names, name


def _write(ctx, data, condensed=False):
    if data is not None:
        ctx.output.text(condense_data(data) if condensed else data,
                        nl=False)


@console_group.command('list', json_output=True)
@pass_context
def console_list(ctx):
    """List the consoles (the default one is marked with '*')."""
    rows = [{'name': name, 'driver': driver or None, 'default': bool(default)}
            for name, driver, default in ctx.client.console_list()]
    ctx.output.table([('name', 'NAME'), ('driver', 'DRIVER')], rows,
                     mark='default')
    return 0


@console_group.command('clear')
@console_option
@pass_context
def console_clear(ctx, name):
    """Clear any data present in the console buffer."""
    ctx.client.console_clear(name=name)
    return 0


@console_group.command('dump')
@console_option
@condense_option
@pass_context
def console_dump(ctx, name, condense):
    """Dump content of the console buffer."""
    _write(ctx, ctx.client.console_dump(name=name), condense)
    return 0


@console_group.command('flush')
@console_option
@condense_option
@pass_context
def console_flush(ctx, name, condense):
    """Flush content of the console buffer."""
    _write(ctx, ctx.client.console_flush(name=name), condense)
    return 0


@console_group.command('head')
@console_option
@pass_context
def console_head(ctx, name):
    """Fetch and print the first line from the console buffer."""
    _write(ctx, ctx.client.console_head(name=name))
    return 0


@console_group.command('tail')
@console_option
@pass_context
def console_tail(ctx, name):
    """Fetch and print the last line from the console buffer (the buffer
    is cleared)."""
    _write(ctx, ctx.client.console_tail(name=name))
    return 0


@console_group.command('lines')
@console_option
@pass_context
def console_lines(ctx, name):
    """Print number of lines present in the console buffer."""
    ctx.output.text(f"{ctx.client.console_lines(name=name):d}")
    return 0


@console_group.command('prompt')
@click.argument('string', required=False)
@console_option
@pass_context
def console_prompt(ctx, string, name):
    """Configure or print the target shell prompt."""
    _write(ctx, ctx.client.console_prompt(string, name=name))
    return 0


@console_group.command('run')
@click.argument('command')
@console_option
@pass_context
def console_run(ctx, command, name):
    """Run the specified command via the device console."""
    _write(ctx, ctx.client.console_run(command, name=name))
    return 0


@console_group.command('send')
@click.argument('string')
@console_option
@pass_context
def console_send(ctx, string, name):
    """Send characters to the device console."""
    ctx.client.console_send(string, name=name)
    return 0


@console_group.command('wait')
@click.argument('string')
@click.option('-t', '--timeout', metavar='SECONDS', type=int, default=None,
              help='How long to wait (default: the RPC timeout of the agent)')
@console_option
@pass_context
def console_wait(ctx, string, timeout, name):
    """Wait for the specified string on the console (exits with 1 if it
    was not received)."""
    result = ctx.client.console_wait(string, timeout, name=name)
    if result is not True:
        raise CliError(f"'{string}' was not received on the console")
    return 0


@console_group.command('raw')
@console_option
@pass_context
def console_raw(ctx, name):
    """Open the console for use from scripts."""
    client = ctx.client
    _, name = select_console(client, name)

    # Connect to the console
    client.console_remote(ctx.agent, ProgressOutput(), names=[name],
                          active=name)

    # Input loop
    client.console_init()
    _write(ctx, client.console_dump(name=name))
    while True:
        client.console_send(client.console_getkey(), True, name=name)
