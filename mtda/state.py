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
# power of the target (and its boot firmware), the power outlets, the
# shared storages and their leases (with the stage of the write of an
# image), the target lock, the idle power off and whether the agent is
# stopping. It is described by immutable snapshots (State);
# deny_reason() holds the rules deciding whether an operation (Op) is
# allowed in a given state and diff_events() derives the events describing
# a change of state. describe_state() describes a snapshot for consumers.
#
# AgentState holds the current snapshot behind the only lock of the state
# (a condition variable), never held during I/O: operations reserve the
# resources they involve (reserve(): their transition is set, others wait
# for it to end), act without the lock (drivers, hooks, scripts...) and
# commit their changes (Reservation.commit()). Leases are stable states:
# operations conflicting with them are refused, not waited for.
#
# Principles:
# - state that consumers list lives in State, without shadow copies in
#   the services or mechanisms (e.g. the writer, the power controller);
# - events describing the state are derived by diff_events(), services
#   only notify() telemetry (e.g. WRITING) and actions (e.g. RELEASED);
# - only services change the agent state, mechanisms (e.g. the image
#   writer) report to their service which records it;
# - only values changing at the pace of the lifecycle enter State (no
#   counters, no per-tick writes).

# System imports
import dataclasses
import enum
import math
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

# Local imports
import mtda.constants as CONSTS
from mtda.constants import LEASE
from mtda.session_id import Session

TARGET_LOCKED = 'target is locked'


@dataclass(frozen=True)
class LeaseInfo:
    """Exclusive use of a shared storage by a session (see LEASE): only
    its kind and session matter for the rules, its resources (NBD device,
    mounts, export...) are held by the storage service.

    The stage of a WRITE lease tells how the write of the image goes
    (LEASE.WRITING, LEASE.DONE or LEASE.FAILED, with the reason of the
    failure if known, see AgentState.set_write_stage()); None for the
    other kinds. They are ignored by deny_reason(), they are only
    published (see diff_events()) and listed."""

    VERBS = {LEASE.WRITE: 'written by',
             LEASE.EXPORT: 'exported to',
             LEASE.MOUNT: 'mounted by',
             LEASE.COPY: 'copied by'}
    # what is done to the storage, e.g. "storage sd written"
    ACTIONS = {LEASE.WRITE: 'written',
               LEASE.EXPORT: 'exported',
               LEASE.MOUNT: 'mounted',
               LEASE.COPY: 'copied'}

    kind: str
    session: Optional[Session] = None
    stage: Optional[str] = None
    reason: Optional[str] = None

    def describe(self):
        return f'{self.VERBS[self.kind]} {self.session}'

    @property
    def action(self):
        """What is done to the storage under this lease ("written",
        "exported"...; the kind if unknown)."""
        return self.ACTIONS.get(self.kind, self.kind)


@dataclass(frozen=True)
class PowerState:
    """Power of the target: its status, the operation in progress
    (transition), since when it is on (time.monotonic()) and the status
    reported by the backend of virtual machines (None for physical
    machines). firmware is the boot firmware of the machine (e.g. 'efi' or
    'legacy' for QEMU), None when the backend does not support firmware;
    it is read-only for consumers (switched by MachinePower.firmware())."""
    status: str = CONSTS.POWER.UNSURE
    transition: Optional[str] = None
    on_since: Optional[float] = None
    backend: Optional[str] = None
    firmware: Optional[str] = None


@dataclass(frozen=True)
class OutletState:
    """A power outlet: its status, the operation in progress (transition)
    and whether it powers external equipment (extern) rather than the
    target (a board outlet)."""
    status: str = CONSTS.POWER.UNSURE
    transition: Optional[str] = None
    extern: bool = False


@dataclass(frozen=True)
class StorageState:
    """A shared storage: where it is attached (location), whether it may
    be swapped while the target is on (hotplug), its lease and the
    operation in progress (transition)."""
    location: str = CONSTS.STORAGE.UNKNOWN
    hotplug: bool = False
    lease: Optional[LeaseInfo] = None
    transition: Optional[str] = None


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
    power: PowerState = field(default_factory=PowerState)
    outlets: Dict[str, OutletState] = field(default_factory=dict)
    storages: Dict[str, StorageState] = field(default_factory=dict)
    # target lock: session owning it, when it expires and why it was taken
    owner: Optional[Session] = None
    owner_deadline: Optional[float] = None
    owner_reason: Optional[str] = None
    stopping: bool = False
    idle: IdleState = field(default_factory=IdleState)


class Op(enum.Enum):
    """Operations checked by deny_reason()."""
    # power of the target
    POWER_ON = 'power on'
    POWER_OFF = 'power off'
    POWER_TOGGLE = 'power toggle'
    FIRMWARE = 'firmware'
    # power outlets
    OUTLET_ON = 'outlet on'
    OUTLET_OFF = 'outlet off'
    OUTLET_TOGGLE = 'outlet toggle'
    # shared storages
    TO_HOST = 'to host'
    TO_TARGET = 'to target'
    LEASE_WRITE = 'write'
    LEASE_MOUNT = 'mount'
    LEASE_EXPORT = 'export'
    LEASE_COPY = 'copy'
    # mount more partitions
    MOUNT = 'mount more'
    COMMIT = 'commit'
    ROLLBACK = 'rollback'
    RELEASE = 'release'
    # read the layout of the medium
    INSPECT = 'inspect'
    # end a lease (by its holder or the agent), never denied
    END = 'end'


POWER_OPS = frozenset({Op.POWER_ON, Op.POWER_OFF, Op.POWER_TOGGLE,
                       Op.FIRMWARE})
OUTLET_OPS = frozenset({Op.OUTLET_ON, Op.OUTLET_OFF, Op.OUTLET_TOGGLE})
LEASE_OPS = {Op.LEASE_WRITE: LEASE.WRITE,
             Op.LEASE_MOUNT: LEASE.MOUNT,
             Op.LEASE_EXPORT: LEASE.EXPORT,
             Op.LEASE_COPY: LEASE.COPY}
STORAGE_OPS = frozenset({Op.TO_HOST, Op.TO_TARGET, Op.MOUNT, Op.COMMIT,
                         Op.ROLLBACK, Op.RELEASE, Op.INSPECT, Op.END} |
                        set(LEASE_OPS))


def what(name):
    """How the name storage is called in messages."""
    if name in (None, CONSTS.STORAGE.DEFAULT, 'primary', 'storage'):
        return 'storage'
    return f"storage '{name}'"


def _in_use(lease, name=None):
    return f'shared {what(name)} in use ({lease.describe()})'


def _power_on_reason(state):
    """Why the target may not be powered on: storages that are not
    hotplugged are attached to it, they may not be leased."""
    for name, storage in state.storages.items():
        if not storage.hotplug and storage.lease is not None:
            return _in_use(storage.lease, name)
    return None


def _power_reason(state, storage):
    """Why storage may not be swapped because of the power of the target
    (unless hotplugged, it shall be known to be off)."""
    if not storage.hotplug:
        if state.power.status == CONSTS.POWER.ON:
            return 'target is on'
        if state.power.status != CONSTS.POWER.OFF:
            return 'target power is unknown'
    return None


def same_owner(s1, s2):
    """Whether sessions s1 and s2 belong to the same owner (see
    Session.same_owner()), None (the agent itself) only matching None."""
    if s1 is None:
        return s2 is None
    return s1.same_owner(s2)


def deny_reason(state, op, session=None, name=None, force=False):
    """Why op may not be run by session (on the name storage or outlet) in
    state, None if it may. Force only applies to RELEASE (the lease of
    another session or a copy is released)."""
    if op == Op.POWER_ON:
        return _power_on_reason(state)
    if op == Op.POWER_TOGGLE:
        if state.power.status == CONSTS.POWER.OFF:
            return _power_on_reason(state)
        return None
    if op == Op.FIRMWARE:
        # the target is powered off and on again
        if state.power.status == CONSTS.POWER.ON:
            return _power_on_reason(state)
        return None
    if op not in STORAGE_OPS:
        return None

    storage = state.storages.get(name)
    if storage is None:
        return 'no shared storage device'
    lease = storage.lease

    if op == Op.END:
        return None
    if op == Op.TO_HOST:
        reason = _power_reason(state, storage)
        if reason is None and lease is not None:
            reason = _in_use(lease)
        return reason
    if op == Op.TO_TARGET:
        if lease is None:
            return None
        reason = _in_use(lease)
        if (same_owner(lease.session, session) and
                lease.kind in (LEASE.MOUNT, LEASE.EXPORT)):
            reason += ", run 'storage umount' first"
        return reason
    if op == Op.MOUNT:
        if (lease is not None and lease.kind == LEASE.MOUNT and
                same_owner(lease.session, session)):
            return None
        op = Op.LEASE_MOUNT
    if op in LEASE_OPS:
        if state.stopping:
            return 'the agent is stopping'
        if lease is not None:
            return _in_use(lease)
        if storage.location != CONSTS.STORAGE.ON_HOST:
            if op == Op.LEASE_WRITE:
                return 'shared storage not attached to host'
            reason = _power_reason(state, storage)
            if reason is not None:
                return ('shared storage cannot be attached to the host: '
                        f'{reason}')
        return None
    if op in (Op.COMMIT, Op.ROLLBACK):
        if lease is not None:
            return _in_use(lease)
        if _power_reason(state, storage) is not None:
            return 'storage is locked'
        return None
    if op == Op.RELEASE:
        if lease is None or force:
            return None
        if not same_owner(lease.session, session):
            return _in_use(lease)
        if lease.kind == LEASE.COPY:
            return 'files are being copied'
        return None
    if op == Op.INSPECT:
        if lease is None:
            if storage.location != CONSTS.STORAGE.ON_HOST:
                return 'shared storage not attached to host'
            return None
        # mounts and copies attached the medium, it may be inspected
        if lease.kind in (LEASE.WRITE, LEASE.EXPORT):
            return _in_use(lease)
        return None
    return None


def storage_locked(state, name, session=None):
    """Why the name storage may not be swapped now (by session), None if it may."""
    return (deny_reason(state, Op.TO_HOST, session, name) or
            deny_reason(state, Op.TO_TARGET, session, name))


def storage_status_text(state, name):
    """Status of the name storage as reported by the agent status: its
    location followed by its lease if any, STORAGE.UNKNOWN if there is no
    such storage."""
    storage = state.storages.get(name)
    if storage is None:
        return CONSTS.STORAGE.UNKNOWN
    if storage.lease is not None:
        return f'{storage.location} ({storage.lease.describe()})'
    return storage.location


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


def outlet_status(state, name):
    """Recorded status of the name outlet, POWER.UNSURE if there is no such
    outlet."""
    outlet = state.outlets.get(name)
    return CONSTS.POWER.UNSURE if outlet is None else outlet.status


def board_statuses(state):
    """Statuses the power of the target is derived from: the one reported
    by the backend (virtual machines) and those of the board outlets
    (outlets that are not extern)."""
    statuses = []
    if state.power.backend is not None:
        statuses.append(state.power.backend)
    statuses.extend(outlet.status for outlet in state.outlets.values()
                    if not outlet.extern)
    return statuses


def has_board_power(state):
    """Whether board outlets (outlets that are not extern) power the
    target."""
    return any(not outlet.extern for outlet in state.outlets.values())


def target_status(state):
    """Power status of the target derived from board_statuses(): UNSURE if
    any of them is UNSURE, else ON if any of them is ON, else OFF. None
    without any of them (the status of the target is not known)."""
    statuses = board_statuses(state)
    if not statuses:
        return None
    if any(s not in (CONSTS.POWER.ON, CONSTS.POWER.OFF) for s in statuses):
        return CONSTS.POWER.UNSURE
    if CONSTS.POWER.ON in statuses:
        return CONSTS.POWER.ON
    return CONSTS.POWER.OFF


def _on_since(power, status):
    """When the target is on since once its status became status."""
    if status == CONSTS.POWER.ON:
        return power.on_since if power.on_since is not None \
            else time.monotonic()
    if status == CONSTS.POWER.OFF:
        return None
    return power.on_since


def _derive(state):
    """state with the power status of the target derived from the
    backend and the board outlets (see target_status()), unless the power
    is in transition (the operation in progress sets it) or nothing powers
    it. Returns (state, whether the status changed)."""
    power = state.power
    if power.transition is not None:
        return state, False
    status = target_status(state)
    if status is None or status == power.status:
        return state, False
    power = dataclasses.replace(power, status=status,
                                on_since=_on_since(power, status))
    return dataclasses.replace(state, power=power), True


def _write_events(name, old, new):
    """Events (kind, info) describing the write of an image to the name
    storage from its old to its new lease: STORAGE <name> OPENED <session>
    once a WRITE lease appears, INITIALIZED once its stage becomes DONE,
    CORRUPTED [reason] once it becomes FAILED."""
    if new is None or new.kind != LEASE.WRITE:
        return []
    events = []
    same = (old is not None and old.kind == LEASE.WRITE and
            old.session == new.session)
    if not same:
        info = f'{name} {CONSTS.STORAGE.OPENED}'
        if new.session is not None:
            info += f' {new.session}'
        events.append((CONSTS.EVENTS.STORAGE, info))
    stage = old.stage if same else None
    if new.stage != stage:
        if new.stage == LEASE.DONE:
            events.append((CONSTS.EVENTS.STORAGE,
                           f'{name} {CONSTS.STORAGE.INITIALIZED}'))
        elif new.stage == LEASE.FAILED:
            info = f'{name} {CONSTS.STORAGE.CORRUPTED}'
            if new.reason:
                info += f' {new.reason}'
            events.append((CONSTS.EVENTS.STORAGE, info))
    return events


def diff_events(old, new):
    """Events (kind, info) describing the changes from the old to the new
    state: TARGET <status> (power of the target), FIRMWARE <mode> (boot
    firmware of the target), POWER <name> <status> (power outlets),
    STORAGE <name> HOST|TARGET, STORAGE <name> LOCKED <reason> / UNLOCKED
    <location>, STORAGE <name> OPENED <session> / INITIALIZED / CORRUPTED
    [reason] (write of an image, see LeaseInfo.stage), SESSION
    LOCKED|UNLOCKED <session>. Resources added or removed (e.g. when the
    configuration is loaded), the initial firmware and transitions are not
    reported."""
    events: List[Tuple[str, str]] = []
    if old.power.status != new.power.status:
        events.append((CONSTS.EVENTS.TARGET, new.power.status))
    if (old.power.firmware is not None and new.power.firmware is not None
            and old.power.firmware != new.power.firmware):
        events.append((CONSTS.EVENTS.FIRMWARE, new.power.firmware))
    for name, outlet in new.outlets.items():
        previous = old.outlets.get(name)
        if previous is not None and previous.status != outlet.status:
            events.append((CONSTS.EVENTS.POWER, f'{name} {outlet.status}'))
    for name, storage in new.storages.items():
        previous = old.storages.get(name)
        if previous is None:
            continue
        if (previous.location != storage.location and storage.location in
                (CONSTS.STORAGE.ON_HOST, CONSTS.STORAGE.ON_TARGET)):
            events.append((CONSTS.EVENTS.STORAGE,
                           f'{name} {storage.location}'))
        was, locked = storage_locked(old, name), storage_locked(new, name)
        if was != locked:
            if locked is not None:
                events.append((CONSTS.EVENTS.STORAGE,
                               f'{name} {CONSTS.STORAGE.LOCKED} {locked}'))
            else:
                events.append((CONSTS.EVENTS.STORAGE,
                               f'{name} {CONSTS.STORAGE.UNLOCKED} '
                               f'{storage.location}'))
        events.extend(_write_events(name, previous.lease, storage.lease))
    old_owner = old.owner.name if old.owner is not None else None
    new_owner = new.owner.name if new.owner is not None else None
    if old_owner != new_owner:
        if old_owner is not None:
            events.append((CONSTS.EVENTS.SESSION,
                           f'{CONSTS.SESSION.UNLOCKED} {old_owner}'))
        if new_owner is not None:
            events.append((CONSTS.EVENTS.SESSION,
                           f'{CONSTS.SESSION.LOCKED} {new_owner}'))
    return events


def _name(session):
    return session.name if session is not None else None


def _remaining(deadline, now):
    if deadline is None:
        return None
    return max(0, int(round(deadline - now)))


def describe_state(state, now=None):
    """JSON-serializable description of state for consumers: the power of
    the target (uptime in seconds, None when off), the outlets, the
    storages and their leases, the idle power off and the target lock
    (remaining seconds at now, time.time() if None). Sessions are given
    by their name only."""
    now = time.time() if now is None else now
    power = state.power
    uptime = None
    if power.on_since is not None:
        uptime = max(0.0, time.monotonic() - power.on_since)
    storages = {}
    for name, storage in state.storages.items():
        lease = storage.lease
        if lease is not None:
            lease = {'kind': lease.kind, 'session': _name(lease.session),
                     'stage': lease.stage, 'reason': lease.reason}
        storages[name] = {'location': storage.location,
                          'hotplug': storage.hotplug,
                          'lease': lease,
                          'transition': storage.transition}
    return {
        'power': {'status': power.status,
                  'transition': power.transition,
                  'uptime': uptime,
                  'backend': power.backend,
                  'firmware': power.firmware},
        'outlets': {name: {'status': outlet.status,
                           'transition': outlet.transition,
                           'extern': outlet.extern}
                    for name, outlet in state.outlets.items()},
        'storages': storages,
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
    """An operation was refused (see deny_reason())."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Busy(TimeoutError):
    """A resource stayed in transition for too long."""


# timeout of the reservations that may not fail (e.g. ending a lease)
FOREVER = math.inf


# keys of the resources of the state
POWER_KEY = ('power',)


def outlet_key(name):
    return ('outlet', name)


def storage_key(name):
    return ('storage', name)


def describe(key):
    """How the key resource is called in messages."""
    if key == POWER_KEY:
        return 'power'
    if key[0] == 'outlet':
        return f"power outlet '{key[1]}'"
    return what(key[1])


def resource(state, key):
    """The key resource of state, None if there is none."""
    if key == POWER_KEY:
        return state.power
    if key[0] == 'outlet':
        return state.outlets.get(key[1])
    return state.storages.get(key[1])


def with_resource(state, key, **changes):
    """state with changes made to the key resource (if there is one)."""
    current = resource(state, key)
    if current is None:
        return state
    new = dataclasses.replace(current, **changes)
    if key == POWER_KEY:
        return dataclasses.replace(state, power=new)
    attr = 'outlets' if key[0] == 'outlet' else 'storages'
    items = dict(getattr(state, attr))
    items[key[1]] = new
    return dataclasses.replace(state, **{attr: items})


def involved(state, op, name=None):
    """Keys of the resources involved in op, its main resource first: the
    power of the target and the storages attached to it when it is powered
    on (not hotplugged) for power operations, the name outlet or storage
    otherwise. The outlets following the power of the target are reserved
    by the power operations while they are switched only (power scripts
    may switch them)."""
    if op in POWER_OPS:
        return ((POWER_KEY,) +
                tuple(storage_key(n) for n, storage in state.storages.items()
                      if not storage.hotplug))
    if op in OUTLET_OPS:
        return (outlet_key(name),)
    if op in STORAGE_OPS:
        return (storage_key(name),)
    return ()


class Reservation:
    """Resources reserved for an operation (see AgentState.reserve()): the
    operation acts (without the lock of the state) and then commits its
    changes to its main resource (the power of the target, the outlet or
    the storage) or aborts. Used as a context manager, the reservation is
    aborted unless it was committed.

    Changes of the other reserved resources may be made meanwhile by the
    thread holding the reservation (AgentState.set_*()), e.g. the
    location of the storages attached to the target when it is powered
    on."""

    def __init__(self, agent_state, op, keys, session, name):
        self.op = op
        self.keys = keys
        self.session = session
        self.name = name
        self._agent_state = agent_state
        self._events = []
        self._ended = False

    @property
    def state(self):
        """Current snapshot of the state."""
        return self._agent_state.snapshot()

    def check(self, op, force=False):
        """Raise Denied if op may not be run (by the session of the
        reservation) in the current state, e.g. once a toggle knows what it
        is about to do."""
        self._agent_state.check(op, self.session, self.name, force)

    def emit(self, kind, info):
        """Publish an event describing an action once the reservation ends
        (before the events derived from its changes)."""
        self._events.append((kind, info))

    def commit(self, **changes):
        """Apply changes to the main resource and end the reservation."""
        self._end(changes)

    def abort(self):
        """End the reservation without (further) change."""
        self._end({})

    def _end(self, changes):
        if self._ended:
            raise RuntimeError(f'{self.op.value}: the reservation already '
                               'ended')
        self._ended = True
        self._agent_state._release(self, changes, self._events)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if not self._ended:
            self.abort()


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
    """Current state of the agent (see State), shared by the power of the
    machine, the outlets, the storage services and the session manager.

    A single lock (a condition variable) protects it. It is only held to
    check, reserve and commit, never while drivers, hooks, scripts or
    external commands are run. Operations follow the reserve -> act ->
    commit pattern:

    - reserve() waits until none of the resources involved in the
      operation (see involved()) is in transition, raises Denied if the
      rules (deny_reason()) refuse the operation and sets the transition
      of these resources (other operations involving them wait),
    - the operation acts without the lock held,
    - Reservation.commit() applies its changes and clears the
      transitions.

    The events describing the changes of the state (see diff_events())
    are published through server.notify() once the lock was released, in
    the order of the changes.

    The power status of the target is derived from the status of the
    backend and of the board outlets when they are recorded while the
    power is not in transition (changes made outside of the agent, see
    target_status()): the power observer (see set_power_observer()) is
    then called. A power operation in progress sets the status itself.

    Besides the resources, the state records facts for consumers that
    no rule uses: the boot firmware (PowerState.firmware), the stage of
    the write of an image (LeaseInfo.stage, see set_write_stage()) and
    the idle power off (State.idle, see set_idle(); the countdown is
    postponed when the target lock is released, see idle_deadline())."""

    def __init__(self, server=None):
        self.server = server
        # inactivity of the owner of the target lock after which the lock
        # is released (seconds)
        self.lock_timeout = CONSTS.DEFAULTS.LOCK_TIMEOUT * 60
        self._cond = threading.Condition()
        self._state = State()
        # thread holding the reservation of each resource in transition (the
        # Thread object: identifiers of threads that ended are reused)
        self._holders = {}
        # events waiting to be published
        self._events = []
        self._publishing = threading.RLock()
        self._power_observer = None
        self._lock_listeners = []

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

    def lease_holders(self):
        """(storage name, LeaseInfo) of the leased storages of the current
        snapshot, in storage order."""
        return [(name, storage.lease)
                for name, storage in self.snapshot().storages.items()
                if storage.lease is not None]

    def held(self):
        """Whether the calling thread holds the lock of the state."""
        return self._cond._is_owned()

    # -- changes -------------------------------------------------------------

    def _apply(self, state):
        """Make state the current one (with the lock held)."""
        old = self._state
        if state is old:
            return
        self._state = state
        self._events.extend(diff_events(old, state))
        self._cond.notify_all()

    def _publish(self):
        """Publish the pending events, without the lock held."""
        with self._publishing:
            while True:
                with self._cond:
                    events, self._events = self._events, []
                if not events:
                    return
                if self.server is not None:
                    for kind, info in events:
                        self.server.notify(kind, info)

    def update(self, fn):
        """Apply fn(state) -> state, a change that is not reserved (target
        lock, registration of resources...). Returns the new state."""
        with self._cond:
            old = self._state
            self._apply(fn(self._state))
            state = self._state
        self._publish()
        if old.owner != state.owner:
            for listener in list(self._lock_listeners):
                try:
                    listener(old.owner, state.owner)
                except Exception:
                    pass
        return state

    def _set(self, key, changes, expected=None):
        me = threading.current_thread()
        with self._cond:
            current = resource(self._state, key)
            if current is None or (current.transition is not None and
                                   self._holders.get(key) != me):
                return False
            if expected is not None and current is not expected:
                return False
            if key == POWER_KEY and 'status' in changes and \
                    'on_since' not in changes:
                changes = dict(changes, on_since=_on_since(
                    current, changes['status']))
            state = with_resource(self._state, key, **changes)
            derived = False
            if key[0] == 'outlet' or (key == POWER_KEY and
                                      'status' not in changes):
                state, derived = _derive(state)
            self._apply(state)
        self._publish()
        if derived:
            self._observe()
        return True

    def _observe(self):
        """Call the power observer with the current power status (the
        calls are serialized: they are made in the order of the
        changes)."""
        observer = self._power_observer
        if observer is None:
            return
        with self._publishing:
            status = self.snapshot().power.status
            try:
                observer(status)
            except Exception as e:
                if self.server is not None:
                    self.server.error(f'power observer failed: '
                                      f'{str(e) or type(e).__name__}')

    def set_power_observer(self, callback):
        """Call callback(status) when the power status of the target was
        derived from a change of the backend or of the board outlets made
        outside of a power operation (see target_status()), without any
        lock held."""
        self._power_observer = callback

    def record(self, key, attr, read):
        """Record the value returned by read() (e.g. the status reported by
        a driver, read without the lock held) as attr of the key resource,
        unless it is in transition for another thread or it changed while
        it was read (the value may then be stale). Returns whether it was
        recorded."""
        me = threading.current_thread()
        with self._cond:
            current = resource(self._state, key)
            if current is None or (current.transition is not None and
                                   self._holders.get(key) != me):
                return False
        return self._set(key, {attr: read()}, expected=current)

    def set_power(self, **changes):
        """Change the power of the target, unless it is in transition for
        another thread (e.g. a change detected by the status thread while
        the agent powers the target on or off). Returns whether it was
        changed. on_since follows the status unless given."""
        return self._set(POWER_KEY, changes)

    def set_outlet(self, name, **changes):
        """Change the name outlet (see set_power())."""
        return self._set(outlet_key(name), changes)

    def set_storage(self, name, **changes):
        """Change the name storage (see set_power())."""
        return self._set(storage_key(name), changes)

    def set_write_stage(self, name, session, stage, reason=None):
        """Record the stage of the write of an image to the name storage
        (LEASE.WRITING, DONE or FAILED, see LeaseInfo) if it is leased to
        session for a write (no-op once the lease ended or if another one
        replaced it). Never waits: the storage may be in transition (e.g.
        the writer thread finishing while the lease is being closed, the
        closing thread waiting for it). A failed write stays failed (e.g.
        the writer ending once the lease of a session that went inactive
        is closed). Returns whether it was changed."""
        changed = []

        def change(state):
            storage = state.storages.get(name)
            lease = storage.lease if storage is not None else None
            if (lease is None or lease.kind != LEASE.WRITE or
                    lease.session != session or
                    lease.stage == LEASE.FAILED or
                    (lease.stage, lease.reason) == (stage, reason)):
                return state
            changed.append(True)
            lease = dataclasses.replace(lease, stage=stage, reason=reason)
            return with_resource(state, storage_key(name), lease=lease)
        self.update(change)
        return bool(changed)

    def set_outlets(self, externs):
        """Register the outlets of externs ({name: extern}), replacing the
        previous ones (the status of the outlets that are kept is kept)."""
        def change(state):
            items = {name: dataclasses.replace(
                         state.outlets.get(name, OutletState()),
                         extern=bool(extern))
                     for name, extern in externs.items()}
            return dataclasses.replace(state, outlets=items)
        self.update(change)

    def register_storage(self, name, hotplug, location=None):
        """Register the name storage (or update its hotplug setting and its
        location if given)."""
        def change(state):
            current = state.storages.get(name)
            if current is None:
                current = StorageState()
            storage = dataclasses.replace(
                current, hotplug=hotplug,
                location=location or current.location)
            items = dict(state.storages)
            items[name] = storage
            return dataclasses.replace(state, storages=items)
        self.update(change)

    def retain_storages(self, names):
        """Forget the storages not in names."""
        names = set(names)
        self.update(lambda state: dataclasses.replace(
            state, storages={name: storage
                             for name, storage in state.storages.items()
                             if name in names}))

    def set_stopping(self, stopping=True):
        """Refuse new leases (the agent is stopping)."""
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

    # -- operations ----------------------------------------------------------

    def check(self, op, session=None, name=None, force=False):
        """Raise Denied if op may not be run in the current state (see
        deny_reason()), without reserving anything."""
        reason = deny_reason(self.snapshot(), op, session, name, force)
        if reason is not None:
            raise Denied(reason)

    def reserve(self, op, session=None, name=None, force=False,
                transition=None, timeout=None):
        """Reserve the resources involved in op (run by session on the name
        outlet or storage): wait until they are not in transition (up to
        timeout seconds, STATE.WAIT_TIMEOUT if None, then raise Busy; FOREVER
        never gives up), raise Denied if op may not be run and set their
        transition (op if None). Raises RuntimeError at once if the calling
        thread already reserved one of them (e.g. a power script powering the
        target on). Returns the Reservation."""
        if timeout is None:
            timeout = CONSTS.STATE.WAIT_TIMEOUT
        if transition is None:
            transition = op.value
        me = threading.current_thread()
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                keys = involved(self._state, op, name)
                busy = None
                for key in keys:
                    current = resource(self._state, key)
                    if current is None or current.transition is None:
                        continue
                    if self._holders.get(key) == me:
                        raise RuntimeError(
                            f'cannot {op.value} while {describe(key)} is '
                            f'busy ({current.transition}) for the same '
                            'operation (e.g. from a power script or hook)')
                    if busy is None:
                        busy = key, current.transition
                if busy is None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Busy(f'{describe(busy[0])} busy ({busy[1]}), gave '
                               f'up after {timeout:g} s')
                self._cond.wait(None if remaining == FOREVER else remaining)

            reason = deny_reason(self._state, op, session, name, force)
            if reason is not None:
                raise Denied(reason)
            state = self._state
            for key in keys:
                if resource(state, key) is not None:
                    state = with_resource(state, key, transition=transition)
                    self._holders[key] = me
            # transitions are not reported
            self._state = state
        return Reservation(self, op, keys, session, name)

    def _release(self, reservation, changes, events):
        """End reservation, applying changes to its main resource."""
        with self._cond:
            state = self._state
            for key in reservation.keys:
                state = with_resource(state, key, transition=None)
                self._holders.pop(key, None)
            if changes and reservation.keys:
                state = with_resource(state, reservation.keys[0], **changes)
            self._events.extend(events)
            self._apply(state)
        self._publish()

    def settled(self, key, timeout=None):
        """The key resource once it is not in transition, waiting up to
        timeout seconds (STATE.WAIT_TIMEOUT if None, then raise Busy) for
        the operation in progress to end. Returned at once (in transition)
        to the thread that reserved it. None if there is no such resource.
        """
        if timeout is None:
            timeout = CONSTS.STATE.WAIT_TIMEOUT
        me = threading.current_thread()
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                current = resource(self._state, key)
                if (current is None or current.transition is None or
                        self._holders.get(key) == me):
                    return current
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Busy(f'{describe(key)} busy ({current.transition}),'
                               f' gave up after {timeout:g} s')
                self._cond.wait(remaining)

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

    def owner_reason(self):
        """Reason given for the target lock, None if not set or unlocked."""
        return self.snapshot().owner_reason

    def owner_remaining(self, now=None):
        """Remaining duration of the target lock in seconds, 0 if unlocked."""
        s = self.snapshot()
        if s.owner_deadline is None:
            return 0
        return max(0, int(round(s.owner_deadline - self._now(now))))

    def lock_state(self, session=None, now=None):
        """(locked, owner, is_owner) of the target lock for session."""
        locked, owner, _, _, is_owner = self.lock_info(session, now)
        return locked, owner, is_owner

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
