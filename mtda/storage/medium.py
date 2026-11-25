# ---------------------------------------------------------------------------
# Medium of a shared storage
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import json
import os
import stat
import subprocess

# Local imports
from mtda import commands
from mtda.blockdev import Layout, Partition, inspect  # noqa: F401

FORMATS = ('raw', 'qcow2')


def is_block_device(path):
    try:
        return stat.S_ISBLK(os.stat(path).st_mode)
    except OSError:
        return False


def image_info(path):
    """qemu-img info of the image at path (the image may be in use)."""
    cmd = ['qemu-img', 'info', '--force-share', '--output=json', path]
    try:
        output = commands.check_output(cmd, text=True,
                                       stderr=subprocess.PIPE)
        return json.loads(output)
    except (subprocess.CalledProcessError, json.JSONDecodeError) as e:
        raise RuntimeError(f"could not inspect '{path}': {e}") from e


def detect_format(path):
    """Format of the medium at path: block devices are raw, the format of
    image files is read with qemu-img."""
    if is_block_device(path):
        return 'raw'
    fmt = image_info(path).get('format')
    if fmt not in FORMATS:
        raise RuntimeError(f"'{path}' has unsupported format '{fmt}' "
                           f"(supported: {', '.join(FORMATS)})")
    return fmt


class Medium:
    """What a shared storage holds when it is attached to the host: a
    block device (raw) or an image file (raw or qcow2). Drivers return it
    from medium(); the storage service writes, mounts, exports and
    inspects it with qemu-nbd whatever its format, so copy-on-write
    images are never written as raw data."""

    def __init__(self, path, format=None, readonly=False):
        self.path = path
        self.format = format or detect_format(path)
        if self.format not in FORMATS:
            raise ValueError(f"unsupported format '{self.format}'")
        self.readonly = readonly

    @property
    def is_block_device(self):
        return is_block_device(self.path)

    def __eq__(self, other):
        return isinstance(other, Medium) and vars(self) == vars(other)

    def __repr__(self):
        return (f'Medium({self.path!r}, {self.format!r}, '
                f'readonly={self.readonly})')
