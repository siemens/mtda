# ---------------------------------------------------------------------------
# storage commands of the MTDA command line interface mounting or
# connecting the storage on this machine
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os
import re

import click

from mtda.cli import background
from mtda.cli.commands.storage import storage_group, storage_option
from mtda.cli.errors import CliError
from mtda.cli.options import background_options, pass_context
from mtda.cli.output import human_bytes


def mount_targets(part, mountpoint):
    """(partition, mount point) from the [pN] [MOUNTPOINT] arguments of
    storage mount: a single argument that is not a partition is the mount
    point."""
    if part is not None and not re.fullmatch(r'[pP]?\d+|disk', part):
        if mountpoint is not None:
            raise click.UsageError(f"invalid partition '{part}' (expected "
                                   "p<N>)")
        part, mountpoint = None, part
    if mountpoint is not None:
        mountpoint = os.path.abspath(mountpoint)
    return part, mountpoint


def print_mount(ctx, storage, device, mountpoints):
    out = ctx.output
    out.text(f"storage '{storage}' of {ctx.agent_id} attached to {device}")
    for path in mountpoints:
        out.text(f"mounted on {path}")
    if not mountpoints:
        out.text("no file system mounted")


def print_connect(ctx, storage, device, partitions=None):
    out = ctx.output
    out.text(f"storage '{storage}' of {ctx.agent_id} connected to {device}")
    for p in partitions or []:
        fstype = p.get('fstype') or '-'
        label = p.get('label') or ''
        size = human_bytes(p.get('size') or 0)
        out.text(f"  {p['path']}  {size:>10}  {fstype:<8} {label}".rstrip())


def serve_in_background(ctx, storage, task, params, timeout=180):
    """Serve the local mount from a process of its own: a background worker
    reports the result of the mount on a pipe and then keeps serving it."""
    from mtda.tunnel import LocalMount
    result = background.run_detached(
        ctx, LocalMount.log_file(ctx.agent_id, storage), 'the mount failed',
        timeout, task, params)
    if 'error' in result:
        raise CliError(result['error'])
    if 'mountpoints' in result:
        print_mount(ctx, storage, result['device'], result['mountpoints'])
    else:
        print_connect(ctx, storage, result['device'],
                      result.get('partitions'))
    return 0


def serve(ctx, storage, mount, ready_fd, mount_fs=True):
    """Serve the local mount until it is released."""
    from mtda import blockdev
    try:
        mountpoints = mount.start()
    except Exception as e:
        if ready_fd is None:
            raise
        background.report_ready(ready_fd, {'error': str(e)})
        return 1
    if mount_fs:
        if ready_fd is not None:
            background.report_ready(ready_fd, {'device': mount.device,
                                               'mountpoints': mountpoints})
        else:
            print_mount(ctx, storage, mount.device, mountpoints)
            ctx.output.text("press Ctrl-C to unmount")
    else:
        layout = getattr(mount, 'layout', None)
        partitions = [
            {'path': p.path or blockdev.partition_path(mount.device,
                                                       p.number),
             'size': p.size, 'fstype': p.fstype, 'label': p.label}
            for p in (layout.partitions if layout else [])]
        if ready_fd is not None:
            background.report_ready(ready_fd, {'device': mount.device,
                                               'partitions': partitions})
        else:
            print_connect(ctx, storage, mount.device, partitions)
            ctx.output.text("press Ctrl-C to disconnect")

    background.release_on_signal(mount)
    mount.wait()
    verb = 'unmounted' if mount_fs else 'disconnected'
    ctx.output.text(f"storage '{storage}' {verb} ({mount.reason})")
    return 0


def run_mount(ctx, storage, part=None, mountpoint=None, ro=False,
              ready_fd=None):
    from mtda.tunnel import LocalMount
    mount = LocalMount(ctx.client, ctx.agent_id, storage, part, mountpoint, ro)
    return serve(ctx, storage, mount, ready_fd, mount_fs=True)


def run_connect(ctx, storage, ro=False, user=None, ready_fd=None):
    from mtda.tunnel import LocalMount
    mount = LocalMount(ctx.client, ctx.agent_id, storage, readonly=ro,
                       mount=False, owner=user)
    return serve(ctx, storage, mount, ready_fd, mount_fs=False)


@storage_group.command('mount')
@click.argument('part', metavar='[pN]', required=False)
@click.argument('mountpoint', required=False, type=click.Path())
@click.option('--on-agent', is_flag=True,
              help='Mount the storage on the agent (instead of on this '
                   'machine)')
@click.option('--ro', is_flag=True, help='Mount read-only')
@background_options('Serve a local mount from this command until it is '
                    'interrupted (it is served in the background otherwise)')
@storage_option
@pass_context
def storage_mount(ctx, part, mountpoint, on_agent, ro, foreground, name):
    """Mount the shared storage device on this machine (through a NBD
    tunnel, requires sudo) or on the agent (--on-agent).

    pN is the partition to mount (e.g. p1), all file systems are mounted if
    omitted. MOUNTPOINT is where to mount the storage on this machine
    (defaults to /media/mtda/<agent>/<storage>)."""
    part, mountpoint = mount_targets(part, mountpoint)
    if on_agent:
        if mountpoint is not None:
            raise click.UsageError('a mount point may not be given with '
                                   '--on-agent')
        if foreground:
            raise click.UsageError('--foreground only applies to local '
                                   'mounts')
        for path in ctx.client.storage_mount(part, readonly=ro, name=name):
            ctx.output.text(path)
        return 0

    from mtda.tunnel import LocalMount
    LocalMount.check_requirements()
    storage = ctx.client.storage_name(name)
    if not foreground:
        return serve_in_background(
            ctx, storage, 'storage.mount',
            {'storage': storage, 'part': part, 'mountpoint': mountpoint,
             'ro': ro})
    return run_mount(ctx, storage, part, mountpoint, ro)


@storage_group.command('connect')
@click.option('--ro', is_flag=True, help='Connect read-only')
@click.option('--user', metavar='USER', is_flag=False, flag_value='',
              default=None,
              help='User to give ownership of the NBD device to ($SUDO_USER '
                   'if no USER is given)')
@background_options('Serve the NBD device from this command until it is '
                    'interrupted (it is served in the background otherwise)')
@storage_option
@pass_context
def storage_connect(ctx, ro, user, foreground, name):
    """Connect the shared storage device to a local NBD device (through a
    NBD tunnel, requires sudo)."""
    from mtda import blockdev
    from mtda.tunnel import LocalMount
    LocalMount.check_requirements()
    if user is not None:
        blockdev.resolve_user(user)
    storage = ctx.client.storage_name(name)
    if not foreground:
        return serve_in_background(
            ctx, storage, 'storage.connect',
            {'storage': storage, 'ro': ro, 'user': user})
    return run_connect(ctx, storage, ro, user)


def release(ctx, name, force, verb):
    """Unmount or disconnect the storage mounted or connected on this
    machine (released by the agent if it is not)."""
    import grpc
    from mtda.tunnel import LocalMount
    client = ctx.client
    storage = client.storage_name(name)
    released = False
    if LocalMount.load(ctx.agent_id, storage) is not None:
        released = LocalMount.unmount(ctx.agent_id, storage, force=force)
    if released is False or force:
        try:
            released = client.storage_release(force=force,
                                              name=storage) or released
        except grpc.RpcError:
            if released is False:
                raise
    if released is False:
        raise CliError(f"storage '{storage}' is not {verb}")
    return 0


@storage_group.command('umount')
@click.option('--force', is_flag=True,
              help='Unmount the storage even if it is in use (or mounted by '
                   'another session)')
@storage_option
@pass_context
def storage_umount(ctx, force, name):
    """Unmount the shared storage device mounted with 'storage mount'."""
    return release(ctx, name, force, 'mounted')


@storage_group.command('disconnect')
@click.option('--force', is_flag=True,
              help='Disconnect the storage even if it is in use (or '
                   'connected by another session)')
@storage_option
@pass_context
def storage_disconnect(ctx, force, name):
    """Disconnect the shared storage device connected with 'storage
    connect'."""
    return release(ctx, name, force, 'connected')
