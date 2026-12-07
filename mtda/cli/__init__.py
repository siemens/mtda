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
from mtda.cli import logs
from mtda.cli.context import Context
from mtda.cli.errors import MtdaGroup, check_json
from mtda.cli.options import OptionalValueOption
from mtda.cli.commands import agent, completion, console, env, input, \
    interactive, power, storage, storage_local, target, video  # noqa: F401

PROG_NAME = 'mtda-cli'
COMPLETE_VAR = '_MTDA_CLI_COMPLETE'


def _check_remote(ctx, param, value):
    # "-r --ssh=HOST" would take the next option as the agent host
    if value is not None and value.startswith('-'):
        raise click.BadParameter(
            f"'{value}' looks like an option, -r needs a HOST")
    return value


@click.group(cls=MtdaGroup, invoke_without_command=True,
             context_settings={'help_option_names': ['-h', '--help']})
@click.option('-r', '--remote', metavar='HOST', default=None,
              callback=_check_remote,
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
@click.option('--ssh', 'ssh_flag', cls=OptionalValueOption, is_flag=True,
              default=False, metavar='HOST',
              help='Experimental: connect to the agent through an SSH tunnel '
                   'to HOST (ssh syntax: [user@]host or a ~/.ssh/config '
                   'alias, attached with =); without HOST, to the ssh-host '
                   'setting of [remote]')
@click.option('--ssh-host', 'ssh_host', metavar='HOST', default=None,
              hidden=True)
@click.option('--debug', 'debug_flag', cls=OptionalValueOption,
              is_flag=True, default=False, metavar='LEVEL',
              help='Print what the client does to stderr: LEVEL 1 (default), '
                   '2 for details and the output of ssh or 0 for nothing '
                   '(attached with =; defaults to $MTDA_DEBUG)')
@click.option('--debug-level', 'debug_value', metavar='LEVEL', default=None,
              hidden=True)
@click.version_option(__version__, '-V', '--version',
                      message='MTDA version: %(version)s')
@click.pass_context
def cli(ctx, remote, config, key, json_output, ssh_flag, ssh_host,
        debug_flag, debug_value):
    """Command line interface for MTDA (Multi-Tenant Device Access).

    Without a command, the console of the target is opened for interactive
    use (see 'console interactive')."""
    ssh = ssh_host or (True if ssh_flag else None)
    if ctx.obj is None:
        ctx.obj = Context(remote=remote, config=config, key=key, ssh=ssh)
    else:
        for name, value in (('remote', remote), ('config', config),
                            ('key', key), ('ssh', ssh)):
            if value is not None:
                setattr(ctx.obj, name, value)
    ctx.obj.debug = logs.debug_level(debug_value, debug_flag)
    logs.setup(ctx.obj.debug)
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
