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
import functools
import os
import threading

# Local imports
import mtda.constants as CONSTS
from mtda.constants import LEASE
from mtda.exceptions import MissingCowDeviceError, PowerError
from mtda.blockdev import part_number
from mtda.services import InstanceService
from mtda.state import (FOREVER, Denied, LeaseInfo, Op, same_owner,
                        storage_locked, storage_status_text)
from mtda.storage import files
from mtda.storage.mounts import copy_mounts, storage_mounts
from mtda.storage.nbd import NbdAttachment, NbdExport


class LeaseResources:
    """Resources of the lease of a shared storage (see
    mtda.state.LeaseInfo for the lease itself): the NBD device it is
    attached to, its layout and mounts, the function releasing them
    (cleanup_fn) and the one asking the holder of an export to release
    it (request_fn). done is set once the lease ended."""

    def __init__(self, kind, session):
        self.kind = kind
        self.session = session
        self.cleanup_fn = None
        self.request_fn = None
        self.attachment = None
        self.layout = None
        self.mounts = None
        self.done = threading.Event()

    @property
    def info(self):
        """The lease as recorded in the agent state (a write starts in
        the WRITING stage)."""
        stage = LEASE.WRITING if self.kind == LEASE.WRITE else None
        return LeaseInfo(self.kind, self.session, stage=stage)

    def describe(self):
        return self.info.describe()


class ExportTunnel:
    """Agent end of the NBD tunnel of an export: the connection to the
    qemu-nbd serving the storage, the NBD traffic of the client is relayed
    through (see MtdaServicer.StorageNbd)."""

    def __init__(self, service, lease, sock):
        self.service = service
        self.lease = lease
        self.socket = sock
        self._closed = False

    @property
    def session(self):
        return self.lease.session

    def on_release(self, callback):
        """Call callback(reason) when the client shall release the
        storage: before the agent stops the export (unless the client
        closed the tunnel)."""
        self.lease.request_fn = callback

    def ping(self):
        """Record activity of the session using the export."""
        self.service.ping(self.lease.session)

    def close(self):
        """Close the connection to qemu-nbd and end the export."""
        if self._closed:
            return
        self._closed = True
        try:
            self.socket.close()
        except OSError:
            pass
        self.service.export_closed(self.lease)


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


class StorageService(InstanceService):
    """A shared storage device, named after its configuration section
    ("storage" for [storage], "<name>" for [storage.<name>]): swaps it
    between the host and the target, leases it to sessions (to write
    images to it, mount it, export it...) and publishes the storage events
    describing actions ("STORAGE <name> RELEASED ...") and the progress of
    writes ("STORAGE <name> WRITING ...").

    The location and lease of the storage are part of the agent state
    (see mtda.state), whose rules decide what may be done and whose
    changes are published as events (location, LOCKED/UNLOCKED, the stages
    of writes: OPENED, INITIALIZED, CORRUPTED, see write_finished()). Each
    operation reserves the storage in the state, acts without any lock
    held and commits its changes: operations on the same storage wait for
    each other, sessions may use different storages at the same time. A
    storage that cannot be hotplugged (see the "hotplug" setting) is also
    reserved by the power operations of the target, it is attached to the
    target when it is powered on and locked unless the target is known to
    be off.

    A storage is leased to a single session at a time: conflicting
    operations are refused, for the session holding the lease too (e.g.
    powering the target on while a storage that is not hotplugged is
    mounted). The resources of the lease (see LeaseResources) are held by
    the service. A lease ends when its holder releases it, when its
    session goes inactive or when the agent stops. The holders of exports
    are always asked to release them before they are stopped: they are
    given up to the "storage-release" timeout of the [timeouts] section
    to do so when the agent stops or when they are released without
    force (copies in progress are completed meanwhile), they are stopped
    at once otherwise."""

    kind = 'storage'

    def __init__(self, server, name, driver=None):
        super().__init__(server, name, driver)
        self.writer = None
        self.release_timeout = CONSTS.STORAGE.RELEASE_TIMEOUT
        self._hotplug = None
        # resources of the current lease, only changed while the storage
        # is reserved
        self._lease = None
        # session and lock subscriptions, made by start()
        self._subscriptions = []
        if self.driver is not None:
            # progress of the writes of the driver
            self.driver.on_write = self.notify_write
        self._register()

    @property
    def lease(self):
        """Resources of the current lease of the storage, None if there is
        none."""
        return self._lease

    def inventory_state(self, snapshot):
        return storage_status_text(snapshot, self.name)

    def _state(self):
        """State of the storage (see mtda.state.StorageState)."""
        return self.server.state.snapshot().storages.get(self.name)

    def _register(self, location=None):
        """Register the storage in the agent state."""
        if self.driver is not None:
            self.server.state.register_storage(self.name, self.hotplug(),
                                               location)

    def load_config(self, parser):
        self._hotplug = None
        self.release_timeout = parser.getfloat(
            'timeouts', 'storage-release',
            fallback=CONSTS.STORAGE.RELEASE_TIMEOUT)
        if self.driver is None:
            return
        self.debug(3, "storage.load_config()")

        # may only enable hotplugging if the driver supports it
        hotplug = parser.getboolean(self.section, 'hotplug', fallback=None)
        if hotplug is True and self.driver.supports_hotplug() is not True:
            self.server.error('hotplug is not supported by the '
                              f'{self.driver.driver} storage [{self.section}]'
                              ', ignored')
            hotplug = None
        self._hotplug = hotplug
        self._register()

        from mtda.storage.writer import AsyncImageWriter
        self.writer = AsyncImageWriter(self.server, self.driver, service=self)

    def start(self):
        if self.driver is not None:
            status = self.driver.status()
            if status not in (CONSTS.STORAGE.ON_HOST,
                              CONSTS.STORAGE.ON_TARGET):
                status = None
            self._register(status)
            self._subscriptions = [
                self.server.sessions.subscribe(
                    on_inactive=self.session_inactive),
                self.server.state.add_lock_listener(self._on_lock_change),
            ]

    def stop(self):
        subscriptions, self._subscriptions = self._subscriptions, []
        for subscription in subscriptions:
            subscription.cancel()
        if self.driver is not None:
            self._close(timeout=FOREVER)

    def _on_lock_change(self, old_owner, new_owner):
        """End the lease of another owner than the one that locked the
        target (once their lock is taken), in a thread of its own: lock
        listeners must not block."""
        if new_owner is None or new_owner.same_owner(old_owner):
            return
        threading.Thread(
            target=self.release_leases,
            args=(lambda s: not new_owner.same_owner(s),
                  f"target locked by {new_owner.name}"),
            name=f'lock-release-{self.name}', daemon=True).start()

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

    def release_leases(self, predicate, reason=None):
        """End the lease of the storage if predicate(session) holds for
        the session holding it."""
        lease = self._lease
        if lease is not None and predicate(lease.session):
            self.session_ended(lease.session, reason)

    def shutdown(self, reason):
        """Release the mounts, exports and copies of the storage (new
        leases are refused once the agent is stopping)."""
        lease = self._lease
        if lease is not None and lease.kind in (LEASE.EXPORT, LEASE.MOUNT,
                                                LEASE.COPY):
            self._revoke(lease, reason, self.release_timeout)

    def hotplug(self):
        """Whether the storage may be swapped while the target is on."""
        if self._hotplug is not None:
            return self._hotplug
        return (self.driver.supports_hotplug() is True and
                self.driver.hotplug_by_default() is True)

    def before_target_start(self):
        self._attach_before_start()
        super().before_target_start()

    def _attach_before_start(self):
        """A storage that cannot be hotplugged is given to the target (the
        power operation reserved it and checked it is not leased), raises
        PowerError if it could not be."""
        state = self._state()
        if (state is None or state.hotplug or
                state.location == CONSTS.STORAGE.ON_TARGET):
            return
        if state.lease is not None:
            raise PowerError(f'cannot power on: shared {self.what()} in use '
                             f'({state.lease.describe()})')
        if self._attach_to(CONSTS.STORAGE.ON_TARGET) is not True:
            raise PowerError(f'cannot power on: shared {self.what()} could '
                             'not be attached to the target')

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
        state = self._state()
        if attached is None or state is None:
            return
        if attached is not True and \
                state.location == CONSTS.STORAGE.ON_TARGET:
            self.server.state.set_storage(self.name,
                                          location=CONSTS.STORAGE.UNKNOWN)
        elif attached is True and \
                state.location == CONSTS.STORAGE.UNKNOWN:
            self.server.state.set_storage(self.name,
                                          location=CONSTS.STORAGE.ON_TARGET)

    def _attach_to(self, location):
        """Attach the storage to location (ON_HOST or ON_TARGET) with its
        driver, the storage being reserved by the calling thread, and
        record the outcome in the agent state: the location once attached,
        no change if the driver refused it, UNKNOWN if it raised (the
        exception is raised). Returns the result of the driver."""
        if location == CONSTS.STORAGE.ON_TARGET:
            self._close_driver()
            switch = self.driver.to_target
        else:
            switch = self.driver.to_host
        try:
            result = switch()
        except BaseException as e:
            self.server.state.set_storage(self.name,
                                          location=CONSTS.STORAGE.UNKNOWN)
            self.server.error(f'cannot switch {self.what()} to '
                              f'{location.lower()}: '
                              f'{str(e) or type(e).__name__}')
            raise
        if result is True:
            self.server.state.set_storage(self.name, location=location)
        return result

    def session_ended(self, session, reason=None):
        """End the lease of session."""
        lease = self._lease
        if lease is None or not same_owner(lease.session, session):
            return
        if lease.kind == LEASE.WRITE:
            # If a session was writing to the shared storage device but
            # has gone quiet, close it to let others grab it. Let's assume
            # that its content is corrupted: the write fails (CORRUPTED
            # event that UIs may use to display a warning)
            self.debug(2, "closing storage for ended session "
                          f"{session}, storage may be corrupted!")
            self.server.state.set_write_stage(self.name, lease.session,
                                              LEASE.FAILED)
            self._close(session, FOREVER)
        else:
            self._revoke(lease, reason or f'session {session} ended', 0)

    def session_inactive(self, session):
        """End the lease of session (it went inactive)."""
        self.session_ended(session, f'session {session} inactive')

    def event(self, status, reason=""):
        """Publish an event describing an action on the storage."""
        if reason:
            status = f'{status} {reason}'
        self.server.notify(CONSTS.EVENTS.STORAGE, f'{self.name} {status}')

    def notify_write(self, size=0, seek=0, mapped=0):
        if self.writer:
            self.writer.notify_write(size=size, seek=seek, mapped=mapped)

    def write_finished(self, ok, reason=None):
        """Called by the writer (from its thread) once the write of the
        image ended: records its stage (DONE if ok, FAILED with reason
        otherwise) on the WRITE lease, which publishes INITIALIZED or
        CORRUPTED [reason]. Never waits (the lease may be being closed,
        waiting for the writer)."""
        lease = self._lease
        if lease is None or lease.kind != LEASE.WRITE:
            return
        if ok:
            self.server.state.set_write_stage(self.name, lease.session,
                                              LEASE.DONE)
        else:
            self.server.state.set_write_stage(self.name, lease.session,
                                              LEASE.FAILED, reason or None)

    # -- leases --------------------------------------------------------------

    def _reserve(self, op, session=None, transition=None, timeout=None):
        """Reserve the storage in the agent state for op (see
        mtda.state.AgentState.reserve())."""
        if self.driver is None:
            raise RuntimeError('no shared storage device')
        return self.server.state.reserve(op, session, name=self.name,
                                         transition=transition,
                                         timeout=timeout)

    def _lease_to(self, r, kind, session, setup):
        """Lease the storage to session (with the storage reserved by r):
        it is attached to the host if needed (see _attach_to()) and
        setup(resources) prepares the resources of the lease. The lease is
        then committed, the resources are released if it fails. Returns
        the result of setup() and the resources."""
        resources = LeaseResources(kind, session)
        try:
            if r.state.storages[self.name].location != \
                    CONSTS.STORAGE.ON_HOST:
                if self._attach_to(CONSTS.STORAGE.ON_HOST) is not True:
                    raise RuntimeError('shared storage could not be attached '
                                       'to the host')
            result = setup(resources)
        except BaseException:
            self._cleanup(resources)
            resources.done.set()
            r.commit()
            raise
        self._lease = resources
        r.commit(lease=resources.info)
        self.debug(2, f"storage.lease(): {kind} by {session}")
        return result, resources

    def _end_lease(self, lease, reason=None, session=None):
        """End lease and release its resources, unless it already ended.
        A RELEASED event gives the reason (if any). Ending a lease is never
        refused: an operation in progress on the storage (e.g. a long power
        operation) is waited for, however long it takes."""
        with self._reserve(Op.END, session, 'releasing', FOREVER) as r:
            if self._lease is not lease:
                r.abort()
                lease.done.set()
                return False
            self._cleanup(lease)
            self._lease = None
            if reason:
                r.emit(CONSTS.EVENTS.STORAGE, f'{self.name} '
                       f'{CONSTS.STORAGE.RELEASED} {lease.kind} {reason}')
            r.commit(lease=None)
        lease.done.set()
        self.debug(2, f"storage.lease(): {lease.kind} by {lease.session} "
                      "ended")
        return True

    def _cleanup(self, lease):
        """Release the resources of lease."""
        cleanup, lease.cleanup_fn = lease.cleanup_fn, None
        if cleanup is not None:
            try:
                cleanup()
            except Exception as e:
                self.server.error(f'{self.what()}: could not release the '
                                  f'{lease.kind} of {lease.session}: {e}')

    def _revoke(self, lease, reason, grace):
        """End lease for reason (user-readable, e.g. "agent stopped"). The
        holder of an export is always asked to release it (its client then
        reports the reason) and given up to grace seconds to do so, copies
        in progress are given as much time to complete: the wait ends as
        soon as the lease ended. Its resources are then released by force
        (see _detach()). The storage is not reserved while waiting, as the
        holder needs it to end the lease."""
        self.debug(2, f"storage.release(): {lease.kind} by "
                      f"{lease.session}: {reason}")
        if lease.kind == LEASE.WRITE:
            if self._lease is lease:
                self._close(timeout=FOREVER)
            return

        request = lease.request_fn
        if request is not None:
            request(reason)
        if grace > 0 and (request is not None or lease.kind == LEASE.COPY):
            self.debug(2, f"storage.release(): waiting up to {grace:g} s "
                          f"for the {lease.kind} of {lease.session} to end")
            if lease.done.wait(grace):
                return
            self.server.error(f'{self.what()}: the {lease.kind} of '
                              f'{lease.session} was not released within '
                              f'{grace:g} s, data not written yet may be '
                              'lost')
        self._end_lease(lease, reason)

    def release(self, force=False, session=None):
        """Release the lease of session (any lease if force), returns
        whether one was released."""
        self.debug(3, "storage.release()")

        self.ping(session)
        lease = self._lease
        if lease is None:
            result = False
        else:
            self.server.state.check(Op.RELEASE, session, self.name,
                                    force=force)
            if force:
                self._revoke(lease, f'released by {session} (forced)', 0)
            else:
                self._revoke(lease, f'released by {session}',
                             self.release_timeout)
            result = True

        self.debug(3, f"storage.release(): {result}")
        return result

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

    def _close_driver(self):
        """Stop writing to the storage."""
        self.writer.stop()
        return self.driver.close() is True

    def close(self, session=None):
        """Stop writing to the storage (ends the WRITE lease)."""
        self.debug(3, "storage.close()")

        self.ping(session)
        result = self._close(session)

        self.debug(3, f"storage.close(): {result}")
        return result

    def _close(self, session=None, timeout=None):
        """Stop writing to the storage, ending the WRITE lease, once the
        operation in progress on it ended (see AgentState.reserve() for
        timeout)."""
        if self.driver is None:
            result = False
        else:
            with self._reserve(Op.END, session, 'closing', timeout) as r:
                result = self._close_driver()
                lease = self._lease
                if result and lease is not None and lease.kind == LEASE.WRITE:
                    self._lease = None
                    r.commit(lease=None)
                    lease.done.set()
                else:
                    r.commit()
        return result

    def _change(self, what, op, session, change):
        """Commit or roll back the changes made to the storage."""
        if not hasattr(self.driver, what):
            raise NotImplementedError(f'{what} is not supported for '
                                      f'{self.driver.driver}')
        try:
            r = self._reserve(op, session, f'{what}ting')
        except Denied as e:
            raise Denied(f'cannot {what} changes, {e.reason}') from None
        with r:
            try:
                result = change()
            except MissingCowDeviceError as e:
                raise OSError(str(e)) from e
            r.commit()
        return result

    def commit(self, session=None):
        self.debug(3, "storage.commit()")

        self.ping(session)
        result = False
        if self.driver is not None:
            result = self._change('commit', Op.COMMIT, session,
                                  lambda: self.driver.commit())

        self.debug(3, f"storage.commit(): {result}")
        return result

    def rollback(self, session=None):
        self.debug(3, "storage.rollback()")

        self.ping(session)
        result = False
        if self.driver is not None:
            result = self._change('rollback', Op.ROLLBACK, session,
                                  lambda: self.driver.rollback())

        self.debug(3, f"storage.rollback(): {result}")
        return result

    def flush(self, size, session=None):
        self.debug(3, f"storage.flush({size})")

        self.ping(session)
        if self.driver is None:
            result = False
        else:
            result = self.writer.flush(size)

        self.debug(3, f"storage.flush(): {result}")
        return result

    def locked(self, session=None):
        """Whether session may not swap the storage now."""
        self.debug(3, "storage.locked()")

        self.ping(session)
        if self.driver is None:
            reason = "no shared storage device"
        else:
            reason = storage_locked(self.server.state.snapshot(), self.name,
                                    session)
        if reason is not None:
            self.debug(4, f"storage.locked(): {reason}")
        result = reason is not None

        self.debug(3, f"storage.locked(): {result}")
        return result

    def _attach(self, lease, readonly):
        """Connect the medium of the storage to a NBD device of the agent
        for lease."""
        medium = self.driver.medium()
        if medium is None:
            raise RuntimeError('the medium of the '
                               f'{self.driver.driver} storage cannot be '
                               'accessed')
        lease.attachment = NbdAttachment(medium, readonly)
        lease.attachment.attach()
        lease.layout = lease.attachment.layout()

    def _detach(self, lease):
        """Unmount the partitions mounted for lease and disconnect its NBD
        device."""
        if lease.mounts is not None:
            busy = lease.mounts.release(CONSTS.STORAGE.BUSY_TIMEOUT)
            if busy:
                self.server.error(f'{self.what()}: {", ".join(busy)} busy, '
                                  'unmounted lazily: data written to it from '
                                  'now on is lost')
        if lease.attachment is not None:
            lease.attachment.detach()

    def mount(self, part=None, readonly=False, session=None):
        """Mount the part partition of the storage on the agent (all of its
        file systems if None) for session, returns the mount points. The
        storage is attached to the host if needed and stays mounted (and
        leased to session) until it is released."""
        self.debug(3, "storage.mount()")

        self.ping(session)
        with self._reserve(Op.MOUNT, session, 'mounting') as r:
            lease = self._lease
            if (lease is not None and lease.kind == LEASE.MOUNT and
                    same_owner(lease.session, session)):
                # mount other partitions
                if readonly is False and lease.attachment.readonly:
                    raise RuntimeError('shared storage mounted read-only')
                result = lease.mounts.mount(lease.attachment.device,
                                            lease.layout, part, readonly)
                r.commit()
            else:
                def setup(lease):
                    lease.cleanup_fn = functools.partial(self._detach, lease)
                    self._attach(lease, readonly)
                    lease.mounts = storage_mounts(self.name)
                    return lease.mounts.mount(lease.attachment.device,
                                              lease.layout, part, readonly)
                result, _ = self._lease_to(r, LEASE.MOUNT, session, setup)

        self.debug(3, f"storage.mount(): {result}")
        return result

    def layout(self, session=None):
        """Format, partitions and file systems of the medium of the storage
        (attached to the host) as a dict."""
        self.debug(3, "storage.layout()")

        self.ping(session)
        with self._reserve(Op.INSPECT, session, 'inspecting') as r:
            lease = self._lease
            if lease is not None and lease.attachment is not None:
                medium, layout = lease.attachment.medium, lease.layout
            else:
                medium = self.driver.medium()
                if medium is None:
                    raise RuntimeError('the medium of the '
                                       f'{self.driver.driver} storage cannot '
                                       'be accessed')
                with NbdAttachment(medium, readonly=True) as attachment:
                    layout = attachment.layout()
            r.commit()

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

    def _copy_mount(self, parts, readonly, session):
        """Mount the parts partitions (0 for an unpartitioned storage) for
        session to copy files: the storage is leased (COPY) until the
        returned function is called, unless it is already mounted by
        session. Returns the mount points (in the order of parts), the
        lease and that function."""
        numbers = [part_number(part) or 0 for part in parts]
        state = self._state()
        lease = state.lease if state is not None else None
        own = (lease is not None and lease.kind == LEASE.MOUNT and
               same_owner(lease.session, session))
        with self._reserve(Op.MOUNT if own else Op.LEASE_COPY, session,
                           'copying') as r:
            lease = self._lease
            if (lease is not None and lease.kind == LEASE.MOUNT and
                    same_owner(lease.session, session)):
                # copy to/from the partitions mounted by the session
                if readonly is False and lease.attachment.readonly:
                    raise RuntimeError('shared storage mounted read-only')
                paths = [lease.mounts.path(number) or
                         lease.mounts.mount(lease.attachment.device,
                                            lease.layout, number,
                                            lease.attachment.readonly)[0]
                         for number in numbers]
                r.commit()
                return paths, lease, lambda: None

            def setup(lease):
                lease.cleanup_fn = functools.partial(self._detach, lease)
                try:
                    return self._copy_attach(lease, numbers, readonly,
                                             readonly)
                except RuntimeError:
                    if not readonly:
                        raise
                    # file systems needing recovery (e.g. a journal to
                    # replay) cannot be mounted from a read-only device,
                    # even read-only
                    self.debug(2, "storage.copy(): could not mount the "
                                  "storage from a read-only device, "
                                  "retrying from a writable one")
                    self._detach(lease)
                    return self._copy_attach(lease, numbers, False, True)
            paths, lease = self._lease_to(r, LEASE.COPY, session, setup)

        def done():
            os.sync()
            self._end_lease(lease)
        return paths, lease, done

    def _copy_attach(self, lease, numbers, readonly_device, readonly):
        """Attach the storage for lease and mount the numbers partitions,
        returns their mount points."""
        self._attach(lease, readonly_device)
        lease.mounts = copy_mounts(self.name)
        return [lease.mounts.mount(lease.attachment.device, lease.layout,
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
        (root,), _, done = self._copy_mount([part], False, session)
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
        storage if None): returns a CopySource (the storage is leased until
        it is closed)."""
        self.debug(3, "storage.copy_from()")

        self.ping(session)
        (root,), _, done = self._copy_mount([part], True, session)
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
            paths, _, done = self._copy_mount([src_part, dst_part], False,
                                              session)
            src_root, dst_root = paths
            dones = [done]
            try:
                src = files.source(src_root, src_path)
            except BaseException:
                done()
                raise
        else:
            (src_root,), _, src_done = source._copy_mount(
                [src_part], True, session)
            dones = [src_done]
            try:
                src = files.source(src_root, src_path)
                (dst_root,), _, dst_done = self._copy_mount(
                    [dst_part], False, session)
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
        """Export the storage to session (storage mount): it is
        attached to the host if needed and served by qemu-nbd on a UNIX
        socket of the agent. Returns the ExportTunnel the NBD traffic of
        the client is relayed through; the lease ends when the tunnel is
        closed."""
        self.debug(3, "storage.export()")

        def setup(lease):
            medium = self.driver.medium()
            if medium is None:
                raise RuntimeError('the medium of the '
                                   f'{self.driver.driver} storage '
                                   'cannot be accessed')
            export = NbdExport(medium, self.socket_path, readonly)
            lease.cleanup_fn = export.stop
            export.start()
            return ExportTunnel(self, lease, export.connect())

        self.ping(session)
        with self._reserve(Op.LEASE_EXPORT, session, 'exporting') as r:
            result, _ = self._lease_to(r, LEASE.EXPORT, session, setup)

        self.debug(3, f"storage.export(): {result}")
        return result

    def export_closed(self, lease):
        """Called once the tunnel of an export was closed."""
        self._end_lease(lease)

    def open(self, size=0, stream=None, session=None):
        self.debug(3, 'storage.open()')

        def setup(lease):
            try:
                self.driver.open()
            except Exception as e:
                raise RuntimeError('shared storage could not be opened: '
                                   f'{e}') from e

        self.ping(session)
        with self._reserve(Op.LEASE_WRITE, session, 'opening') as r:
            # publishes OPENED
            self._lease_to(r, LEASE.WRITE, session, setup)
        result = self._start_writer(session, size, stream)

        self.debug(3, f'storage.open(): {result}')
        return result

    def _start_writer(self, session, size, stream=None):
        if stream is None:
            from mtda.storage.datastream import QueueDataStream
            stream = QueueDataStream()
        return self.writer.start(session, size, stream)

    def status(self, session=None):
        self.debug(3, "storage.status()")

        self.ping(session)
        state = self._state()
        if self.driver is None or state is None:
            self.debug(4, "storage.status(): no shared storage device")
            result = CONSTS.STORAGE.UNKNOWN, False, 0
        else:
            lease = state.lease
            writing = (lease is not None and lease.kind == LEASE.WRITE and
                       lease.stage == LEASE.WRITING)
            result = (state.location, writing, self.writer.written)

        self.debug(3, f"storage.status(): {str(result)}")
        return result

    def toggle(self, session=None):
        self.debug(3, "storage.toggle()")

        result = CONSTS.STORAGE.UNKNOWN
        self.ping(session)
        if self.driver is None:
            self.debug(4, "storage.toggle(): no shared storage device")
        else:
            status, _, _ = self.status()
            if status == CONSTS.STORAGE.ON_HOST:
                if self.to_target(session=session):
                    result = CONSTS.STORAGE.ON_TARGET
            elif status == CONSTS.STORAGE.ON_TARGET:
                if self.to_host(session=session):
                    result = CONSTS.STORAGE.ON_HOST

        self.debug(3, f"storage.toggle(): {result}")
        return result

    def _swap(self, op, session, location):
        """Attach the storage to location (see _attach_to()), returns
        whether it was attached."""
        r = self._reserve(op, session, f'attaching to {location.lower()}')
        with r:
            result = self._attach_to(location)
            r.commit()
        if result is not True and location == CONSTS.STORAGE.ON_HOST:
            self.server.error(f'cannot switch {self.what()} to host: '
                              'it may be in use by the target')
        return result

    def to_host(self, session=None):
        self.debug(3, "storage.to_host()")

        self.ping(session)
        result = self._swap(Op.TO_HOST, session, CONSTS.STORAGE.ON_HOST)

        self.debug(3, f"storage.to_host(): {result}")
        return result

    def to_target(self, session=None):
        self.debug(3, "storage.to_target()")

        self.ping(session)
        result = self._swap(Op.TO_TARGET, session, CONSTS.STORAGE.ON_TARGET)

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
        self.debug(3, "storage.write()")

        self.ping(session)
        result = self.writer.enqueue(data)

        self.debug(3, f"storage.write(): {result}")
        return result
