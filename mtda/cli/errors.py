# ---------------------------------------------------------------------------
# Error handling of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import sys
import time

import click


class CliError(Exception):
    """Failure of a command: its message is printed and the command exits
    with code."""

    def __init__(self, message, code=1):
        super().__init__(message)
        self.message = message
        self.code = code


def _context():
    ctx = click.get_current_context(silent=True)
    return ctx.find_root().obj if ctx is not None else None


def lock_hint(message):
    """Hint for a refusal of the target lock by the agent (no session key,
    or the target used by other sessions), None otherwise."""
    from mtda.access import KeyRequired
    if message == KeyRequired.MESSAGE:
        return "set a session key with -k, $MTDA_SESSION_KEY or the " \
               "session-key setting of [main]"
    if message.startswith('target in use by ') and \
            message.endswith('force the lock to take it over'):
        return "lock with 'mtda-cli target lock --force' to end their " \
               "calls and streams"
    return None


def in_use_by(message):
    """Users of the target ("<name> (<why>), ...") told by a refusal of the
    target lock because other sessions use it, None for other messages."""
    prefix = 'target in use by '
    suffix = '; force the lock to take it over'
    if message is None or not message.startswith(prefix) or \
            not message.endswith(suffix):
        return None
    return message[len(prefix):-len(suffix)]


def error(message, context=None):
    """Print the message of a failed command to stderr, with a hint when the
    target lock was refused."""
    context = context or _context()
    output = getattr(context, 'output', None)
    lines = [message]
    hint = lock_hint(message)
    if hint is not None:
        lines.append(hint)
    for line in lines:
        if output is not None:
            output.message(line)
        else:
            print(line, file=sys.stderr, flush=True)


def lock_message(exc):
    """Message of a gRPC call refused because of the target lock (see
    mtda.access.LockDenied.metadata()), telling when the lock ends in the
    local time of this client; None if exc is not such a refusal."""
    from mtda.utils import lock_from_error, lock_until
    lock = lock_from_error(exc)
    if lock is None:
        return None
    message = f"target is locked by {lock['owner']}"
    if lock['remaining'] is not None:
        now = time.time()
        message += f" {lock_until(now + lock['remaining'], lock['reason'], now)}"
    elif lock['reason']:
        message += f" (reason: {lock['reason']})"
    return message


def describe(exc):
    """Message of an expected failure of a command, None for others (bugs).
    """
    grpc = sys.modules.get('grpc')
    if grpc is not None and isinstance(exc, grpc.RpcError):
        message = lock_message(exc)
        if message is not None:
            return message
        details = getattr(exc, 'details', None)
        return details() if callable(details) else str(exc)
    ssh = sys.modules.get('mtda.ssh')
    if ssh is not None and isinstance(exc, ssh.SshError):
        return str(exc)
    if isinstance(exc, click.ClickException):
        return None
    if isinstance(exc, (RuntimeError, OSError, ValueError)):
        return str(exc)
    return None


# flags of the root group that may be given a value attached with '=' and
# the hidden option taking it
OPTIONAL_VALUES = {'--ssh': '--ssh-host', '--debug': '--debug-level'}


def rewrite_optional_values(group, args):
    """Arguments of the root group with --ssh=HOST and --debug=LEVEL given
    as the hidden --ssh-host HOST and --debug-level LEVEL options (--ssh=
    and --debug= as the flags): --ssh and --debug are flags so that
    'mtda-cli --ssh target on' runs 'target on'. Only the options before
    the command are rewritten."""
    takes_value = {opt for param in group.params
                   if isinstance(param, click.Option) and
                   not param.is_flag and not param.count
                   for opt in param.opts + param.secondary_opts}
    result = []
    value = False
    for i, arg in enumerate(args):
        if value:
            value = False
        elif arg == '--' or not arg.startswith('-'):
            return result + list(args[i:])
        elif '=' in arg and arg.partition('=')[0] in OPTIONAL_VALUES:
            name, _, attached = arg.partition('=')
            result += [OPTIONAL_VALUES[name], attached] if attached else [name]
            continue
        else:
            value = arg in takes_value
        result.append(arg)
    return result


class MtdaCommand(click.Command):
    """Command of mtda-cli: json_output tells whether it prints its result
    as JSON with the global --json option (it is rejected otherwise)."""

    def __init__(self, *args, json_output=False, **kwargs):
        if json_output and kwargs.get('epilog') is None:
            kwargs['epilog'] = 'The result is printed as JSON with the ' \
                               'global --json option.'
        super().__init__(*args, **kwargs)
        self.json_output = json_output

    def invoke(self, ctx):
        check_json(ctx, self)
        return super().invoke(ctx)


def check_json(ctx, command):
    """Reject the global --json option if command does not support it."""
    context = ctx.find_root().obj
    output = getattr(context, 'output', None)
    if getattr(output, 'json', False) and \
            not getattr(command, 'json_output', False):
        raise click.UsageError(f"'{ctx.command_path}' does not support "
                               "--json", ctx)


class MtdaGroup(click.Group):
    """Group whose commands return their exit status (an int): expected
    failures are reported to stderr and make the command exit with 1."""

    command_class = MtdaCommand

    def parse_args(self, ctx, args):
        if ctx.parent is None:
            args = rewrite_optional_values(self, args)
        return super().parse_args(ctx, args)

    def invoke(self, ctx):
        # nested groups run within the root group, which handles errors
        if ctx.parent is not None:
            return super().invoke(ctx)
        context = ctx.obj
        try:
            result = super().invoke(ctx)
        except (click.exceptions.Exit, click.exceptions.Abort,
                click.ClickException):
            raise
        except CliError as e:
            error(e.message, context)
            ctx.exit(e.code)
        except KeyboardInterrupt:
            ctx.exit(130)
        except Exception as e:
            message = describe(e)
            if message is None:
                raise
            error(message, context)
            ctx.exit(1)
        if not isinstance(result, int):
            error('internal error: the command returned no exit status',
                  context)
            ctx.exit(1)
        ctx.exit(result)
