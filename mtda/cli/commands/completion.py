# ---------------------------------------------------------------------------
# completion command of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import click

from mtda.cli.errors import MtdaCommand

SHELLS = ['bash', 'zsh', 'fish']


@click.command('completion', cls=MtdaCommand)
@click.argument('shell', type=click.Choice(SHELLS))
@click.pass_context
def completion_cmd(ctx, shell):
    """Print the shell completion script of mtda-cli.

    \b
    For instance:
      bash: source <(mtda-cli completion bash)
      zsh:  mtda-cli completion zsh > ~/.zfunc/_mtda-cli
      fish: mtda-cli completion fish > ~/.config/fish/completions/mtda-cli.fish
    """
    from click.shell_completion import get_completion_class
    from mtda.cli import COMPLETE_VAR, PROG_NAME
    root = ctx.find_root().command
    script = get_completion_class(shell)(root, {}, PROG_NAME, COMPLETE_VAR)
    click.echo(script.source())
    return 0
