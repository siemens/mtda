# ---------------------------------------------------------------------------
# Options shared by the commands of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import click

from mtda.cli.context import Context

pass_context = click.make_pass_decorator(Context)


class OptionalValueOption(click.Option):
    """Flag that may also be given a value attached with '=' (shown as
    --name[=METAVAR] in the help, the value is handled by the group)."""

    def get_help_record(self, ctx):
        record = super().get_help_record(ctx)
        if record is not None and self.metavar:
            record = (f'{record[0]}[={self.metavar}]', record[1])
        return record


def instance_option(kind, required=False):
    """-n/--name option selecting the console, storage or power outlet
    (kind) the command applies to."""
    text = f"Name of the {kind}"
    if not required:
        text += f" (default: the default {kind})"
    return click.option('-n', '--name', metavar='NAME', required=required,
                        help=text)


def background_options(text):
    """--foreground option (described by text) of commands serving
    something in the background."""
    return click.option('--foreground', is_flag=True, help=text)


condense_option = click.option(
    '-c', '--condense', is_flag=True,
    help='Condense whitespace and strip VT100 escape sequences')
