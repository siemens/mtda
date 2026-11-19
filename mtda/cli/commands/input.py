# ---------------------------------------------------------------------------
# input commands of the MTDA command line interface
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


@click.group('input', cls=MtdaGroup)
def input_group():
    """Generate keyboard and mouse events."""


@input_group.command('key')
@click.argument('string')
@pass_context
def input_key(ctx, string):
    """Write a string of characters via the keyboard."""
    ctx.client.keyboard_write(string)
    return 0


@input_group.command('mouse')
@click.argument('x', type=float)
@click.argument('y', type=float)
@click.argument('buttons', type=int)
@pass_context
def input_mouse(ctx, x, y, buttons):
    """Generate a mouse move/click event: X and Y are absolute coordinates
    as percentages, BUTTONS the buttons pressed."""
    ctx.client.mouse_move(x, y, buttons)
    return 0
