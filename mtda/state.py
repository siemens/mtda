# ---------------------------------------------------------------------------
# Central state of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------
#
# The state of the agent: AgentState is a thread-safe receiver of simple
# values (the power of the target, its boot firmware, the target lock and
# the idle power off). Services set and read them; the state holds no logic
# and publishes no event.
#
# Principles:
# - operations on a resource are serialized by the OperationLock of the
#   service owning it (see mtda.machine.power and mtda.services.power); the
#   status poller skips a resource while an operation switches it
#   (OperationLock.try_acquire());
# - per-name values (the status of an outlet, the location of a storage)
#   are held by their services;
# - events are published by the owner of a change, only if the value
#   changed (see mtda.services.Service.publish()): the power of the machine
#   publishes the status and firmware of the target, the power services
#   their outlet, the storage services their storage and the server the
#   target lock.

# System imports
import contextlib
import math
import threading
from dataclasses import dataclass
from typing import Optional

# Local imports
import mtda.constants as CONSTS
from mtda.session_id import Session


@dataclass(frozen=True)
class TargetLock:
    """Lock of the target: the session owning it, when it expires
    (time.time()) and why it was taken."""
    owner: Session
    deadline: float
    reason: Optional[str] = None


def what(name):
    """How the name storage is called in messages."""
    if name in (None, CONSTS.STORAGE.DEFAULT, 'primary', 'storage'):
        return 'storage'
    return f"storage '{name}'"


def target_status(statuses):
    """Power status of the target derived from statuses (the one reported
    by the backend of virtual machines and those of the board outlets, see
    mtda.machine.power.MachinePower): UNSURE if any of them is UNSURE, else
    ON if any of them is ON, else OFF. None without any of them (the status
    of the target is not known)."""
    if not statuses:
        return None
    if any(s not in (CONSTS.POWER.ON, CONSTS.POWER.OFF) for s in statuses):
        return CONSTS.POWER.UNSURE
    if CONSTS.POWER.ON in statuses:
        return CONSTS.POWER.ON
    return CONSTS.POWER.OFF


class Denied(RuntimeError):
    """An operation was refused (e.g. the target is locked by another
    session)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Busy(TimeoutError):
    """A resource stayed in transition for too long."""


class OperationLock:
    """Serializes the operations on a resource (e.g. the power of the
    target or a power outlet): a plain mutex owned by the service owning the
    resource, remembering the thread holding it.

    acquire() waits (up to a timeout, then raises Busy) and raises
    RuntimeError at once when the calling thread already holds the lock
    (e.g. a power script powering the target on from within a power
    operation). try_acquire() never waits: the status poller uses it to
    skip a round while an operation is switching the resource."""

    def __init__(self, name):
        self.name = name
        self._lock = threading.Lock()
        # the threading.Thread holding the lock (not its ident: idents
        # are reused)
        self._holder = None

    def acquire(self, timeout=None, action=None):
        """Acquire the lock, waiting up to timeout seconds
        (STATE.WAIT_TIMEOUT if None, math.inf waits forever) before raising
        Busy. Raises RuntimeError at once if the calling thread holds it
        already; action (e.g. 'power on') describes the refused operation in
        that message."""
        if self.held_by_me():
            action = action or 'run an operation'
            raise RuntimeError(
                f'cannot {action} while {self.name} is busy for the same '
                'operation (e.g. from a power script or hook)')
        if timeout is None:
            timeout = CONSTS.STATE.WAIT_TIMEOUT
        if timeout == math.inf:
            acquired = self._lock.acquire()
        else:
            acquired = self._lock.acquire(timeout=max(timeout, 0))
        if not acquired:
            raise Busy(f'{self.name} busy, gave up after {timeout:g} s')
        self._holder = threading.current_thread()

    def try_acquire(self):
        """Acquire the lock if free (held by nobody, the calling thread
        included), without waiting. Returns whether it was acquired."""
        if not self._lock.acquire(blocking=False):
            return False
        self._holder = threading.current_thread()
        return True

    def release(self):
        """Release the lock (held by the calling thread)."""
        self._holder = None
        self._lock.release()

    def held_by_me(self):
        """Whether the calling thread holds the lock."""
        return self._holder is threading.current_thread()

    @property
    def busy(self):
        """Whether the lock is held (by any thread)."""
        return self._lock.locked()

    @contextlib.contextmanager
    def hold(self, timeout=None, action=None):
        """Context manager holding the lock (see acquire())."""
        self.acquire(timeout, action)
        try:
            yield self
        finally:
            self.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


# -- AgentState ---------------------------------------------------------------

class AgentState:
    """Current state of the agent: plain values (properties protected by
    a single lock) set and read by the services. See the header of this
    module."""

    def __init__(self):
        self._mutex = threading.Lock()
        self._power_status = CONSTS.POWER.UNSURE
        self._power_busy = False
        self._on_since = None
        self._backend_status = None
        self._firmware = None
        self._lock = None
        # inactivity of the owner of the target lock after which the lock
        # is released (seconds)
        self._lock_timeout = CONSTS.DEFAULTS.LOCK_TIMEOUT * 60
        self._idle_timeout = 0
        self._idle_deadline = None

    def _get(self, attr):
        with self._mutex:
            return getattr(self, attr)

    def _put(self, attr, value):
        with self._mutex:
            setattr(self, attr, value)

    # -- power of the target -------------------------------------------------

    @property
    def power_status(self):
        """Power status of the target (CONSTS.POWER.*)."""
        return self._get('_power_status')

    @power_status.setter
    def power_status(self, value):
        self._put('_power_status', value)

    @property
    def power_busy(self):
        """Whether a power operation of the target is running."""
        return self._get('_power_busy')

    @power_busy.setter
    def power_busy(self, value):
        self._put('_power_busy', value)

    @property
    def on_since(self):
        """time.monotonic() since the target is on, None when off."""
        return self._get('_on_since')

    @on_since.setter
    def on_since(self, value):
        self._put('_on_since', value)

    @property
    def backend_status(self):
        """Power status reported by the backend of virtual machines, None
        for physical machines."""
        return self._get('_backend_status')

    @backend_status.setter
    def backend_status(self, value):
        self._put('_backend_status', value)

    @property
    def firmware(self):
        """Boot firmware of the machine (e.g. 'efi' or 'legacy' for QEMU),
        None when the backend does not support firmware."""
        return self._get('_firmware')

    @firmware.setter
    def firmware(self, value):
        self._put('_firmware', value)

    # -- target lock ---------------------------------------------------------

    @property
    def lock(self):
        """Lock of the target (TargetLock), None if it is not locked."""
        return self._get('_lock')

    @lock.setter
    def lock(self, value):
        self._put('_lock', value)

    @property
    def lock_timeout(self):
        """Inactivity of the owner of the target lock after which the lock
        is released (seconds)."""
        return self._get('_lock_timeout')

    @lock_timeout.setter
    def lock_timeout(self, value):
        self._put('_lock_timeout', value)

    # -- idle power off ------------------------------------------------------

    @property
    def idle_timeout(self):
        """Idle time after which the target is powered off (seconds, 0 when
        disabled)."""
        return self._get('_idle_timeout')

    @idle_timeout.setter
    def idle_timeout(self, value):
        self._put('_idle_timeout', value)

    @property
    def idle_deadline(self):
        """When the idle target is powered off (time.time()), None when the
        countdown is not armed (see MachinePower._idle_deadline())."""
        return self._get('_idle_deadline')

    @idle_deadline.setter
    def idle_deadline(self, value):
        self._put('_idle_deadline', value)
