# ---------------------------------------------------------------------------
# Block device helpers
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# Inspection and mounting of the block devices a shared storage is
# connected to: the NBD devices of the agent (storage mount --on-agent,
# storage copy) and of the clients (storage mount).

# System imports
import json
import os
import pwd
import re
import stat
import subprocess
import time

# Local imports
from mtda import commands


class Partition:
    """A partition (number > 0) or the whole device (number 0, when it
    holds a file system without partition table)."""

    def __init__(self, number, path=None, size=0, fstype=None, label=None):
        self.number = number
        self.path = path
        self.size = size
        self.fstype = fstype or None
        self.label = label or None

    @property
    def name(self):
        """Name of the partition in commands and mount points ("p<N>",
        "disk" for the whole device)."""
        return f'p{self.number}' if self.number else 'disk'

    def __eq__(self, other):
        return isinstance(other, Partition) and vars(self) == vars(other)

    def __repr__(self):
        return f'Partition({vars(self)})'


class Layout:
    """Partition table and file systems of a block device."""

    def __init__(self, size=0, table=None, fstype=None, label=None,
                 partitions=None):
        self.size = size
        self.table = table or None
        self.fstype = fstype or None
        self.label = label or None
        self.partitions = sorted(partitions or [], key=lambda p: p.number)

    def partition(self, number):
        for part in self.partitions:
            if part.number == number:
                return part
        return None

    def filesystems(self, number=None):
        """File systems to mount: the number partition, every partition
        holding a file system if None (the whole device if it has no
        partition table)."""
        if number is not None:
            if number == 0:
                if self.fstype:
                    return [Partition(0, None, self.size, self.fstype,
                                      self.label)]
                if self.partitions:
                    raise RuntimeError('the medium is partitioned, select '
                                       'a partition (p<N>)')
                raise RuntimeError('no file system found')
            part = self.partition(number)
            if part is None:
                raise RuntimeError(f'partition {number} not found')
            if part.fstype is None:
                raise RuntimeError(f'no file system found on partition '
                                   f'{number}')
            return [part]
        if self.partitions:
            result = [part for part in self.partitions if part.fstype]
        elif self.fstype:
            result = [Partition(0, None, self.size, self.fstype, self.label)]
        else:
            result = []
        if not result:
            raise RuntimeError('no file system found')
        return result


def part_number(part):
    """Partition number from "p<N>", "<N>" or N; None for None (or "")
    and 0 for the whole device ("disk")."""
    if part is None or part == '':
        return None
    if isinstance(part, int):
        number = part
    else:
        part = str(part).strip().lower()
        if part == 'disk':
            return 0
        match = re.fullmatch(r'p?(\d+)', part)
        if match is None:
            raise ValueError(f"invalid partition '{part}' (expected p<N>)")
        number = int(match.group(1))
    if number < 0:
        raise ValueError(f"invalid partition '{part}'")
    return number


def _number(parent, child):
    """Number of the child partition from its name (sda1, nbd0p1...)."""
    suffix = child[len(parent):] if child.startswith(parent) else child
    match = re.search(r'(\d+)$', suffix)
    return int(match.group(1)) if match else None


def settle():
    """Wait for udev to process the events of new block devices (best
    effort, udev may not be running)."""
    try:
        commands.run(['udevadm', 'settle', '--timeout=10'],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass


def inspect(device):
    """Layout of device (lsblk)."""
    cmd = ['lsblk', '--json', '--bytes', '--output',
           'NAME,PATH,TYPE,SIZE,FSTYPE,LABEL,PTTYPE', device]
    output = commands.check_output(cmd, text=True)
    return parse_lsblk(output)


def parse_lsblk(output):
    """Layout from the JSON output of lsblk."""
    devices = json.loads(output).get('blockdevices') or []
    if not devices:
        raise RuntimeError('block device not found')
    dev = devices[0]
    parts = []
    for child in dev.get('children') or []:
        if child.get('type') not in (None, 'part'):
            continue
        number = _number(dev['name'], child['name'])
        if number is None:
            continue
        parts.append(Partition(number, child.get('path'),
                               int(child.get('size') or 0),
                               child.get('fstype'), child.get('label')))
    return Layout(int(dev.get('size') or 0), dev.get('pttype'),
                  dev.get('fstype') if not parts else None,
                  dev.get('label') if not parts else None, parts)


def partition_path(device, number):
    """Path of the number partition of device (the device for 0)."""
    if not number:
        return device
    if device[-1:].isdigit():
        return f'{device}p{number}'
    return f'{device}{number}'


def wait_for(path, timeout=10):
    """Wait for path to appear, returns whether it did."""
    deadline = time.monotonic() + timeout
    while not os.path.exists(path):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


# -- NBD devices ------------------------------------------------------------

# partitions of each NBD device (module parameter)
NBD_MAX_PART = 16
SYSFS = '/sys'


def nbd_max_part():
    """max_part parameter of the loaded nbd module (None if unknown)."""
    path = os.path.join(SYSFS, 'module', 'nbd', 'parameters', 'max_part')
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def load_nbd_module():
    """Load the nbd kernel module with partition support if needed: a
    module loaded without it (max_part=0) is reloaded unless one of its
    devices is connected."""
    if os.path.exists(os.path.join(SYSFS, 'module', 'nbd')):
        if nbd_max_part() != 0:
            return
        if any(nbd_in_use(name) for name in nbd_devices()):
            raise RuntimeError(
                'the nbd kernel module was loaded without partition support '
                '(max_part=0) and is in use: disconnect its devices and run '
                f'"modprobe -r nbd && modprobe nbd max_part={NBD_MAX_PART}"')
        _modprobe('-r', 'nbd')
    _modprobe('nbd', f'max_part={NBD_MAX_PART}')


def _modprobe(*args):
    try:
        commands.check_call(['modprobe', *args])
    except (OSError, subprocess.CalledProcessError) as e:
        raise RuntimeError(f'could not load the nbd kernel module: {e}') \
            from e


def flush(device):
    """Write the cached data of device (best effort)."""
    try:
        fd = os.open(device, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def nbd_devices():
    """Names of the NBD devices (nbd0, nbd1...)."""
    path = os.path.join(SYSFS, 'block')
    try:
        names = [n for n in os.listdir(path) if re.fullmatch(r'nbd\d+', n)]
    except OSError:
        names = []
    return sorted(names, key=lambda n: int(n[3:]))


def nbd_size(name):
    """Size of the name NBD device (in sectors, 0 if not connected)."""
    try:
        with open(os.path.join(SYSFS, 'block', name, 'size')) as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def nbd_in_use(name):
    """Whether the name NBD device is connected."""
    if os.path.exists(os.path.join(SYSFS, 'block', name, 'pid')):
        return True
    return nbd_size(name) > 0


def free_nbd_device():
    """Path of a NBD device that is not connected, None if there is
    none."""
    for name in nbd_devices():
        if not nbd_in_use(name):
            return f'/dev/{name}'
    return None


def wait_for_nbd(device, timeout=10):
    """Wait for device to be connected and its partitions to be known,
    returns whether it was connected in time."""
    name = os.path.basename(device)
    deadline = time.monotonic() + timeout
    while nbd_size(name) == 0:
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    settle()
    return True


def resolve_user(user):
    """UID of user (a user name or UID, $SUDO_USER if empty)."""
    if user == '':
        user = os.environ.get('SUDO_USER') or ''
        if not user:
            raise RuntimeError('no user given for --user and $SUDO_USER is '
                               'not set')
    if isinstance(user, int):
        return user
    if str(user).isdigit():
        return int(user)
    try:
        return pwd.getpwnam(user).pw_uid
    except KeyError:
        raise RuntimeError(f"unknown user '{user}'") from None


def set_owner(device, layout, uid):
    """Give ownership of device and its partitions to uid, returns their
    previous ownership ({path: [uid, gid, mode]}) to be passed to
    restore_owner()."""
    paths = [device] + [p.path or partition_path(device, p.number)
                        for p in (layout.partitions if layout else [])]
    previous = {}
    for path in paths:
        if path != device and not wait_for(path, timeout=5):
            raise RuntimeError(f'{path} not found')
        st = os.stat(path)
        previous[path] = [st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)]
        os.chown(path, uid, -1)
    return previous


def restore_owner(previous):
    """Restore the ownership returned by set_owner() (best effort,
    partition nodes may already be gone)."""
    for path, (uid, gid, mode) in (previous or {}).items():
        try:
            os.chown(path, uid, gid)
            os.chmod(path, mode)
        except OSError:
            pass


def mount(device, mountpoint, readonly=False):
    """Mount device on mountpoint (created if needed), returns whether
    mountpoint was created."""
    created = not os.path.isdir(mountpoint)
    os.makedirs(mountpoint, mode=0o755, exist_ok=True)
    if os.path.ismount(mountpoint):
        raise RuntimeError(f'{mountpoint} is already a mount point')
    cmd = ['mount']
    if readonly:
        cmd += ['-o', 'ro']
    cmd += [device, mountpoint]
    result = commands.run(cmd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True)
    if result.returncode != 0:
        if created:
            try:
                os.rmdir(mountpoint)
            except OSError:
                pass
        reason = result.stderr.strip() or f'exit status {result.returncode}'
        raise RuntimeError(f'could not mount {device} on {mountpoint}: '
                           f'{reason}')
    return created


def umount(mountpoint, lazy=False, remove=True):
    """Unmount mountpoint (if mounted) and remove it (if remove), returns
    whether it is no longer mounted."""
    result = True
    if os.path.ismount(mountpoint):
        cmd = ['umount']
        if lazy:
            cmd.append('-l')
        cmd.append(mountpoint)
        result = commands.run(cmd, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL).returncode == 0
    if result and remove:
        try:
            os.rmdir(mountpoint)
        except OSError:
            pass
    return result


# seconds between attempts to unmount a busy file system
UMOUNT_INTERVAL = 0.5


def sync_fs(mountpoint, timeout=60):
    """Write the cached data of the file system mounted on mountpoint."""
    try:
        commands.run(['sync', '-f', mountpoint], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        pass


def umount_wait(mountpoint, timeout=0, remove=True):
    """Unmount mountpoint once its data was written, retrying for timeout
    seconds while its file system is busy. Returns whether it is no longer
    mounted."""
    if os.path.ismount(mountpoint):
        sync_fs(mountpoint)
    deadline = time.monotonic() + timeout
    while not umount(mountpoint, remove=remove):
        if time.monotonic() >= deadline:
            return False
        time.sleep(UMOUNT_INTERVAL)
    return True


def umount_safely(mountpoint, timeout=0, remove=True):
    """Unmount mountpoint (see umount_wait()), lazily if its file system
    is still busy after timeout seconds. Returns whether it was unmounted
    lazily: what is written to it afterwards is lost once its device is
    disconnected."""
    if umount_wait(mountpoint, timeout, remove):
        return False
    umount(mountpoint, lazy=True, remove=remove)
    return True


PROC_MOUNTS = '/proc/self/mounts'


def mounts_of(device):
    """Mount points of device and of its partitions, deepest first."""
    try:
        with open(PROC_MOUNTS) as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    result = []
    for line in lines:
        fields = line.split()
        if len(fields) < 2:
            continue
        source = fields[0]
        if source == device or (source.startswith(device) and
                                re.fullmatch(r'p?\d+', source[len(device):])):
            result.append(re.sub(r'\\([0-7]{3})',
                                 lambda m: chr(int(m.group(1), 8)),
                                 fields[1]))
    return sorted(result, reverse=True)


class Mounts:
    """File systems of a block device mounted below a base directory:
    partition N on <base>/p<N>, the whole device on <base>/disk."""

    def __init__(self, base):
        self.base = base
        # mount points by partition number
        self.points = {}
        # mount points created by mount()
        self._created = set()
        self._base_created = False

    def mountpoint(self, number):
        return os.path.join(self.base, Partition(number).name)

    def mount(self, device, layout, part=None, readonly=False,
              mountpoint=None):
        """Mount the part partition of device (every file system if None,
        see Layout.filesystems()), on mountpoint if given and a single
        file system is mounted (below mountpoint otherwise). Returns the
        mount points, partitions already mounted are not mounted
        again."""
        number = part_number(part)
        filesystems = layout.filesystems(number)
        exact = mountpoint is not None and len(filesystems) == 1
        if mountpoint is not None and not exact:
            self.base = mountpoint
        if not self.points:
            self._base_created = not os.path.isdir(self.base)
        result = []
        for fs in filesystems:
            if fs.number in self.points:
                result.append(self.points[fs.number])
                continue
            path = mountpoint if exact else self.mountpoint(fs.number)
            device_path = partition_path(device, fs.number)
            if not wait_for(device_path, timeout=5):
                raise RuntimeError(f'{device_path} not found')
            if mount(device_path, path, readonly):
                self._created.add(path)
            self.points[fs.number] = path
            result.append(path)
        return result

    def path(self, number):
        """Mount point of the number partition, None if not mounted."""
        return self.points.get(number)

    def release(self, timeout=0):
        """Unmount everything (see umount_safely()): file systems still
        busy after timeout seconds are unmounted lazily. Returns their
        mount points."""
        deadline = time.monotonic() + timeout
        lazy = []
        for number in sorted(self.points, reverse=True):
            path = self.points.pop(number)
            remove = path in self._created
            self._created.discard(path)
            if umount_safely(path, max(0, deadline - time.monotonic()),
                             remove):
                lazy.append(path)
        if self._base_created:
            try:
                os.rmdir(self.base)
            except OSError:
                pass
        return lazy
