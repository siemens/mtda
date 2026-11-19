# ---------------------------------------------------------------------------
# Mount points of the shared storages on the agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import os

# Local imports
import mtda.constants as CONSTS
from mtda.blockdev import Mounts, mount, umount  # noqa: F401


def media_dir():
    """Directory holding the mount points of the storages: /media/mtda
    (/run/user/<uid>/mtda when not run as root)."""
    if os.geteuid() == 0:
        return os.path.join('/media', 'mtda')
    return os.path.join('/run', 'user', str(os.getuid()), 'mtda')


def base_dir(name):
    """Directory where the partitions of the name storage are mounted:
    <media>/storage for the default storage, <media>/storage-<name> for
    the others."""
    return os.path.join(media_dir(),
                        f'storage{CONSTS.storage_suffix(name)}')


def storage_mounts(name):
    """Mounts of the partitions of the name storage (storage mount)."""
    return Mounts(base_dir(name))


def copy_mounts(name):
    """Mounts of the partitions of the name storage while files are
    copied (storage copy)."""
    return Mounts(os.path.join(CONSTS.STORAGE.RUN_DIR, 'copy',
                               f'storage{CONSTS.storage_suffix(name)}'))
