# ---------------------------------------------------------------------------
# video commands of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import shlex
import shutil
import subprocess
import sys

import click

from mtda.cli import background
from mtda.cli.errors import CliError, MtdaGroup
from mtda.cli.options import background_options, pass_context

port_option = click.option(
    '--port', type=int, default=0,
    help='Local port to serve the video on (default: a free port)')


@click.group('video', cls=MtdaGroup)
def video_group():
    """Show the video of the target in a VNC viewer (or capture it).

    \b
    The video is shown in the VNC viewer of the [ui] section (viewer
    setting, defaults to /usr/bin/vncviewer). It is relayed over the
    connection to the agent: VNC viewers connect to a local port.
    """


def check_video(ctx):
    if ctx.client.video_format() is None:
        raise CliError(f'{ctx.agent_id} has no video configured')


def viewer_command(client):
    """Command of the VNC viewer ([ui] viewer setting)."""
    command = shlex.split(client.video_viewer() or '')
    if not command:
        raise CliError('no VNC viewer configured (see the viewer setting of '
                       'the [ui] section)')
    if shutil.which(command[0]) is None:
        raise CliError(f"VNC viewer '{command[0]}' not found (install it or "
                       "see the viewer setting of the [ui] section)")
    return command


def viewer_args(command, host, port):
    """Command of the viewer connecting to host:port: its {host}, {port} and
    {address} (host::port) arguments are replaced, the address is added if
    it has none."""
    fields = {'{host}': host, '{port}': str(port),
              '{address}': f'{host}::{port}'}
    if not any(field in arg for arg in command for field in fields):
        return command + [f'{host}::{port}']
    result = []
    for arg in command:
        for field, value in fields.items():
            arg = arg.replace(field, value)
        result.append(arg)
    return result


def start_viewer(command, host, port, detached=False):
    return subprocess.Popen(viewer_args(command, host, port),
                            stdin=subprocess.DEVNULL,
                            start_new_session=detached)


def serve(proxy, ready_fd, on_ready):
    """Start proxy and call on_ready(): its result is reported to the
    process that started this one (see background.run_detached()) if any.
    Returns False if the proxy did not start."""
    try:
        proxy.start()
        result = on_ready()
    except Exception as e:
        proxy.close()
        if ready_fd is None:
            raise
        background.report_ready(ready_fd, {'error': str(e)})
        return False
    if ready_fd is not None:
        background.report_ready(ready_fd, result)
    sys.stdout.flush()
    background.release_on_signal(proxy)
    return True


def run_detached(ctx, failure, task, params=None):
    from mtda.tunnel import LocalVideoProxy
    result = background.run_detached(
        ctx, LocalVideoProxy.log_file(ctx.agent_id), failure, timeout=60,
        task=task, params=params)
    if 'error' in result:
        raise CliError(result['error'])
    return result


def run_view(ctx, port=0, command=None, ready_fd=None):
    from mtda.tunnel import LocalVideoProxy
    if command is None:
        command = viewer_command(ctx.client)
    agent = ctx.agent_id
    proxy = LocalVideoProxy(ctx.client, agent, port=port)
    viewer = []

    def on_ready():
        viewer.append(start_viewer(command, proxy.host, proxy.port))
        return {'address': proxy.address, 'viewer': viewer[0].pid}

    if not serve(proxy, ready_fd, on_ready):
        return 1
    if ready_fd is None:
        ctx.output.text(f"video of {agent} shown through {proxy.address}")
    try:
        while viewer[0].poll() is None and not proxy.wait(0.5):
            pass
    finally:
        if viewer[0].poll() is None:
            viewer[0].terminate()
        proxy.close()
    return 0


def run_proxy(ctx, port=0, ready_fd=None):
    from mtda.tunnel import LocalVideoProxy
    proxy = LocalVideoProxy(ctx.client, ctx.agent_id, port=port)

    def on_ready():
        proxy.save()
        return {'address': proxy.address}

    if not serve(proxy, ready_fd, on_ready):
        return 1
    if ready_fd is None:
        ctx.output.text(proxy.address)
        ctx.output.message("press Ctrl-C to stop")
    try:
        proxy.wait()
    finally:
        proxy.close()
    return 0


@video_group.command('view')
@background_options('Serve the video from this command until the viewer '
                    'exits or it is interrupted (it is served in the '
                    'background otherwise)')
@port_option
@pass_context
def video_view(ctx, foreground, port):
    """Show the video in the VNC viewer, through a proxy serving it while
    the viewer runs."""
    from mtda.tunnel import LocalVideoProxy
    command = viewer_command(ctx.client)
    check_video(ctx)
    agent = ctx.agent_id
    if not foreground:
        state = LocalVideoProxy.load(agent)
        if state is not None:
            # a proxy started with 'video proxy --start' serves the video
            # already
            start_viewer(command, state['host'], state['port'], detached=True)
            ctx.output.text(f"video of {agent} shown through "
                            f"{state['host']}:{state['port']}")
            return 0
        result = run_detached(ctx, 'the video could not be shown',
                              'video.view', {'port': port})
        ctx.output.text(f"video of {agent} shown through "
                        f"{result['address']}")
        return 0

    return run_view(ctx, port=port, command=command)


@video_group.command('proxy')
@click.option('--start', is_flag=True,
              help='Start the video proxy (default)')
@click.option('--stop', is_flag=True,
              help='Stop the running video proxy')
@background_options('Serve the video from this command until it is '
                    'interrupted (it is served in the background otherwise)')
@port_option
@pass_context
def video_proxy(ctx, start, stop, foreground, port):
    """Start or stop serving the video to VNC viewers on a local port
    (printed as HOST:PORT)."""
    if start and stop:
        raise click.UsageError('--start and --stop cannot be used together')
    if stop and (foreground or port != 0):
        raise click.UsageError('--stop cannot be combined with '
                               '--foreground or --port')
    from mtda.tunnel import LocalVideoProxy
    agent = ctx.agent_id
    if stop:
        if LocalVideoProxy.stop_proxy(agent) is False:
            raise CliError(f"no video proxy of {agent} running")
        return 0
    state = LocalVideoProxy.load(agent)
    if state is not None:
        ctx.output.text(f"{state['host']}:{state['port']}")
        return 0
    check_video(ctx)
    if not foreground:
        result = run_detached(ctx, 'the video proxy could not be started',
                              'video.proxy', {'port': port})
        ctx.output.text(result['address'])
        return 0

    return run_proxy(ctx, port=port)


@video_group.command('snapshot')
@click.option('-o', '--output', metavar='FILE', type=click.Path(),
              default=None,
              help='Path to the output image file (default: stdout)')
@pass_context
def video_snapshot(ctx, output):
    """Capture a single frame from the video stream."""
    if output is None and sys.stdout.isatty():
        raise CliError("refusing to write binary data to a terminal; use -o "
                       "FILE or redirect stdout")
    data, content_type = ctx.client.video_snapshot()
    if data is None:
        raise CliError("video snapshot not available")
    if output is None:
        ctx.output.binary(data)
    else:
        with open(output, "wb") as f:
            f.write(data)
        ctx.output.message(f"{output}: {len(data)} bytes written "
                           f"({content_type})")
    return 0
