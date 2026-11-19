# ---------------------------------------------------------------------------
# env commands of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import click

from mtda.cli.errors import MtdaGroup
from mtda.cli.options import pass_context


@click.group('env', cls=MtdaGroup)
def env_group():
    """Get or set variables of the environment of the agent."""


@env_group.command('get')
@click.argument('name')
@pass_context
def env_get(ctx, name):
    """Print the value of the NAME variable."""
    value = ctx.client.env_get(name)
    if value is not None:
        ctx.output.text(str(value))
    return 0


@env_group.command('set')
@click.argument('name')
@click.argument('value', required=False)
@pass_context
def env_set(ctx, name, value):
    """Set the NAME variable to VALUE."""
    ctx.client.env_set(name, value)
    return 0
