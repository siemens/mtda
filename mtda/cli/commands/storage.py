# ---------------------------------------------------------------------------
# storage commands of the MTDA command line interface
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# The commands mounting or connecting the storage on this machine are in
# storage_local.

import os

import click

from mtda.cli.errors import CliError, MtdaGroup, describe
from mtda.cli.options import instance_option, pass_context
from mtda.cli.output import ProgressOutput, aligned, human_bytes

storage_option = instance_option('storage')


@click.group('storage', cls=MtdaGroup)
def storage_group():
    """Interact with the shared storage device."""


def layout_record(layout):
    """Stable fields of the layout of a storage (see
    mtda.client.Client.storage_layout())."""
    return {'format': layout.get('format'), 'size': layout.get('size'),
            'table': layout.get('table'), 'fstype': layout.get('fstype'),
            'label': layout.get('label'),
            'partitions': [{'number': p['number'], 'size': p['size'],
                            'fstype': p.get('fstype'),
                            'label': p.get('label')}
                           for p in layout.get('partitions') or []]}


def _layout_size(row):
    layout = row['layout']
    return human_bytes(layout['size'] or 0) if layout else None


def _layout_partitions(row):
    """Partitions (or file system) of the layout of a storage list row."""
    layout = row['layout']
    if not layout:
        return None
    parts = layout['partitions']
    if parts:
        details = ", ".join(f"p{p['number']}: {human_bytes(p['size'])}"
                            for p in parts)
        return f"{len(parts)} ({details})"
    if layout['fstype']:
        label = f" ({layout['label']})" if layout['label'] else ''
        return f"none ({layout['fstype']}{label})"
    return "none"


@storage_group.command('list', json_output=True)
@pass_context
def storage_list(ctx):
    """List the storages (the default one is marked with '*'), whether they
    may be used while the target is on (hotplug) and follow the target
    power."""
    client = ctx.client
    rows = []
    for name, driver, default, _, hotplug, follow in \
            client.storage_list(details=True):
        attached = 'unknown'
        try:
            status, _, _ = client.storage_status(name=name)
            if status:
                attached = status.lower()
        except Exception:
            pass
        layout = None
        if attached == 'host':
            try:
                layout = layout_record(client.storage_layout(name=name))
            except Exception:
                pass
        rows.append({'name': name, 'driver': driver or None,
                     'default': bool(default), 'hotplug': bool(hotplug),
                     'follow': bool(follow), 'attached': attached,
                     'layout': layout})
    ctx.output.table([('name', 'NAME'), ('driver', 'DRIVER'),
                      ('hotplug', 'HOTPLUG',
                       lambda row: 'yes' if row['hotplug'] else 'no'),
                      ('follow', 'FOLLOW',
                       lambda row: 'yes' if row['follow'] else 'no'),
                      ('attached', 'ATTACHED'),
                      ('size', 'SIZE', _layout_size),
                      ('partitions', 'PARTITIONS', _layout_partitions)],
                     rows, mark='default')
    return 0


def _info_text(layout):
    fields = [('Format', layout['format']),
              ('Size', human_bytes(layout['size']))]
    if layout['partitions']:
        fields.append(('Partitions', layout['table'] or 'unknown'))
    elif layout['fstype']:
        label = f" ({layout['label']})" if layout['label'] else ''
        fields.append(('File system', f"{layout['fstype']}{label}"))
    else:
        fields.append(('Partitions', 'none'))
    lines = aligned(fields, width=len('File system'))
    for p in layout['partitions']:
        fstype = p['fstype'] or '-'
        label = p['label'] or ''
        size = human_bytes(p['size'])
        lines.append(f"  p{p['number']:<3} {size:>10}  {fstype:<8} "
                     f"{label}".rstrip())
    return lines


@storage_group.command('info', json_output=True)
@storage_option
@pass_context
def storage_info(ctx, name):
    """Print the format, partitions and file systems of the shared storage
    device (attached to the host)."""
    layout = layout_record(ctx.client.storage_layout(name=name))
    ctx.output.record(layout, _info_text)
    return 0


def _attach(status, failure):
    if status is False:
        raise CliError(failure)
    return 0


@storage_group.command('host')
@storage_option
@pass_context
def storage_host(ctx, name):
    """Attach the shared storage device to the host."""
    return _attach(ctx.client.storage_to_host(name=name),
                   'failed to connect the shared storage device to the '
                   'host!')


@storage_group.command('target')
@storage_option
@pass_context
def storage_target(ctx, name):
    """Attach the shared storage device to the target."""
    return _attach(ctx.client.storage_to_target(name=name),
                   'failed to connect the shared storage device to the '
                   'target!')


@storage_group.command('commit')
@storage_option
@pass_context
def storage_commit(ctx, name):
    """Commit changes made to shared storage device."""
    return _attach(ctx.client.storage_commit(name=name),
                   'could not commit changes made to shared storage!')


@storage_group.command('rollback')
@storage_option
@pass_context
def storage_rollback(ctx, name):
    """Rollback changes made to shared storage device."""
    return _attach(ctx.client.storage_rollback(name=name),
                   'could not rollback changes made to shared storage!')


@storage_group.command('write')
@click.argument('image', type=click.Path())
@storage_option
@pass_context
def storage_write(ctx, image, name):
    """Write an image to the shared storage device."""
    client = ctx.client
    screen = ProgressOutput(os.path.basename(image))
    try:
        client.console_remote(ctx.agent, screen, names=[])
        client.storage_write_image(image, name=name)
        ctx.output.text('')
    except Exception as e:
        msg = getattr(e, 'msg', None) or describe(e) or str(e)
        raise CliError(f"\n'storage write' failed! ({msg})")
    finally:
        client.console_remote(None, None)
    return 0


@storage_group.command('copy')
@click.argument('source', metavar='SRC')
@click.argument('destination', metavar='DST')
@click.option('--owner', metavar='USER', default=None,
              help='Owner of the copy on the storage (name or id; kept when '
                   'a file is overwritten, root for new files by default)')
@click.option('--group', metavar='GROUP', default=None,
              help='Group of the copy on the storage (name or id; kept when '
                   'a file is overwritten, root for new files by default)')
@click.option('--perms', metavar='MODE', default=None,
              help='Permissions of the copy on the storage (octal; kept when '
                   'a file is overwritten, 0644 for new files by default)')
@storage_option
@pass_context
def storage_copy(ctx, source, destination, owner, group, perms, name):
    """Copy a file from/to a shared storage device (or between storages).

    \b
    Files of storages are given as [<storage>]:[p<N>:]<path>, e.g.
      :p1:/boot/vmlinuz   partition 1 of the default storage (or of -n)
      data:p2:/etc/fstab  partition 2 of the 'data' storage
      :/file              an unpartitioned storage
    Local files with colons may be given as ./a:b. Files are copied into
    the destination if it is a directory.
    """
    try:
        copy, size = ctx.client.storage_copy(
            source, destination, owner=owner, group=group, perms=perms,
            name=name)
    except (OSError, ValueError) as e:
        raise CliError(f"'storage copy' failed! ({e})")
    ctx.output.text(f"{source} -> {copy} ({human_bytes(size)})")
    return 0
