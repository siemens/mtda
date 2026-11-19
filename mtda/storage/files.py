# ---------------------------------------------------------------------------
# Files of the shared storages (storage copy)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import grp
import os
import pwd
import stat
import tempfile

# mode of the files created on a storage (unless specified)
DEFAULT_PERMS = 0o644
# largest number of symbolic links followed to resolve a path
MAX_LINKS = 40


def resolve(root, path):
    """Path of path on the file system mounted on root: symbolic links
    (absolute ones being relative to root) and ".." are resolved within
    the file system, they may not lead out of it."""
    root = os.path.realpath(root)
    pending = [p for p in path.split('/') if p not in ('', '.')]
    resolved = []
    links = 0
    while pending:
        part = pending.pop(0)
        if part == '..':
            if resolved:
                resolved.pop()
            continue
        current = os.path.join(root, *resolved, part)
        if os.path.islink(current):
            links += 1
            if links > MAX_LINKS:
                raise OSError(f'{path}: too many levels of symbolic links')
            target = os.readlink(current)
            if target.startswith('/'):
                resolved = []
            pending = [p for p in target.split('/')
                       if p not in ('', '.')] + pending
            continue
        resolved.append(part)
    return os.path.join(root, *resolved)


def relative(root, path):
    """Path of path (resolved, see resolve()) on the file system mounted on
    root."""
    rel = os.path.relpath(path, os.path.realpath(root))
    return '/' if rel == '.' else '/' + rel


def _lookup(root, db, name, field, local):
    """Id of name from the db file (passwd or group) of the file system
    mounted on root, from the host (local()) if the file system has
    none."""
    if name.isdigit():
        return int(name)
    path = os.path.join(root, 'etc', db)
    if os.path.isfile(path):
        with open(path, errors='replace') as f:
            for line in f:
                fields = line.rstrip('\n').split(':')
                if len(fields) > 2 and fields[0] == name:
                    return int(fields[2])
        raise ValueError(f"unknown {field} '{name}' (/etc/{db} of the "
                         'partition)')
    try:
        return local(name)
    except KeyError:
        raise ValueError(f"unknown {field} '{name}'") from None


def uid(root, owner):
    """Id of the owner user (name or number) on the file system mounted
    on root."""
    return _lookup(root, 'passwd', owner, 'user',
                   lambda name: pwd.getpwnam(name).pw_uid)


def gid(root, group):
    """Id of the group (name or number) on the file system mounted on
    root."""
    return _lookup(root, 'group', group, 'group',
                   lambda name: grp.getgrnam(name).gr_gid)


def parse_perms(perms):
    """Mode from an octal string (e.g. "0755")."""
    try:
        mode = int(perms, 8)
    except (TypeError, ValueError):
        mode = -1
    if not 0 <= mode <= 0o7777:
        raise ValueError(f"invalid permissions '{perms}' (expected an octal "
                         'mode such as 0644)')
    return mode


def destination(root, path, name=None):
    """Path of the file to write path to on the file system mounted on
    root: in the path directory (named name) if it is one."""
    if not path.strip('/'):
        if name is None:
            raise IsADirectoryError(f'{path or "/"}: is a directory')
        path = name
    dst = resolve(root, path)
    if os.path.isdir(dst):
        if name is None:
            raise IsADirectoryError(f'{path}: is a directory')
        dst = resolve(root, os.path.join(path, os.path.basename(name)))
        if os.path.isdir(dst):
            raise IsADirectoryError(f'{path}: is a directory')
    if not os.path.isdir(os.path.dirname(dst)):
        raise FileNotFoundError(f'{os.path.dirname(path) or "/"}: no such '
                                'directory')
    return dst


def _set_attributes(fd, owner, mode):
    """Set the owner (uid, gid) and mode of fd if they differ, each value
    being (value, requested): failures to set values that were not
    requested are ignored (e.g. file systems such as vfat may not support
    them)."""
    st = os.fstat(fd)
    (uid_, uid_requested), (gid_, gid_requested) = owner
    try:
        if (uid_ is not None and uid_ != st.st_uid) or \
                (gid_ is not None and gid_ != st.st_gid):
            os.fchown(fd, -1 if uid_ is None else uid_,
                      -1 if gid_ is None else gid_)
    except OSError:
        if uid_requested or gid_requested:
            raise
    mode, mode_requested = mode
    try:
        if mode != stat.S_IMODE(os.fstat(fd).st_mode):
            os.fchmod(fd, mode)
    except OSError:
        if mode_requested:
            raise


def write(root, dst, chunks, size=None, owner=None, group=None, perms=None):
    """Write the data of chunks (bytes) to dst (see destination()), returns
    the number of bytes written. The data is written to a temporary file
    replacing dst once complete, so dst is left unchanged if the transfer
    fails. Existing files keep their owner, group and permissions (not
    their hard links, extended attributes or security labels); new files
    are owned by root:root with mode 0644. owner, group and perms override
    them."""
    uid_ = uid(root, owner) if owner else None
    gid_ = gid(root, group) if group else None
    mode = parse_perms(perms) if perms else None
    if os.path.exists(dst):
        st = os.stat(dst)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f'{dst}: not a regular file')
        inherited = st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)
    elif os.geteuid() == 0:
        inherited = 0, 0, DEFAULT_PERMS
    else:
        inherited = None, None, DEFAULT_PERMS

    directory, name = os.path.split(dst)
    fd, tmp = tempfile.mkstemp(prefix=f'.{name}.', suffix='.mtda',
                               dir=directory)
    written = 0
    try:
        with os.fdopen(fd, 'wb') as f:
            for chunk in chunks:
                f.write(chunk)
                written += len(chunk)
            if size is not None and written != size:
                raise OSError(f'incomplete transfer ({written} of {size} '
                              'bytes received)')
            f.flush()
            _set_attributes(
                f.fileno(),
                ((inherited[0] if uid_ is None else uid_, uid_ is not None),
                 (inherited[1] if gid_ is None else gid_, gid_ is not None)),
                (inherited[2] if mode is None else mode, mode is not None))
            os.fsync(f.fileno())
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise

    try:
        dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    except OSError:
        pass
    return written


def source(root, path):
    """Path of the file to read path from on the file system mounted on
    root."""
    src = resolve(root, path)
    if os.path.isdir(src):
        raise IsADirectoryError(f'{path}: is a directory')
    if not os.path.exists(src):
        raise FileNotFoundError(f'{path}: no such file')
    if not stat.S_ISREG(os.stat(src).st_mode):
        raise OSError(f'{path}: not a regular file')
    return src
