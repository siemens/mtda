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
import contextlib
import functools
import os
import threading
import time

# Local imports
import mtda.constants as CONSTS
from mtda.exceptions import MissingCowDeviceError, PowerError
from mtda.blockdev import part_number
from mtda.services import InstanceService
from mtda.session_id import Session
from mtda.state import (TARGET, Denied, holder_name, holder_of, same_owner,
                        storage_status_text, with_storage)
from mtda.storage import files
from mtda.storage.mounts import copy_mounts, storage_mounts
from mtda.storage.nbd import NbdAttachment, NbdExport


class StorageUse:
    """A use of a shared storage by its holder (see StorageService): the
    session it was made for, the function ending it (cleanup_fn), the one
    asking the holder of an export to end it (request_fn), the NBD device
    the storage is attached to for it, its layout and mounts. A transient
    use (one-off operation: copy, swap, layout...) ends by itself: it is
    given time to do so when the storage is released. finished tells
    whether the end of a write was reported. done is set once the use
    ended."""

    def __init__(self, session, transient=False):
        self.session = session
        self.transient = transient
        self.cleanup_fn = None
        self.request_fn = None
        self.attachment = None
        self.layout = None
        self.mounts = None
        self.finished = False
        self.done = threading.Event()


class ExportTunnel:
    """Agent end of the NBD tunnel of an export: the connection to the
    qemu-nbd serving the storage, the NBD traffic of the client is relayed
    through (see MtdaServicer.StorageNbd)."""

    def __init__(self, service, use, sock):
        self.service = service
        self.use = use
        self.socket = sock
        self._closed = False

    @property
    def session(self):
        return self.use.session

    def on_release(self, callback):
        """Call callback(reason) when the client shall release the
        storage: before the agent stops the export (unless the client
        closed the tunnel)."""
        self.use.request_fn = callback

    def ping(self):
        """Record activity of the session using the export."""
        self.service.ping(self.use.session)

    def close(self):
        """Close the connection to qemu-nbd and end the export."""
        if self._closed:
            return
        self._closed = True
        try:
            self.socket.close()
        except OSError:
            pass
        self.service.export_closed(self.use)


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
    between the host and the target, lets sessions use it (write images
    to it, mount it, export it, copy files...) and publishes its events
    (STORAGE <name> HOST|TARGET, LOCKED/UNLOCKED, OPENED, WRITING,
    INITIALIZED/CORRUPTED, RELEASED).

    A storage is free or locked by a holder: a session (AGENT for the
    operations run without a session) or the target (TARGET). Every
    operation on it needs the lock: a free storage is locked for the
    calling session, a storage locked by the same owner (see
    Session.same_owner()) may be used, one locked by another owner or by
    the target is refused (Denied). The holder may do anything on its
    storage (several mounts, swaps while mounted...).

    Each operation registers a use (see StorageUse): the lock ends with
    the last use. One-off operations (swaps, copies, layout, commit...)
    only lock a free storage while they run, a mount until it is
    released, an export until its tunnel is closed, a write until the
    storage is closed. All the uses end at once when the holder releases
    the storage, when its session goes inactive, when another owner takes
    the target lock or when the agent stops: the holders of exports are
    asked to release them first and, like copies in progress, given up to
    the "storage-release" timeout of the [timeouts] section to do so when
    the storage is released by its holder or the agent stops (at once
    otherwise); the remaining uses are then ended by force (RELEASED
    event). A write ended that way is reported CORRUPTED.

    A storage that cannot be hotplugged (see the "hotplug" setting) is
    locked by the target before it is powered on and as long as it is
    not known to be off: it is attached to the target when it is started,
    which fails if a session holds it. A per-storage mutex protects the
    holder and the uses, driver I/O runs without it. The location and
    holder of the storage are recorded in the agent state (see
    mtda.state.StorageState)."""

    kind = 'storage'

    def __init__(self, server, name, driver=None):
        super().__init__(server, name, driver)
        self.writer = None
        self.release_timeout = CONSTS.STORAGE.RELEASE_TIMEOUT
        self._hotplug = None
        # the holder (a Session, AGENT, TARGET or None when free) and the
        # uses of the storage, only accessed with _mutex held
        self._mutex = threading.Lock()
        self._holder = None
        self._uses = []
        # the target needs the storage (not hotplugged, the target is not
        # known to be off): it holds it once no session does
        self._target = False
        # uses of the mount and of the write of an image (if any)
        self._mount_use = None
        self._write_use = None
        # session and lock subscriptions, made by start()
        self._subscriptions = []
        if self.driver is not None:
            # progress of the writes of the driver
            self.driver.on_write = self.notify_write
        self._register()

    @property
    def holder(self):
        """Holder of the storage (a Session, AGENT or TARGET), None if it is
        free."""
        return self._holder

    @property
    def uses(self):
        """Current uses of the storage (see StorageUse)."""
        with self._mutex:
            return tuple(self._uses)

    def inventory_state(self, snapshot):
        return storage_status_text(snapshot, self.name)

    def _state(self):
        """State of the storage (see mtda.state.StorageState)."""
        return self.server.state.snapshot().storages.get(self.name)

    def _location(self):
        state = self._state()
        return CONSTS.STORAGE.UNKNOWN if state is None else state.location

    def _register(self, location=None):
        """Register the storage in the agent state."""
        if self.driver is not None:
            self.server.state.register_storage(self.name, location)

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
            # held by the target until it is known to be off (see
            # target_changed())
            if self.server.state.snapshot().power.status != \
                    CONSTS.POWER.OFF and not self.hotplug():
                self._hold_for_target(required=False)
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
            self._revoke('agent stopped', 0)
            self._close_driver()

    def _on_lock_change(self, old_owner, new_owner):
        """End the uses of another owner than the one that locked the
        target (once their lock is taken), in a thread of its own: lock
        listeners must not block."""
        if new_owner is None or new_owner.same_owner(old_owner):
            return
        threading.Thread(
            target=self._revoke,
            args=(f"target locked by {new_owner.name}", 0,
                  lambda h: isinstance(h, Session) and
                  not new_owner.same_owner(h)),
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

    def shutdown(self, reason):
        """End the uses of the storage (writes, mounts, exports and copies,
        new locks are refused once the agent is stopping)."""
        self._revoke(reason, self.release_timeout)

    def hotplug(self):
        """Whether the storage may be swapped while the target is on."""
        if self._hotplug is not None:
            return self._hotplug
        return (self.driver.supports_hotplug() is True and
                self.driver.hotplug_by_default() is True)

    # -- target hooks --------------------------------------------------------

    def before_target_start(self):
        self._attach_before_start()
        super().before_target_start()

    def _attach_before_start(self):
        """A storage that cannot be hotplugged is locked by the target and
        given to it, raises PowerError if it could not be (e.g. a session
        holds it)."""
        if self.driver is None or self.hotplug():
            return
        holder = self._hold_for_target(required=True)
        if holder is not None:
            raise PowerError(f'cannot power on: shared {self.what()} in use '
                             f'by {holder_name(holder)}')
        if self._location() == CONSTS.STORAGE.ON_TARGET:
            return
        if self._attach_to(CONSTS.STORAGE.ON_TARGET) is not True:
            raise PowerError(f'cannot power on: shared {self.what()} could '
                             'not be attached to the target')

    def on_target_start(self):
        self._check_medium()
        super().on_target_start()

    def after_target_stop(self):
        try:
            self._release_target()
        finally:
            super().after_target_stop()

    def target_changed(self, status):
        """The target holds a storage that cannot be hotplugged unless it is
        known to be off. A session holding it while the target was powered
        on outside of the agent is reported (the target gets the storage
        once the session released it)."""
        try:
            if self.driver is not None:
                if status == CONSTS.POWER.OFF or self.hotplug():
                    self._release_target()
                else:
                    holder = self._hold_for_target(required=False)
                    if holder is not None and status == CONSTS.POWER.ON:
                        self.server.error(
                            'the target was powered on outside of the agent '
                            f'while shared {self.what()} is in use by '
                            f'{holder_name(holder)}: data may be lost')
        finally:
            super().target_changed(status)

    def _hold_for_target(self, required):
        """Lock the storage for the target (idempotent). Returns the holder
        if a session holds it: the target then gets it once the session
        released it, unless required."""
        with self._mutex:
            holder = self._holder
            if holder is not None and holder is not TARGET:
                if not required:
                    self._target = True
                return holder
            self._target = True
            if holder is TARGET:
                return None
            self._holder = TARGET
        self._record_holder(TARGET)
        return None

    def _release_target(self):
        """The target no longer needs the storage (idempotent)."""
        with self._mutex:
            self._target = False
            if self._holder is not TARGET:
                return
            self._holder = None
        self._record_holder(None)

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
            self._set_location(CONSTS.STORAGE.UNKNOWN)
        elif attached is True and \
                state.location == CONSTS.STORAGE.UNKNOWN:
            self._set_location(CONSTS.STORAGE.ON_TARGET)

    def _set_location(self, location):
        """Record the location of the storage, publish it if it changed to
        ON_HOST or ON_TARGET."""
        if self.server.state.set_storage(self.name, location=location) and \
                location in (CONSTS.STORAGE.ON_HOST,
                             CONSTS.STORAGE.ON_TARGET):
            self.event(location)

    def _attach_to(self, location):
        """Attach the storage to location (ON_HOST or ON_TARGET) with its
        driver (the storage being locked by the caller) and record the
        outcome in the agent state: the location once attached, no change
        if the driver refused it, UNKNOWN if it raised (the exception is
        raised). Returns the result of the driver."""
        if location == CONSTS.STORAGE.ON_TARGET:
            self._close_driver()
            switch = self.driver.to_target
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
        if self._location() != CONSTS.STORAGE.ON_HOST:
            if self._attach_to(CONSTS.STORAGE.ON_HOST) is not True:
                raise RuntimeError('shared storage could not be attached to '
                                   'the host')

    # -- sessions ------------------------------------------------------------

    def session_ended(self, session, reason=None):
        """End the uses of session (of its owner)."""
        me = holder_of(session)
        self._revoke(reason or f'session {session} ended', 0,
                     lambda h: same_owner(h, me))

    def session_inactive(self, session):
        """End the uses of session (it went inactive)."""
        self.session_ended(session, f'session {session} inactive')

    def event(self, status, reason=""):
        """Publish an event describing the storage."""
        if reason:
            status = f'{status} {reason}'
        self.server.notify(CONSTS.EVENTS.STORAGE, f'{self.name} {status}')

    def notify_write(self, size=0, seek=0, mapped=0):
        if self.writer:
            self.writer.notify_write(size=size, seek=seek, mapped=mapped)

    def write_finished(self, ok, reason=None):
        """Called by the writer (from its thread) once the write of the
        image ended: publishes INITIALIZED if ok, CORRUPTED [reason]
        otherwise, unless the write was already reported (e.g. corrupted
        as its session went inactive). Never waits (the storage may be
        being closed, waiting for the writer)."""
        use = self._write_use
        if use is None or not self._finish(use):
            return
        if ok:
            self.event(CONSTS.STORAGE.INITIALIZED)
        else:
            self.event(CONSTS.STORAGE.CORRUPTED, reason or "")

    def _finish(self, use):
        """Mark the end of the write of use as reported, returns whether it
        was not yet."""
        with self._mutex:
            if use.finished:
                return False
            use.finished = True
            return True

    # -- lock ----------------------------------------------------------------

    def _in_use(self, holder):
        return f'shared {self.what()} in use by {holder_name(holder)}'

    def _record_holder(self, holder):
        """Record the holder of the storage in the agent state (the current
        one when the change is applied) and publish its change to holder:
        LOCKED <reason> or UNLOCKED <location> (holder None)."""
        self.server.state.update(lambda state: with_storage(
            state, self.name, locked_by=self._holder))
        if holder is None:
            self.event(CONSTS.STORAGE.UNLOCKED, self._location())
        else:
            self.event(CONSTS.STORAGE.LOCKED,
                       f'in use by {holder_name(holder)}')

    def _acquire(self, session, transient=False):
        """Register a use of the storage by session, locking it for session
        if it is free. Raises Denied if another owner or the target holds
        it or the agent is stopping. Returns the StorageUse (see
        _end())."""
        if self.driver is None:
            raise RuntimeError('no shared storage device')
        me = holder_of(session)
        with self._mutex:
            if self.server.state.snapshot().stopping:
                raise Denied('the agent is stopping')
            holder = self._holder
            if holder is not None and not same_owner(holder, me):
                raise Denied(self._in_use(holder))
            use = StorageUse(session, transient)
            self._uses.append(use)
            if holder is None:
                self._holder = me
        if holder is None:
            self.debug(2, f"storage.lock(): locked by {holder_name(me)}")
            self._record_holder(me)
        return use

    def _end(self, use):
        """End use (unless it already ended): its resources are released
        (see StorageUse.cleanup_fn). The storage is unlocked once its last
        use ended (locked by the target if it needs it). Returns whether
        it ended now."""
        with self._mutex:
            cleanup, use.cleanup_fn = use.cleanup_fn, None
        if cleanup is not None:
            try:
                cleanup()
            except Exception as e:
                self.server.error(f'{self.what()}: could not release the '
                                  f'storage used by {use.session}: {e}')
        with self._mutex:
            if self._mount_use is use:
                self._mount_use = None
            if self._write_use is use:
                self._write_use = None
            if use not in self._uses:
                ended = changed = False
            else:
                ended = True
                self._uses.remove(use)
                changed = not self._uses
                if changed:
                    self._holder = TARGET if self._target else None
            holder = self._holder
        use.done.set()
        if changed:
            self.debug(2, "storage.lock(): "
                          f"{'unlocked' if holder is None else 'locked'}"
                          f"{'' if holder is None else ' by the target'}")
            self._record_holder(holder)
        return ended

    @contextlib.contextmanager
    def _use(self, session):
        """Context manager of a one-off use of the storage by session."""
        use = self._acquire(session, transient=True)
        try:
            yield use
        finally:
            self._end(use)

    def _revoke(self, reason, grace, predicate=None):
        """End the uses of the holder of the storage (if it is a session or
        AGENT and predicate(holder) holds if given) for reason
        (user-readable, e.g. "agent stopped"). The holders of exports are
        always asked to release them (their client then reports the
        reason), they are given up to grace seconds to do so and copies in
        progress as much time to complete: the wait ends as soon as they
        ended. The remaining uses are then ended by force (RELEASED event),
        a write still in progress is CORRUPTED. Returns whether the holder
        was revoked."""
        with self._mutex:
            holder = self._holder
            if holder is None or holder is TARGET or \
                    (predicate is not None and not predicate(holder)):
                return False
            uses = list(self._uses)
        if not uses:
            return False
        self.debug(2, f"storage.release(): {holder_name(holder)}: {reason}")

        waiting = []
        for use in uses:
            request = use.request_fn
            if request is not None:
                try:
                    request(reason)
                except Exception as e:
                    self.debug(1, f"storage.release(): {e}")
            if request is not None or use.transient:
                waiting.append(use)
        if grace > 0 and waiting:
            self.debug(2, f"storage.release(): waiting up to {grace:g} s "
                          f"for {holder_name(holder)} to release it")
            deadline = time.monotonic() + grace
            for use in waiting:
                use.done.wait(max(0, deadline - time.monotonic()))
            if any(not use.done.is_set() for use in waiting):
                self.server.error(f'{self.what()}: not released by '
                                  f'{holder_name(holder)} within {grace:g} '
                                  's, data not written yet may be lost')

        remaining = [use for use in uses if not use.done.is_set()]
        if remaining:
            self.event(CONSTS.STORAGE.RELEASED, reason)
            for use in remaining:
                if use is self._write_use and not use.finished and \
                        self._finish(use):
                    self.debug(2, "closing storage for "
                                  f"{holder_name(holder)}, storage may be "
                                  "corrupted!")
                    self.event(CONSTS.STORAGE.CORRUPTED)
                self._end(use)
        return True

    def release(self, session=None):
        """End the uses of the storage by session (its owner), returns
        whether there were. Only the holder may release the storage."""
        self.debug(3, "storage.release()")

        self.ping(session)
        with self._mutex:
            holder = self._holder
            used = bool(self._uses)
        if holder is None or holder is TARGET or not used:
            result = False
        elif not same_owner(holder, holder_of(session)):
            raise Denied(self._in_use(holder))
        else:
            result = self._revoke(f'released by {session}',
                                  self.release_timeout,
                                  lambda h: h is holder)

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
        if self.writer is not None:
            self.writer.stop()
        return self.driver.close() is True

    def close(self, session=None):
        """Stop writing to the storage (ends the use of the write)."""
        self.debug(3, "storage.close()")

        self.ping(session)
        if self.driver is None:
            result = False
        else:
            use = self._write_use
            if use is None:
                result = self._close_driver()
            else:
                holder = self._holder
                if holder is not None and \
                        not same_owner(holder, holder_of(session)):
                    raise Denied(self._in_use(holder))
                with self._mutex:
                    cleanup, use.cleanup_fn = use.cleanup_fn, None
                result = self._close_driver()
                if result:
                    self._end(use)
                else:
                    use.cleanup_fn = cleanup

        self.debug(3, f"storage.close(): {result}")
        return result

    def _change(self, what, session, change):
        """Commit or roll back the changes made to the storage."""
        if not hasattr(self.driver, what):
            raise NotImplementedError(f'{what} is not supported for '
                                      f'{self.driver.driver}')
        try:
            use = self._acquire(session, transient=True)
        except Denied as e:
            raise Denied(f'cannot {what} changes, {e.reason}') from None
        try:
            return change()
        except MissingCowDeviceError as e:
            raise OSError(str(e)) from e
        finally:
            self._end(use)

    def commit(self, session=None):
        self.debug(3, "storage.commit()")

        self.ping(session)
        result = False
        if self.driver is not None:
            result = self._change('commit', session,
                                  lambda: self.driver.commit())

        self.debug(3, f"storage.commit(): {result}")
        return result

    def rollback(self, session=None):
        self.debug(3, "storage.rollback()")

        self.ping(session)
        result = False
        if self.driver is not None:
            result = self._change('rollback', session,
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
        """Whether the storage is held by another owner than session or by
        the target (session may then not use it)."""
        self.debug(3, "storage.locked()")

        self.ping(session)
        if self.driver is None:
            reason = "no shared storage device"
        else:
            holder = self._holder
            reason = None
            if holder is not None and \
                    not same_owner(holder, holder_of(session)):
                reason = self._in_use(holder)
        if reason is not None:
            self.debug(4, f"storage.locked(): {reason}")
        result = reason is not None

        self.debug(3, f"storage.locked(): {result}")
        return result

    def _attach(self, use, readonly):
        """Connect the medium of the storage to a NBD device of the agent
        for use."""
        medium = self.driver.medium()
        if medium is None:
            raise RuntimeError('the medium of the '
                               f'{self.driver.driver} storage cannot be '
                               'accessed')
        use.attachment = NbdAttachment(medium, readonly)
        use.attachment.attach()
        use.layout = use.attachment.layout()

    def _detach(self, use):
        """Unmount the partitions mounted for use and disconnect its NBD
        device."""
        if use.mounts is not None:
            busy = use.mounts.release(CONSTS.STORAGE.BUSY_TIMEOUT)
            if busy:
                self.server.error(f'{self.what()}: {", ".join(busy)} busy, '
                                  'unmounted lazily: data written to it from '
                                  'now on is lost')
        if use.attachment is not None:
            use.attachment.detach()

    def mount(self, part=None, readonly=False, session=None):
        """Mount the part partition of the storage on the agent (all of its
        file systems if None) for session, returns the mount points. The
        storage is attached to the host if needed and stays mounted (and
        locked) until it is released."""
        self.debug(3, "storage.mount()")

        self.ping(session)
        use = self._acquire(session)
        try:
            own = self._mount_use
            if own is not None:
                # mount other partitions
                if readonly is False and own.attachment.readonly:
                    raise RuntimeError('shared storage mounted read-only')
                result = own.mounts.mount(own.attachment.device, own.layout,
                                          part, readonly)
                self._end(use)
            else:
                self._ensure_on_host()
                use.cleanup_fn = functools.partial(self._detach, use)
                self._attach(use, readonly)
                use.mounts = storage_mounts(self.name)
                result = use.mounts.mount(use.attachment.device, use.layout,
                                          part, readonly)
                self._mount_use = use
        except BaseException:
            self._end(use)
            raise

        self.debug(3, f"storage.mount(): {result}")
        return result

    def layout(self, session=None):
        """Format, partitions and file systems of the medium of the storage
        (attached to the host) as a dict."""
        self.debug(3, "storage.layout()")

        self.ping(session)
        with self._use(session):
            own = self._mount_use
            if own is not None:
                medium, layout = own.attachment.medium, own.layout
            else:
                if self._location() != CONSTS.STORAGE.ON_HOST:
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

    def _copy_mount(self, parts, readonly, session):
        """Mount the parts partitions (0 for an unpartitioned storage) for
        session to copy files (in the mount of the holder if there is one):
        the storage is used until the returned function is called. Returns
        the mount points (in the order of parts), the use and that
        function."""
        numbers = [part_number(part) or 0 for part in parts]
        use = self._acquire(session, transient=True)
        try:
            own = self._mount_use
            if own is not None:
                # copy to/from the partitions mounted by the holder
                if readonly is False and own.attachment.readonly:
                    raise RuntimeError('shared storage mounted read-only')
                paths = [own.mounts.path(number) or
                         own.mounts.mount(own.attachment.device, own.layout,
                                          number, own.attachment.readonly)[0]
                         for number in numbers]
            else:
                self._ensure_on_host()
                use.cleanup_fn = functools.partial(self._detach, use)
                try:
                    paths = self._copy_attach(use, numbers, readonly,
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
                    self._detach(use)
                    paths = self._copy_attach(use, numbers, False, True)
        except BaseException:
            self._end(use)
            raise

        def done():
            if own is None:
                os.sync()
            self._end(use)
        return paths, use, done

    def _copy_attach(self, use, numbers, readonly_device, readonly):
        """Attach the storage for use and mount the numbers partitions,
        returns their mount points."""
        self._attach(use, readonly_device)
        use.mounts = copy_mounts(self.name)
        return [use.mounts.mount(use.attachment.device, use.layout,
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
        storage if None): returns a CopySource (the storage is used until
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
        the client is relayed through; the use ends when the tunnel is
        closed."""
        self.debug(3, "storage.export()")

        self.ping(session)
        use = self._acquire(session)
        try:
            self._ensure_on_host()
            medium = self.driver.medium()
            if medium is None:
                raise RuntimeError('the medium of the '
                                   f'{self.driver.driver} storage '
                                   'cannot be accessed')
            export = NbdExport(medium, self.socket_path, readonly)
            use.cleanup_fn = export.stop
            export.start()
            result = ExportTunnel(self, use, export.connect())
        except BaseException:
            self._end(use)
            raise

        self.debug(3, f"storage.export(): {result}")
        return result

    def export_closed(self, use):
        """Called once the tunnel of an export was closed."""
        self._end(use)

    def open(self, size=0, stream=None, session=None):
        """Open the storage (attached to the host) to write an image to it
        for session: it is used until it is closed."""
        self.debug(3, 'storage.open()')

        self.ping(session)
        use = self._acquire(session)
        try:
            if self._write_use is not None:
                raise RuntimeError('shared storage already opened')
            if self._location() != CONSTS.STORAGE.ON_HOST:
                raise RuntimeError('shared storage not attached to host')
            try:
                self.driver.open()
            except Exception as e:
                raise RuntimeError('shared storage could not be opened: '
                                   f'{e}') from e
            use.cleanup_fn = self._close_driver
            self._write_use = use
        except BaseException:
            self._end(use)
            raise
        self.event(CONSTS.STORAGE.OPENED,
                   '' if session is None else str(session))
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
            writing = self.writer is not None and self.writer.writing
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

    def _swap(self, session, location):
        """Attach the storage to location (see _attach_to()), returns
        whether it was attached."""
        with self._use(session):
            result = self._attach_to(location)
        if result is not True and location == CONSTS.STORAGE.ON_HOST:
            self.server.error(f'cannot switch {self.what()} to host: '
                              'it may be in use by the target')
        return result

    def to_host(self, session=None):
        self.debug(3, "storage.to_host()")

        self.ping(session)
        result = self._swap(session, CONSTS.STORAGE.ON_HOST)

        self.debug(3, f"storage.to_host(): {result}")
        return result

    def to_target(self, session=None):
        self.debug(3, "storage.to_target()")

        self.ping(session)
        result = self._swap(session, CONSTS.STORAGE.ON_TARGET)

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
