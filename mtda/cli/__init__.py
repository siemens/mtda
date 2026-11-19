# ---------------------------------------------------------------------------
# Command line interface for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# mtda-cli [global options] <noun> <verb> [arguments] [options]: commands
# are grouped by what they apply to (console, storage, target...). Modules
# of this package do not import grpc or the client at import time: the
# shell completion runs mtda-cli for every key press.

import click

from mtda import __version__
from mtda.cli.context import Context
from mtda.cli.errors import MtdaGroup, check_json
from mtda.cli.commands import agent, completion, console, env, input, \
    interactive, power, storage, storage_local, target, video  # noqa: F401

PROG_NAME = 'mtda-cli'
COMPLETE_VAR = '_MTDA_CLI_COMPLETE'


@click.group(cls=MtdaGroup, invoke_without_command=True,
             context_settings={'help_option_names': ['-h', '--help']})
@click.option('-r', '--remote', metavar='HOST', default=None,
              help='Agent to connect to: host, host:port, mtda://host[:port] '
                   'or mtdas://host[:port] to connect over TLS (e.g. through '
                   'a Traefik mTLS front-end, see docs/hardening.rst)')
@click.option('-c', '--config', metavar='CONFIG', default=None,
              type=click.Path(), help='Configuration file')
@click.option('-k', '--key', metavar='KEY', default=None,
              help='Session key for target lock authorization')
@click.option('--json', 'json_output', is_flag=True, default=False,
              help='Print the result as JSON (commands printing lists or '
                   'status, see their help)')
@click.version_option(__version__, '-V', '--version',
                      message='MTDA version: %(version)s')
@click.pass_context
def cli(ctx, remote, config, key, json_output):
    """Command line interface for MTDA (Multi-Tenant Device Access).

    Without a command, the console of the target is opened for interactive
    use (see 'console interactive')."""
    if ctx.obj is None:
        ctx.obj = Context(remote=remote, config=config, key=key)
    else:
        for name, value in (('remote', remote), ('config', config),
                            ('key', key)):
            if value is not None:
                setattr(ctx.obj, name, value)
    if json_output:
        ctx.obj.output.json = True
    if ctx.invoked_subcommand is None:
        check_json(ctx, interactive.console_interactive)
        return ctx.invoke(interactive.console_interactive)


for group in (agent.agent_group, completion.completion_cmd,
              console.console_group, env.env_group, input.input_group,
              power.power_group, storage.storage_group, target.target_group,
              video.video_group):
    cli.add_command(group)


def main(args=None):
    """Run the command line (sys.argv if args is None) and exit."""
    cli.main(args=args, prog_name=PROG_NAME, complete_var=COMPLETE_VAR)
