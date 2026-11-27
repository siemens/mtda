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
# shared storages (their location and holder), the target lock, the idle
# power off and whether the agent is stopping. It is described by
# immutable snapshots (State); diff_events() derives the events describing
# a change of state (power, outlets, firmware and target lock: the storage
# services publish their events themselves). describe_state() describes a
# snapshot for consumers.
#
# AgentState holds the current snapshot behind the only lock of the state
# (a condition variable), never held during I/O: operations reserve the
# resources they involve (reserve(): their transition is set, others wait
# for it to end), act without the lock (drivers, hooks, scripts...) and
# commit their changes (Reservation.commit()).
#
# Why coordination is needed (invariants):
# - power vs non-hotplug storage: such a storage may only be swapped while
#   the target is off, and the target may only be powered on while no
#   session holds such a storage. The storage service holds the invariant
#   itself: the target locks the storage (holder TARGET, see
#   mtda.services.storage) before it is powered on and as long as it is
#   not known to be off, sessions may then not lock it and the target is
#   not powered on while a session holds it;
# - one operation per resource: two power ons or two switches of an outlet
#   must not interleave;
# - the status poller must not overwrite a status while an operation is
#   switching it (record()).
#
# Principles:
# - state that consumers list lives in State, without shadow copies in
#   the services or mechanisms (e.g. the writer, the power controller);
# - events describing the power, the outlets, the firmware and the target
#   lock are derived by diff_events(), the storage services publish theirs
#   (location, LOCKED/UNLOCKED, writes) when they change them, services
#   notify() telemetry (e.g. WRITING) and actions (e.g. RELEASED);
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
from mtda.session_id import Session

TARGET_LOCKED = 'target is locked'


class Holder:
    """A holder of a shared storage that is not a session (see TARGET and
    AGENT): it is only the same owner as itself."""

    def __init__(self, name, description):
        self.name = name
        self._description = description

    def same_owner(self, other):
        return other is self

    def __str__(self):
        return self._description

    def __repr__(self):
        return f'Holder({self.name!r})'


# the target holds the shared storages that cannot be hotplugged while it
# is not known to be off
TARGET = Holder('target', 'the target')
# the agent itself (operations without a session, e.g. from power scripts)
AGENT = Holder('agent', 'the agent')


def holder_of(session):
    """Holder of a storage locked by session (AGENT if None)."""
    return AGENT if session is None else session


def holder_name(holder):
    """How holder (a Session, TARGET or AGENT) is called in messages: the
    name of a session, "the target" or "the agent"."""
    if holder is None:
        return None
    if isinstance(holder, Session):
        return holder.name
    return str(holder)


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
    """A shared storage: where it is attached (location) and who holds it
    (locked_by: a Session, TARGET or AGENT, None when it is free, see
    mtda.services.storage)."""
    location: str = CONSTS.STORAGE.UNKNOWN
    locked_by: Optional[object] = None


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
    """Operations reserving resources of the state (see involved())."""
    # power of the target
    POWER_ON = 'power on'
    POWER_OFF = 'power off'
    POWER_TOGGLE = 'power toggle'
    FIRMWARE = 'firmware'
    # power outlets
    OUTLET_ON = 'outlet on'
    OUTLET_OFF = 'outlet off'
    OUTLET_TOGGLE = 'outlet toggle'


POWER_OPS = frozenset({Op.POWER_ON, Op.POWER_OFF, Op.POWER_TOGGLE,
                       Op.FIRMWARE})
OUTLET_OPS = frozenset({Op.OUTLET_ON, Op.OUTLET_OFF, Op.OUTLET_TOGGLE})


def what(name):
    """How the name storage is called in messages."""
    if name in (None, CONSTS.STORAGE.DEFAULT, 'primary', 'storage'):
        return 'storage'
    return f"storage '{name}'"


def same_owner(h1, h2):
    """Whether holders h1 and h2 (sessions, TARGET or AGENT) belong to the
    same owner (see Session.same_owner()), None only matching None. A
    session and TARGET or AGENT never do."""
    if h1 is None:
        return h2 is None
    return h1.same_owner(h2)


def storage_status_text(state, name):
    """Status of the name storage as reported by the agent status: its
    location followed by its holder if any, STORAGE.UNKNOWN if there is no
    such storage."""
    storage = state.storages.get(name)
    if storage is None:
        return CONSTS.STORAGE.UNKNOWN
    if storage.locked_by is not None:
        return f'{storage.location} (in use by ' \
               f'{holder_name(storage.locked_by)})'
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


def diff_events(old, new):
    """Events (kind, info) describing the changes from the old to the new
    state: TARGET <status> (power of the target), FIRMWARE <mode> (boot
    firmware of the target), POWER <name> <status> (power outlets),
    SESSION LOCKED|UNLOCKED <session>. Resources added or removed (e.g.
    when the configuration is loaded), the initial firmware and
    transitions are not reported. The storage services publish the events
    of the storages themselves."""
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
    storages and their holders, the idle power off and the target lock
    (remaining seconds at now, time.time() if None). Sessions are given
    by their name only."""
    now = time.time() if now is None else now
    power = state.power
    uptime = None
    if power.on_since is not None:
        uptime = max(0.0, time.monotonic() - power.on_since)
    storages = {name: {'location': storage.location,
                       'locked_by': holder_name(storage.locked_by)}
                for name, storage in state.storages.items()}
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
    """An operation was refused (e.g. a storage in use by another
    session)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Busy(TimeoutError):
    """A resource stayed in transition for too long."""


# timeout of the reservations that may not fail
FOREVER = math.inf


# keys of the resources of the state
POWER_KEY = ('power',)


def outlet_key(name):
    return ('outlet', name)


def describe(key):
    """How the key resource is called in messages."""
    if key == POWER_KEY:
        return 'power'
    return f"power outlet '{key[1]}'"


def resource(state, key):
    """The key resource of state, None if there is none."""
    if key == POWER_KEY:
        return state.power
    return state.outlets.get(key[1])


def with_resource(state, key, **changes):
    """state with changes made to the key resource (if there is one)."""
    current = resource(state, key)
    if current is None:
        return state
    new = dataclasses.replace(current, **changes)
    if key == POWER_KEY:
        return dataclasses.replace(state, power=new)
    items = dict(state.outlets)
    items[key[1]] = new
    return dataclasses.replace(state, outlets=items)


def with_storage(state, name, **changes):
    """state with changes made to the name storage (if there is one and
    they change it)."""
    current = state.storages.get(name)
    if current is None:
        return state
    new = dataclasses.replace(current, **changes)
    if new == current:
        return state
    items = dict(state.storages)
    items[name] = new
    return dataclasses.replace(state, storages=items)


def involved(state, op, name=None):
    """Keys of the resources involved in op: the power of the target for
    power operations, the name outlet for outlet operations. The outlets
    following the power of the target are reserved by the power
    operations while they are switched only (power scripts may switch
    them)."""
    if op in POWER_OPS:
        return (POWER_KEY,)
    if op in OUTLET_OPS:
        return (outlet_key(name),)
    return ()


class Reservation:
    """Resources reserved for an operation (see AgentState.reserve()): the
    operation acts (without the lock of the state) and then commits its
    changes to its main resource (the power of the target or the outlet)
    or aborts. Used as a context manager, the reservation is aborted
    unless it was committed.

    Changes of the reserved resource may be made meanwhile by the thread
    holding the reservation (AgentState.set_*()). The holder reads the
    state with AgentState.snapshot() and publishes events describing its
    actions itself (before commit() so that they precede the events
    derived from the committed changes)."""

    def __init__(self, agent_state, op, keys):
        self.op = op
        self.keys = keys
        self._agent_state = agent_state
        self._ended = False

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
        self._agent_state._release(self, changes)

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
      operation (see involved()) is in transition and sets their
      transition (other operations involving them wait),
    - the operation acts without the lock held,
    - Reservation.commit() applies its changes and clears the
      transitions.

    The thread holding a reservation is recorded per resource (_holders):
    only the holder may change a resource in transition, the status
    poller may not (see record()). A holder reserving one of its own
    resources again (e.g. a power script powering the target on) gets an
    error instead of deadlocking on itself.

    The shared storages are never reserved: their services lock them for
    the sessions using them and the target (see mtda.services.storage),
    the state only records where they are and who holds them
    (set_storage()).

    The events describing the changes of the state (see diff_events())
    are published through server.notify() once the lock was released, in
    the order of the changes.

    The power status of the target is derived from the status of the
    backend and of the board outlets when they are recorded while the
    power is not in transition (changes made outside of the agent, see
    target_status()): the power observer (see set_power_observer()) is
    then called. A power operation in progress sets the status itself.

    Besides the resources, the state records facts for consumers: the
    boot firmware (PowerState.firmware) and the idle power off (State.idle, see set_idle(); the countdown is
    postponed when the target lock is released, see idle_deadline())."""

    def __init__(self, server=None):
        self.server = server
        # inactivity of the owner of the target lock after which the lock
        # is released (seconds)
        self.lock_timeout = CONSTS.DEFAULTS.LOCK_TIMEOUT * 60
        self._cond = threading.Condition()
        self._state = State()
        # thread holding the reservation of each resource in transition (the
        # Thread object: identifiers of threads that ended are reused): only
        # it may change the resource, reserving it again is an error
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

    def storage_holders(self):
        """(storage name, holder) of the locked storages of the current
        snapshot, in storage order (see StorageState.locked_by)."""
        return [(name, storage.locked_by)
                for name, storage in self.snapshot().storages.items()
                if storage.locked_by is not None]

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
        """Change the name storage (location, locked_by), never waits.
        Returns whether it was changed."""
        changed = []

        def change(state):
            new = with_storage(state, name, **changes)
            if new is not state:
                changed.append(True)
            return new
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

    def register_storage(self, name, location=None):
        """Register the name storage (or update its location if given)."""
        def change(state):
            current = state.storages.get(name)
            if current is None:
                current = StorageState()
            storage = dataclasses.replace(
                current, location=location or current.location)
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
        """Refuse new locks of the storages (the agent is stopping)."""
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

    def reserve(self, op, session=None, name=None, transition=None,
                timeout=None):
        """Reserve the resources involved in op (run by session on the name
        outlet): wait until they are not in transition (up to timeout
        seconds, STATE.WAIT_TIMEOUT if None, then raise Busy; FOREVER never
        gives up) and set their transition (op if None). Raises RuntimeError at once if the calling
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

            state = self._state
            for key in keys:
                if resource(state, key) is not None:
                    state = with_resource(state, key, transition=transition)
                    self._holders[key] = me
            # transitions are not reported
            self._state = state
        return Reservation(self, op, keys)

    def _release(self, reservation, changes):
        """End reservation, applying changes to its main resource."""
        with self._cond:
            state = self._state
            for key in reservation.keys:
                state = with_resource(state, key, transition=None)
                self._holders.pop(key, None)
            if changes and reservation.keys:
                state = with_resource(state, reservation.keys[0], **changes)
            self._apply(state)
        self._publish()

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
