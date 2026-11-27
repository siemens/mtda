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
# The state of the resources the agent arbitrates between sessions: the
# power of the target (and its boot firmware), the target lock, the idle
# power off and whether the agent is stopping. The power of the target is
# held as plain values (AgentState properties); the target lock and the
# idle power off are described by immutable snapshots (State). The state
# only stores: it publishes no event.
#
# Why coordination is needed (invariants):
# - power vs non-hotplug storage: such a storage may only be used while
#   the target is off. The storage service holds the invariant itself (see
#   mtda.services.storage): it refuses its operations unless the target is
#   off and attaches the storage to the target before it is powered on;
# - one operation per resource: two power ons or two switches of an outlet
#   must not interleave (the service owning the resource serializes its
#   operations with an OperationLock, see mtda.machine.power and
#   mtda.services.power);
# - the status poller must not overwrite a status while an operation is
#   switching it (it skips the resource: OperationLock.try_acquire()).
#
# Principles:
# - state that consumers list lives in State, without shadow copies in
#   the services or mechanisms (e.g. the writer, the power controller);
# - events are published by the owner of a change, only if the value
#   changed (see mtda.services.Service.publish()): the setters return
#   whether they changed the state. The power of the machine publishes the
#   status and firmware of the target, the power services their outlet,
#   the storage services their storage and the server the target lock;
# - only services change the agent state, mechanisms (e.g. the image
#   writer) report to their service which records it;
# - only values changing at the pace of the lifecycle enter State (no
#   counters, no per-tick writes).

# System imports
import contextlib
import dataclasses
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

# Local imports
import mtda.constants as CONSTS
from mtda.session_id import Session

TARGET_LOCKED = 'target is locked'


@dataclass(frozen=True)
class IdleState:
    """Idle power off of the target: its timeout (seconds, 0 when
    disabled) and when the target is powered off (time.time(), None when
    the countdown is not armed). While the target is locked, the target
    is powered off once the timeout elapsed after the lock ended (see
    idle_deadline())."""
    timeout: int = 0
    deadline: Optional[float] = None


@dataclass(frozen=True)
class State:
    """Snapshot of the state of the agent. Snapshots are never changed:
    changes create new ones (dataclasses.replace(), the dictionaries are
    replaced as well)."""
    # target lock: session owning it, when it expires and why it was taken
    owner: Optional[Session] = None
    owner_deadline: Optional[float] = None
    owner_reason: Optional[str] = None
    stopping: bool = False
    idle: IdleState = field(default_factory=IdleState)


def what(name):
    """How the name storage is called in messages."""
    if name in (None, CONSTS.STORAGE.DEFAULT, 'primary', 'storage'):
        return 'storage'
    return f"storage '{name}'"


def idle_deadline(state):
    """When the idle target is powered off (time.time()), None if the
    countdown is not armed: the timeout after the end of the target lock
    while it is locked (extending the lock postpones it), the recorded
    deadline otherwise."""
    idle = state.idle
    if idle.deadline is None:
        return None
    if state.owner is not None and state.owner_deadline is not None:
        return state.owner_deadline + idle.timeout
    return idle.deadline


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


def _name(session):
    return session.name if session is not None else None


def _remaining(deadline, now):
    if deadline is None:
        return None
    return max(0, int(round(deadline - now)))


def describe_state(state, now=None):
    """JSON-serializable description of state for consumers: the idle
    power off and the target lock (remaining seconds at now, time.time() if None). Sessions are given
    by their name only."""
    now = time.time() if now is None else now
    return {
        'idle': {'timeout': state.idle.timeout,
                 'remaining': _remaining(idle_deadline(state), now)},
        'lock': {'owner': _name(state.owner),
                 'remaining': (_remaining(state.owner_deadline, now)
                               if state.owner is not None else None),
                 'reason': state.owner_reason},
        'stopping': state.stopping,
    }


# -- AgentState ---------------------------------------------------------------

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


class _LockListener:
    """Handle of a lock listener (see AgentState.add_lock_listener())."""

    def __init__(self, state, listener):
        self._state = state
        self._listener = listener

    def cancel(self):
        """Remove the listener (idempotent)."""
        state, self._state = self._state, None
        if state is not None:
            state._remove_lock_listener(self._listener)


class AgentState:
    """Current state of the agent, shared by the power of the machine, the
    storage services and the session manager.

    The power of the target is described by plain values (properties
    protected by a lock): set by the power of the machine (see
    mtda.machine.power.MachinePower, which serializes its operations with
    an OperationLock) and read by any thread. The target lock and the idle
    power off are still described by snapshots (State) behind a condition
    variable.

    The state publishes no event: the owner of a change publishes it."""

    def __init__(self):
        # inactivity of the owner of the target lock after which the lock
        # is released (seconds)
        self.lock_timeout = CONSTS.DEFAULTS.LOCK_TIMEOUT * 60
        self._cond = threading.Condition()
        self._state = State()
        self._lock_listeners = []
        # protects the plain values below
        self._mutex = threading.Lock()
        self._power_status = CONSTS.POWER.UNSURE
        self._power_busy = False
        self._on_since = None
        self._backend_status = None
        self._firmware = None

    # -- power of the target -------------------------------------------------

    def _get(self, attr):
        with self._mutex:
            return getattr(self, attr)

    def _put(self, attr, value):
        with self._mutex:
            setattr(self, attr, value)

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

    # -- target lock and idle power off --------------------------------------

    def add_lock_listener(self, listener):
        """Register a callback listener(old_owner, new_owner) invoked on
        lock changes (Session objects, None when unlocked). Listeners are
        called by the thread changing the lock, they must not block.
        Returns a handle whose cancel() removes the listener."""
        self._lock_listeners.append(listener)
        return _LockListener(self, listener)

    def _remove_lock_listener(self, listener):
        try:
            self._lock_listeners.remove(listener)
        except ValueError:
            pass

    def snapshot(self):
        """Current State (snapshots are never changed)."""
        with self._cond:
            return self._state

    # -- changes -------------------------------------------------------------

    def _apply(self, state):
        """Make state the current one (with the lock held)."""
        old = self._state
        if state is old:
            return
        self._state = state
        self._cond.notify_all()

    def update(self, fn):
        """Apply fn(state) -> state, a change that is not reserved (target
        lock, registration of resources...). Returns the new state."""
        with self._cond:
            old = self._state
            self._apply(fn(self._state))
            state = self._state
        if old.owner != state.owner:
            for listener in list(self._lock_listeners):
                try:
                    listener(old.owner, state.owner)
                except Exception:
                    pass
        return state

    def set_stopping(self, stopping=True):
        """Record that the agent is stopping."""
        self.update(lambda state: dataclasses.replace(state,
                                                      stopping=stopping))

    def set_idle(self, **changes):
        """Change the idle power off (see IdleState), also while the power
        is in transition. Returns the previous IdleState."""
        previous = []

        def change(state):
            previous.append(state.idle)
            idle = dataclasses.replace(state.idle, **changes)
            if idle == state.idle:
                return state
            return dataclasses.replace(state, idle=idle)
        self.update(change)
        return previous[0]

    # -- target lock ---------------------------------------------------------

    @staticmethod
    def _now(now):
        return time.time() if now is None else now

    @staticmethod
    def _unlocked(state, now):
        """state without target lock: an armed idle countdown is postponed
        to the full timeout from now (the target is powered off once the
        timeout elapsed after the lock ended)."""
        idle = state.idle
        if idle.deadline is not None:
            idle = dataclasses.replace(
                idle, deadline=max(idle.deadline, now + idle.timeout))
        return dataclasses.replace(state, owner=None, owner_deadline=None,
                                   owner_reason=None, idle=idle)

    def lock(self, session, duration=None, now=None, reason=None):
        """Lock the target for session, returns whether it was (False if it
        is already locked by another owner, see Session.same_owner()).
        Re-arms the deadline if called again by the owner, the session
        then replaces the owner one (its name may differ)."""
        if session is None:
            return False

        if duration is None or duration == 0:
            duration = max(1, self.lock_timeout // 60)
        max_duration = getattr(CONSTS.DEFAULTS, 'MAX_LOCK_TIMEOUT', 240)
        if not isinstance(duration, int) or duration < 1 or duration > max_duration:
            raise ValueError(f"duration must be between 1 and {max_duration} minutes")

        reason = str(reason).strip() if reason else None

        deadline = self._now(now) + duration * 60
        locked = []

        def change(state):
            if state.owner is not None:
                if state.owner.same_owner(session):
                    locked.append(True)
                    effective_reason = reason if reason is not None else state.owner_reason
                    return dataclasses.replace(state, owner=session,
                                               owner_deadline=deadline,
                                               owner_reason=effective_reason)
                return state
            locked.append(True)
            return dataclasses.replace(state, owner=session,
                                       owner_deadline=deadline,
                                       owner_reason=reason)
        self.update(change)
        return bool(locked)

    def unlock(self, session, now=None):
        """Unlock the target if locked by the owner of session, returns
        whether it was."""
        if session is None:
            return False
        now = self._now(now)
        unlocked = []

        def change(state):
            if state.owner is None or not state.owner.same_owner(session):
                return state
            unlocked.append(True)
            return self._unlocked(state, now)
        self.update(change)
        return bool(unlocked)

    def owner_of(self):
        """Public identity (name) of the session owning the target lock,
        None if the target is not locked."""
        owner = self.snapshot().owner
        return owner.name if owner is not None else None

    def lock_info(self, session=None, now=None):
        """(locked, owner, remaining seconds, reason, is_owner) of the target
        lock for session, read from a single snapshot. A lock whose deadline
        has passed is reported as unlocked, even if it was not released yet
        (see expire_owner())."""
        s = self.snapshot()
        now = self._now(now)
        owner = s.owner
        if owner is not None and now >= (s.owner_deadline or 0):
            return False, None, 0, None, False
        is_owner = owner is not None and owner.same_owner(session)
        remaining = 0
        if s.owner_deadline is not None:
            remaining = max(0, int(round(s.owner_deadline - now)))
        return owner is not None, owner.name if owner is not None else None, \
            remaining, s.owner_reason, is_owner

    def expire_owner(self, now=None):
        """Release the target lock if its deadline has expired."""
        now = self._now(now)

        def change(state):
            if state.owner is None or now < (state.owner_deadline or 0):
                return state
            return self._unlocked(state, now)
        self.update(change)
