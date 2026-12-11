# ---------------------------------------------------------------------------
# Storage service of the MTDA agent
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
import threading

# Local imports
import mtda.constants as CONSTS
from mtda.exceptions import MissingCowDeviceError, PowerError
from mtda.blockdev import part_number
from mtda.services import InstanceService
from mtda.storage import files
from mtda.storage.mounts import copy_mounts, storage_mounts
from mtda.storage.nbd import NbdAttachment, NbdExport


class AgentMount:
    """The storage attached to a NBD device of the agent: the attachment,
    the layout of the medium and the partitions mounted (see
    StorageService.mount() and _copy_mount())."""

    def __init__(self):
        self.attachment = None
        self.layout = None
        self.mounts = None


class ExportTunnel:
    """Agent end of the NBD tunnel of an export: the connection to the
    qemu-nbd serving the storage, the NBD traffic of the client is relayed
    through (see MtdaServicer.StorageNbd). The export is stopped once the
    tunnel is closed."""

    def __init__(self, export, sock, ping_fn):
        self.export = export
        self.socket = sock
        self._ping = ping_fn
        self._closed = False

    def ping(self):
        """Record activity of the session using the export."""
        self._ping()

    def close(self):
        """Close the connection to qemu-nbd and stop the export
        (idempotent)."""
        if self._closed:
            return
        self._closed = True
        try:
            self.socket.close()
        except OSError:
            pass
        self.export.stop()


class CopySource:
    """File read from a storage (see StorageService.copy_from()): its
    size and data (iterate), the storage is released once closed."""

    def __init__(self, path, done):
        self.path = path
        self._file = open(path, 'rb')
        self.size = os.fstat(self._file.fileno()).st_size
        self._done = done

    def __iter__(self):
        return iter(lambda: self._file.read(CONSTS.WRITER.READ_SIZE), b'')

    def close(self):
        if self._done is not None:
            self._file.close()
            done, self._done = self._done, None
            done()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()


class ImageWrite:
    """An image being written to a storage for session (see
    StorageService.begin_write()): its data is pushed to the stream of
    the writer, done is set once the write ended (ok, reason: why it
    failed, written: the bytes processed by the writer)."""

    def __init__(self, session, stream=None):
        self.session = session
        self.stream = stream
        self.done = threading.Event()
        self.ok = None
        self.reason = None
        self.written = 0
        # whether the storage was closed once the write ended
        self.closed = False

    def push(self, data):
        """Write data (bytes) to the image, an empty chunk is ignored
        (see end()). Blocks while the writer is behind, raises OSError
        once the write ended."""
        if not data:
            return
        self._push(data)

    def end(self):
        """The image is complete: the writer ends once it wrote what was
        pushed (see wait()). Raises OSError if the write already ended."""
        self._push(b'')

    def _push(self, data):
        if self.done.is_set() or self.stream is None:
            raise OSError('image write ended')
        self.stream.push(data)

    def wait(self, timeout=None):
        """Wait for the end of the write: returns (ok, reason), None if it
        did not end within timeout seconds."""
        if not self.done.wait(timeout):
            return None
        return self.ok, self.reason

    def _finish(self, ok, reason=None, written=None):
        """Record the end of the write (the first one only)."""
        if self.done.is_set():
            return
        self.ok = bool(ok)
        self.reason = None if ok else (reason or None)
        if written is not None:
            self.written = written
        self.done.set()


class StorageService(InstanceService):
    """A shared storage device, named after its configuration section
    ("<name>" for [storage.<name>], "default" for the default storage): swaps it
    between the host and the target, lets sessions use it (write images
    to it, mount it, export it, copy files...) and publishes its events
    (STORAGE <name> HOST|TARGET, OPENED, WRITING, INITIALIZED/CORRUPTED).

    The storage has no holder and is not locked: the agent does not
    arbitrate its use between sessions. Sessions wanting exclusive use of
    the target (and of its storages) lock the target (see
    mtda.grpc.gate): the calls of the other sessions are then cancelled,
    their exports included. Sessions using the storage concurrently get
    concurrent driver calls.

    A storage following the target (see the "follow" setting, the
    default) is attached to the target before the target is powered on
    and switched back to the host after it was powered off (by MTDA, but
    not by the power off of the start of the agent); a storage not
    following it is left where it is. A storage that cannot be hotplugged
    (see the "hotplug" setting) may only be used while the target is off:
    its operations fail otherwise (see _check_power()), the mount of the
    agent is unmounted and the write of an image stopped before the
    target is powered on, exports and copies in progress break. A storage
    that can be hotplugged may always be used.

    The partitions mounted on the agent (mount()) are shared by all the
    sessions, unmount() unmounts them. An export lives as long as its
    tunnel (see ExportTunnel). The service records where the storage is
    attached (location: ON_HOST, ON_TARGET or UNKNOWN).

    The service owns the write of an image: begin_write() starts it for
    its caller (an ImageWrite), it ends when the writer ends (the end of
    the image was written, the write failed or nothing was received for
    too long), when its caller ends it (end_write()) or when the storage
    is closed (close(), the stop of the agent, the storage given to the
    target): the storage is then closed, whether the client closes it or
    not. open(), write(), flush() and close() are the former API, on top
    of it."""

    kind = 'storage'
    event_kind = CONSTS.EVENTS.STORAGE

    def __init__(self, server, name, driver=None):
        super().__init__(server, name, driver)
        # where the storage is attached (see the location property)
        self._mutex = threading.Lock()
        self._location = CONSTS.STORAGE.UNKNOWN
        self.writer = None
        self._hotplug = None
        self._follow = True
        # whether the target was powered on or off by the agent since it
        # started: the power off of its start leaves the storage as is
        self._powered = False
        # the partitions mounted on the agent (an AgentMount), None if not
        # mounted: _mount_lock keeps two mount() calls from attaching the
        # storage twice
        self._mount = None
        self._mount_lock = threading.Lock()
        # the image being written (an ImageWrite) until the write ended or
        # the storage was closed: _write_lock serializes its start and end
        self._write = None
        self._write_lock = threading.Lock()
        if self.driver is not None:
            # progress of the writes of the driver
            self.driver.on_write = self.notify_write

    @property
    def location(self):
        """Where the storage is attached: ON_HOST, ON_TARGET or UNKNOWN."""
        with self._mutex:
            return self._location

    @location.setter
    def location(self, location):
        with self._mutex:
            self._location = location

    def inventory_state(self):
        return self.location

    def load_config(self, parser):
        self._hotplug = None
        self._follow = True
        if self.driver is None:
            return
        self.debug(3, "storage.load_config()")

        self._follow = parser.getboolean(self.section, 'follow',
                                         fallback=True)

        # may only enable hotplugging if the driver supports it
        hotplug = parser.getboolean(self.section, 'hotplug', fallback=None)
        if hotplug is True and self.driver.supports_hotplug() is not True:
            self.server.error('hotplug is not supported by the '
                              f'{self.driver.driver} storage [{self.section}]'
                              ', ignored')
            hotplug = None
        self._hotplug = hotplug

        from mtda.storage.writer import AsyncImageWriter
        self.writer = AsyncImageWriter(self.server, self.driver, service=self)

    def start(self):
        self._powered = False
        if self.driver is not None:
            status = self.driver.status()
            if status in (CONSTS.STORAGE.ON_HOST, CONSTS.STORAGE.ON_TARGET):
                self.location = status

    def stop(self):
        if self.driver is not None:
            self.unmount()
            self._close_driver()

    @classmethod
    def cleanup_leftovers(cls, server):
        """Release the NBD devices and exports left behind by an agent
        that did not stop properly (they keep the media locked)."""
        if os.geteuid() != 0:
            return
        from mtda.storage import nbd
        for leftover in nbd.cleanup():
            server.debug(1, f"server.start(): released {leftover} left "
                            "behind by a previous agent")

    def hotplug(self):
        """Whether the storage may be swapped while the target is on."""
        if self._hotplug is not None:
            return self._hotplug
        return (self.driver.supports_hotplug() is True and
                self.driver.hotplug_by_default() is True)

    def follow(self):
        """Whether the storage follows the target: attached to it before
        it is powered on, switched back to the host after it was powered
        off."""
        return self._follow

    def _check_power(self):
        """Raise RuntimeError if the storage may not be used: there is no
        storage device or it cannot be hotplugged and the target is not
        known to be off (or is being powered on or off)."""
        if self.driver is None:
            raise RuntimeError('no shared storage device')
        if self.hotplug():
            return
        state = self.server.state
        if state.power_status != CONSTS.POWER.OFF:
            raise RuntimeError('shared storage cannot be used while the '
                               'target is on')
        if state.power_busy:
            raise RuntimeError('shared storage cannot be used while the '
                               'target is being powered on or off')

    # -- target hooks --------------------------------------------------------

    def before_target_start(self):
        self._attach_before_start()
        super().before_target_start()

    def _attach_before_start(self):
        """Prepare the storage for the power on of the target: one that
        cannot be hotplugged is released by the agent (its mount unmounted,
        the write of an image stopped), one following the target is
        attached to it, others are left where they are. Raises PowerError
        if it could not be attached to the target."""
        if self.driver is None:
            return
        if not self.hotplug():
            self.unmount()
            self._close_driver()
        if not self.follow() or self.location == CONSTS.STORAGE.ON_TARGET:
            return
        if self._attach_to(CONSTS.STORAGE.ON_TARGET) is not True:
            raise PowerError(f'cannot power on: shared {self.what()} could '
                             'not be attached to the target')

    def after_target_stop(self):
        self._detach_after_stop()
        super().after_target_stop()

    def _detach_after_stop(self):
        """Switch a storage following the target back to the host once the
        target was powered off (not by the start of the agent: the storage
        is left where it was found), even if the target did not release
        it. Raises PowerError if it could not be."""
        if self.driver is None or not self.follow() or not self._powered:
            return
        if self.location == CONSTS.STORAGE.ON_HOST:
            return
        if self._attach_to(CONSTS.STORAGE.ON_HOST, force=True) is not True:
            raise PowerError(f'shared {self.what()} could not be switched '
                             'back to the host')

    def target_changed(self, status):
        # the power on or off by the agent ended (its start included)
        self._powered = True
        super().target_changed(status)

    def on_target_start(self):
        self._check_medium()
        super().on_target_start()

    def _check_medium(self):
        """Record where the storage is once what attaches it to the target
        was set up (e.g. the USB gadget installed, see
        StorageController.medium_attached()): not attached to the target
        if its medium could not be (the target is started without it),
        attached again once it could be."""
        attached = self.driver.medium_attached() \
            if self.driver is not None else None
        if attached is None:
            return
        location = self.location
        if attached is not True and location == CONSTS.STORAGE.ON_TARGET:
            self._set_location(CONSTS.STORAGE.UNKNOWN)
        elif attached is True and location == CONSTS.STORAGE.UNKNOWN:
            self._set_location(CONSTS.STORAGE.ON_TARGET)

    def _set_location(self, location):
        """Record the location of the storage, publish it if it changed to
        ON_HOST or ON_TARGET."""
        with self._mutex:
            changed = self._location != location
            self._location = location
        if changed and location in (CONSTS.STORAGE.ON_HOST,
                                    CONSTS.STORAGE.ON_TARGET):
            self.event(location)

    def _attach_to(self, location, force=False):
        """Attach the storage to location (ON_HOST or ON_TARGET) with its
        driver and record the outcome in the agent state: the location
        once attached, no change if the driver refused it, UNKNOWN if it
        raised (the exception is raised). With force, the storage is
        attached to the host even if the target (off) did not release it.
        Returns the result of the driver."""
        if location == CONSTS.STORAGE.ON_TARGET:
            self._close_driver()
            switch = self.driver.to_target
        elif force:
            switch = self.driver.force_to_host
        else:
            switch = self.driver.to_host
        try:
            result = switch()
        except BaseException as e:
            self._set_location(CONSTS.STORAGE.UNKNOWN)
            self.server.error(f'cannot switch {self.what()} to '
                              f'{location.lower()}: '
                              f'{str(e) or type(e).__name__}')
            raise
        if result is True:
            self._set_location(location)
        return result

    def _ensure_on_host(self):
        """Attach the storage to the host if it is not."""
        if self.location != CONSTS.STORAGE.ON_HOST:
            if self._attach_to(CONSTS.STORAGE.ON_HOST) is not True:
                raise RuntimeError('shared storage could not be attached to '
                                   'the host')

    # -- writes --------------------------------------------------------------

    def notify_write(self, size=0, seek=0, mapped=0):
        if self.writer:
            self.writer.notify_write(size=size, seek=seek, mapped=mapped)

    def write_finished(self, ok, reason=None):
        """Called by the writer (from its thread) once the write of the
        image ended: publishes INITIALIZED if ok, CORRUPTED [reason]
        otherwise, and closes the storage if the write was not closed yet
        (its outcome recorded, see ImageWrite.wait()). Never waits for the
        writer (the storage may be being closed, waiting for it)."""
        if ok:
            self.event(CONSTS.STORAGE.INITIALIZED)
        else:
            self.event(CONSTS.STORAGE.CORRUPTED, reason or "")
        with self._write_lock:
            if self._write is not None:
                self._release_write(ok, reason)

    def _release_write(self, ok, reason=None):
        """End the current write (with _write_lock held): the storage is
        closed, its bmap reset and the outcome recorded on the write.
        Returns whether the driver was closed."""
        write, self._write = self._write, None
        result = self._close_medium()
        self._reset_bmap()
        written = self.writer.written if self.writer is not None else None
        write.closed = result
        write._finish(ok, reason, written)
        return result

    def _reset_bmap(self):
        try:
            self.driver.setBmap(None)
        except Exception as e:
            self.server.error(f'bmap of {self.what()} could not be reset: '
                              f'{str(e) or type(e).__name__}')

    # -- operations ----------------------------------------------------------

    def compression(self, compression, session=None):
        self.debug(3, "storage.compression()")

        if self.driver is None:
            result = None
        else:
            result = self.writer.compression.value
            self.writer.compression = compression

        self.debug(3, f"storage.compression(): {result}")
        return result

    def bmap_dict(self, bmapDict, session=None):
        self.debug(3, "storage.bmap_dict()")

        result = None
        if self.driver is not None:
            self.driver.setBmap(bmapDict)
            result = True

        self.debug(3, f"storage.bmap_dict(): {result}")
        return result

    def _close_medium(self):
        """Close the driver (the image written to it), returns whether it
        was closed: the failure is reported, the write is over anyway."""
        try:
            result = self.driver.close() is True
        except Exception as e:
            self.server.error(f'{self.what()} could not be closed: '
                              f'{str(e) or type(e).__name__}')
            return False
        if not result:
            self.server.error(f'{self.what()} could not be closed')
        return result

    def _close_driver(self):
        """Stop the write of an image (aborted if not complete) and close
        the storage: the write is over even if the driver could not be
        closed, returns whether it was."""
        if self.writer is None:
            with self._write_lock:
                if self._write is not None:
                    return self._release_write(False, 'aborted')
                return self._close_medium()
        while True:
            # without the lock: the writer may end the write meanwhile
            self.writer.stop()
            with self._write_lock:
                if not self.writer.writing:
                    if self._write is not None:
                        return self._release_write(False, 'aborted')
                    return self._close_medium()
            # a write was started meanwhile: stopped as well

    def close(self, session=None):
        """Stop the write of an image (aborted if not complete) and close
        the storage, returns whether the driver was closed: the storage
        may be opened again either way."""
        self.debug(3, "storage.close()")

        self.ping(session)
        if self.driver is None:
            result = False
        else:
            result = self._close_driver()

        self.debug(3, f"storage.close(): {result}")
        return result

    def _change(self, what, change):
        """Commit or roll back the changes made to the storage."""
        if not hasattr(self.driver, what):
            raise NotImplementedError(f'{what} is not supported for '
                                      f'{self.driver.driver}')
        self._check_power()
        try:
            return change()
        except MissingCowDeviceError as e:
            raise OSError(str(e)) from e

    def commit(self, session=None):
        self.debug(3, "storage.commit()")

        self.ping(session)
        result = False
        if self.driver is not None:
            result = self._change('commit', lambda: self.driver.commit())

        self.debug(3, f"storage.commit(): {result}")
        return result

    def rollback(self, session=None):
        self.debug(3, "storage.rollback()")

        self.ping(session)
        result = False
        if self.driver is not None:
            result = self._change('rollback', lambda: self.driver.rollback())

        self.debug(3, f"storage.rollback(): {result}")
        return result

    def flush(self, size, session=None):
        """Wait for the end of the write of the image (size bytes were
        sent): returns whether it was written, raises RuntimeError with the
        reason if it failed for a known one."""
        self.debug(3, f"storage.flush({size})")

        self.ping(session)
        if self.driver is None:
            result = False
        else:
            result = self.writer.flush(size)
            if result is False and self.writer.fail_reason:
                raise RuntimeError(self.writer.fail_reason)

        self.debug(3, f"storage.flush(): {result}")
        return result

    def _attach(self, mount, readonly):
        """Connect the medium of the storage to a NBD device of the agent
        for mount (an AgentMount)."""
        medium = self.driver.medium()
        if medium is None:
            raise RuntimeError('the medium of the '
                               f'{self.driver.driver} storage cannot be '
                               'accessed')
        mount.attachment = NbdAttachment(medium, readonly)
        mount.attachment.attach()
        mount.layout = mount.attachment.layout()

    def _detach(self, mount):
        """Unmount the partitions mounted for mount (an AgentMount) and
        disconnect its NBD device."""
        if mount.mounts is not None:
            busy = mount.mounts.release(CONSTS.STORAGE.BUSY_TIMEOUT)
            mount.mounts = None
            if busy:
                self.server.error(f'{self.what()}: {", ".join(busy)} busy, '
                                  'unmounted lazily: data written to it from '
                                  'now on is lost')
        if mount.attachment is not None:
            attachment, mount.attachment = mount.attachment, None
            attachment.detach()

    def mount(self, part=None, readonly=False, session=None):
        """Mount the part partition of the storage on the agent (all of its
        file systems if None), returns the mount points. The storage is
        attached to the host if needed and stays mounted (for all the
        sessions) until it is unmounted (see unmount())."""
        self.debug(3, "storage.mount()")

        self.ping(session)
        self._check_power()
        with self._mount_lock:
            own = self._mount
            if own is not None:
                # mount other partitions
                if readonly is False and own.attachment.readonly:
                    raise RuntimeError('shared storage mounted read-only')
                result = own.mounts.mount(own.attachment.device, own.layout,
                                          part, readonly)
            else:
                self._ensure_on_host()
                own = AgentMount()
                try:
                    self._attach(own, readonly)
                    own.mounts = storage_mounts(self.name)
                    result = own.mounts.mount(own.attachment.device,
                                              own.layout, part, readonly)
                except BaseException:
                    self._detach(own)
                    raise
                self._mount = own

        self.debug(3, f"storage.mount(): {result}")
        return result

    def unmount(self, session=None):
        """Unmount the partitions of the storage mounted on the agent and
        disconnect its NBD device, returns whether it was mounted."""
        self.debug(3, "storage.unmount()")

        self.ping(session)
        with self._mount_lock:
            own, self._mount = self._mount, None
        if own is not None:
            self._detach(own)
        result = own is not None

        self.debug(3, f"storage.unmount(): {result}")
        return result

    def layout(self, session=None):
        """Format, partitions and file systems of the medium of the storage
        (attached to the host) as a dict."""
        self.debug(3, "storage.layout()")

        self.ping(session)
        self._check_power()
        own = self._mount
        if own is not None:
            medium, layout = own.attachment.medium, own.layout
        else:
            if self.location != CONSTS.STORAGE.ON_HOST:
                raise RuntimeError('shared storage not attached to host')
            medium = self.driver.medium()
            if medium is None:
                raise RuntimeError('the medium of the '
                                   f'{self.driver.driver} storage cannot '
                                   'be accessed')
            with NbdAttachment(medium, readonly=True) as attachment:
                layout = attachment.layout()

        result = {
            'format': medium.format,
            'size': layout.size,
            'table': layout.table,
            'fstype': layout.fstype,
            'label': layout.label,
            'partitions': [{'number': p.number, 'size': p.size,
                            'fstype': p.fstype, 'label': p.label}
                           for p in layout.partitions],
        }
        self.debug(3, f"storage.layout(): {result}")
        return result

    # -- copies --------------------------------------------------------------

    def _copy_mount(self, parts, readonly):
        """Mount the parts partitions (0 for an unpartitioned storage) to
        copy files: in the mount of the agent if there is one, else the
        storage is attached until the returned function is called. Returns
        the mount points (in the order of parts) and that function."""
        self._check_power()
        numbers = [part_number(part) or 0 for part in parts]
        with self._mount_lock:
            own = self._mount
            if own is not None:
                # copy to/from the partitions mounted on the agent
                if readonly is False and own.attachment.readonly:
                    raise RuntimeError('shared storage mounted read-only')
                paths = [own.mounts.path(number) or
                         own.mounts.mount(own.attachment.device, own.layout,
                                          number, own.attachment.readonly)[0]
                         for number in numbers]
                return paths, lambda: None

        self._ensure_on_host()
        mount = AgentMount()
        try:
            try:
                paths = self._copy_attach(mount, numbers, readonly, readonly)
            except RuntimeError:
                if not readonly:
                    raise
                # file systems needing recovery (e.g. a journal to replay)
                # cannot be mounted from a read-only device, even read-only
                self.debug(2, "storage.copy(): could not mount the storage "
                              "from a read-only device, retrying from a "
                              "writable one")
                self._detach(mount)
                paths = self._copy_attach(mount, numbers, False, True)
        except BaseException:
            self._detach(mount)
            raise

        def done():
            os.sync()
            self._detach(mount)
        return paths, done

    def _copy_attach(self, mount, numbers, readonly_device, readonly):
        """Attach the storage for mount and mount the numbers partitions,
        returns their mount points."""
        self._attach(mount, readonly_device)
        mount.mounts = copy_mounts(self.name)
        return [mount.mounts.mount(mount.attachment.device, mount.layout,
                                   number, readonly)[0]
                for number in numbers]

    def copy_to(self, part, path, chunks, size=None, name=None, owner=None,
                group=None, perms=None, session=None):
        """Write the data of chunks (bytes) to the path file of the part
        partition (an unpartitioned storage if None), named name in the
        path directory if it is one. The storage is attached to the host if
        needed. Returns the path of the file (on the partition) and the
        number of bytes written."""
        self.debug(3, "storage.copy_to()")

        self.ping(session)
        (root,), done = self._copy_mount([part], False)
        try:
            dst = files.destination(root, path, name)
            written = files.write(root, dst, chunks, size, owner, group,
                                  perms)
            result = files.relative(root, dst), written
        finally:
            done()

        self.debug(3, f"storage.copy_to(): {result}")
        return result

    def copy_from(self, part, path, session=None):
        """Read the path file of the part partition (an unpartitioned
        storage if None): returns a CopySource (the storage is used until
        it is closed)."""
        self.debug(3, "storage.copy_from()")

        self.ping(session)
        (root,), done = self._copy_mount([part], True)
        try:
            result = CopySource(files.source(root, path), done)
        except BaseException:
            done()
            raise

        self.debug(3, f"storage.copy_from(): {result.size}")
        return result

    def copy(self, src_part, src_path, dst_part, dst_path, owner=None,
             group=None, perms=None, session=None, source=None):
        """Copy the src_path file of the src_part partition of the storage
        (of the source storage service if given) to the dst_path file of
        its dst_part partition. Returns the path of the copy (on the
        partition) and its size."""
        self.debug(3, "storage.copy()")

        self.ping(session)
        if source is None or source is self:
            paths, done = self._copy_mount([src_part, dst_part], False)
            src_root, dst_root = paths
            dones = [done]
            try:
                src = files.source(src_root, src_path)
            except BaseException:
                done()
                raise
        else:
            self._check_power()
            (src_root,), src_done = source._copy_mount([src_part], True)
            dones = [src_done]
            try:
                src = files.source(src_root, src_path)
                (dst_root,), dst_done = self._copy_mount([dst_part], False)
                dones.insert(0, dst_done)
            except BaseException:
                src_done()
                raise
        try:
            dst = files.destination(dst_root, dst_path,
                                    os.path.basename(src))
            if os.path.exists(dst) and os.path.samefile(src, dst):
                raise ValueError(f'{src_path} and {dst_path} are the same '
                                 'file')
            with open(src, 'rb') as f:
                chunks = iter(lambda: f.read(CONSTS.WRITER.READ_SIZE), b'')
                written = files.write(dst_root, dst, chunks,
                                      os.fstat(f.fileno()).st_size, owner,
                                      group, perms)
            result = files.relative(dst_root, dst), written
        finally:
            for done in dones:
                done()

        self.debug(3, f"storage.copy(): {result}")
        return result

    @property
    def socket_path(self):
        """UNIX socket qemu-nbd serves the storage on when it is
        exported."""
        return os.path.join(CONSTS.STORAGE.RUN_DIR, 'nbd',
                            f'storage{CONSTS.storage_suffix(self.name)}.sock')

    def export(self, readonly=False, session=None):
        """Export the storage to session (storage mount --local): it is
        attached to the host if needed and served by qemu-nbd on a UNIX
        socket of the agent. Returns the ExportTunnel the NBD traffic of
        the client is relayed through; the export is stopped when the
        tunnel is closed."""
        self.debug(3, "storage.export()")

        self.ping(session)
        self._check_power()
        self._ensure_on_host()
        medium = self.driver.medium()
        if medium is None:
            raise RuntimeError('the medium of the '
                               f'{self.driver.driver} storage '
                               'cannot be accessed')
        export = NbdExport(medium, self.socket_path, readonly)
        try:
            export.start()
            result = ExportTunnel(export, export.connect(),
                                  lambda: self.ping(session))
        except BaseException:
            export.stop()
            raise

        self.debug(3, f"storage.export(): {result}")
        return result

    def open(self, size=0, session=None):
        """Open the storage (attached to the host if needed) to write an
        image to it for session, until it is closed (former API, see
        begin_write(): the compression and bmap set beforehand with
        compression() and bmap_dict() are kept)."""
        self.debug(3, 'storage.open()')

        self._begin_write(size, session)
        result = None

        self.debug(3, f'storage.open(): {result}')
        return result

    def begin_write(self, size, compression=None, bmap=None, session=None):
        """Start the write of an image of size bytes (0 if unknown) to the
        storage (attached to the host if needed) for session, compressed
        with compression (a CONSTS.IMAGE value, RAW if None) and written
        along bmap (a bmap dict, all the data if None). Returns the
        ImageWrite its data is pushed to: its caller ends it with
        end_write() once done with it (whether it ended or not). Raises
        RuntimeError if the storage is being written or may not be
        used."""
        self.debug(3, 'storage.begin_write()')

        if compression is None:
            compression = CONSTS.IMAGE.RAW
        result = self._begin_write(size, session, (compression, bmap))

        self.debug(3, f'storage.begin_write(): {result}')
        return result

    def _begin_write(self, size, session, settings=None):
        """Start the write of an image for session with settings
        (compression, bmap), the current ones if None."""
        self.ping(session)
        self._check_power()
        with self._write_lock:
            if self._write is not None:
                raise RuntimeError('shared storage already opened')
            self._ensure_on_host()
            try:
                self.driver.open()
            except Exception as e:
                self._close_medium()
                raise RuntimeError('shared storage could not be opened: '
                                   f'{e}') from e
            from mtda.storage.datastream import QueueDataStream
            write = ImageWrite(session, QueueDataStream())
            try:
                if settings is not None:
                    compression, bmap = settings
                    self.writer.compression = compression
                    self.driver.setBmap(bmap)
                self.event(CONSTS.STORAGE.OPENED,
                           '' if session is None else str(session))
                self._write = write
                self._start_writer(session, size, write.stream)
            except BaseException:
                self._write = None
                self._close_medium()
                if settings is not None:
                    self._reset_bmap()
                write._finish(False, 'aborted')
                raise
        return write

    def end_write(self, write):
        """End write (an ImageWrite of begin_write()): aborted if it is not
        complete, the storage closed and its bmap reset. Nothing is done
        if it already ended (a newer write is left as is). Returns whether
        the driver was closed by this call."""
        self.debug(3, 'storage.end_write()')

        result = False
        thread = None
        with self._write_lock:
            current = self._write is write
            if current and self.writer is not None:
                # the end of the image received from now on is not taken
                # for a complete write: the writer ends at once (or once
                # it wrote the chunk it is writing), a producer blocked in
                # push() gives up
                thread = self.writer.abort()
            elif current:
                result = self._release_write(False, 'aborted')
                current = False
        if current:
            # the writer releases the write once it ended
            if thread is not None and thread is not threading.current_thread():
                thread.join()
            with self._write_lock:
                if self._write is write:
                    # the writer did not release it
                    result = self._release_write(False, 'aborted')
                else:
                    result = write.closed

        self.debug(3, f'storage.end_write(): {result}')
        return result

    def _start_writer(self, session, size, stream):
        return self.writer.start(session, size, stream)

    def status(self, session=None):
        self.debug(3, "storage.status()")

        self.ping(session)
        if self.driver is None:
            self.debug(4, "storage.status(): no shared storage device")
            result = CONSTS.STORAGE.UNKNOWN, False, 0
        else:
            writing = self.writer is not None and self.writer.writing
            result = (self.location, writing, self.writer.written)

        self.debug(3, f"storage.status(): {str(result)}")
        return result

    def toggle(self, session=None):
        self.debug(3, "storage.toggle()")

        result = CONSTS.STORAGE.UNKNOWN
        self.ping(session)
        if self.driver is None:
            self.debug(4, "storage.toggle(): no shared storage device")
        else:
            self._check_power()
            status, _, _ = self.status()
            if status == CONSTS.STORAGE.ON_HOST:
                if self.to_target(session=session):
                    result = CONSTS.STORAGE.ON_TARGET
            elif status == CONSTS.STORAGE.ON_TARGET:
                if self.to_host(session=session):
                    result = CONSTS.STORAGE.ON_HOST

        self.debug(3, f"storage.toggle(): {result}")
        return result

    def _swap(self, location):
        """Attach the storage to location (see _attach_to()), returns
        whether it was attached."""
        self._check_power()
        result = self._attach_to(location)
        if result is not True and location == CONSTS.STORAGE.ON_HOST:
            self.server.error(f'cannot switch {self.what()} to host: '
                              'it may be in use by the target')
        return result

    def to_host(self, session=None):
        self.debug(3, "storage.to_host()")

        self.ping(session)
        result = self._swap(CONSTS.STORAGE.ON_HOST)

        self.debug(3, f"storage.to_host(): {result}")
        return result

    def to_target(self, session=None):
        self.debug(3, "storage.to_target()")

        self.ping(session)
        result = self._swap(CONSTS.STORAGE.ON_TARGET)

        self.debug(3, f"storage.to_target(): {str(result)}")
        return result

    def swap(self, session=None):
        self.debug(3, "storage.swap()")

        self.ping(session)
        self.toggle(session=session)
        result, _, _ = self.status(session=session)

        self.debug(3, f"storage.swap(): {str(result)}")
        return result

    def write(self, data, session=None):
        """Write data to the image being written (former API, see
        ImageWrite.push()): an empty chunk ends it. Nothing is done if no
        image is being written, raises OSError if its write ended."""
        self.debug(3, "storage.write()")

        self.ping(session)
        write = self._write
        result = None
        if write is not None:
            if data:
                write.push(data)
            else:
                write.end()

        self.debug(3, f"storage.write(): {result}")
        return result
