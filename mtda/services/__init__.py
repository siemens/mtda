# ---------------------------------------------------------------------------
# Services of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# Local imports
from mtda.machine.power import TargetHooks
from mtda.subsystem import instance_section


class Service(TargetHooks):
    """Base class of the agent services.

    Drivers (see mtda.subsystem) talk to a device; a service implements
    the policy the agent applies on top of a subsystem whatever driver is
    used: session and lock checks, events, logging... The agent
    (mtda.server.Server) creates one instance of each service and exposes
    their operations as its API.

    Each face of a driver has a single caller: the machine (mtda.machine)
    creates the drivers and runs their device lifecycle (configure,
    devices, probe, activate, deactivate) with the DriverContext it gives
    them (logging only); the service owning a driver is the only caller of
    its runtime API and of its TargetHooks, and hands it the upcalls it
    needs (e.g. StorageController.on_write for the progress of writes,
    the input sink given to VideoController.connect() for VNC input). The
    machine owns the lifetime of the drivers, the services their use.
    Drivers implemented as USB functions are part of the device lifecycle
    as well: the machine binds them to their function of its USB
    composite gadget and its power tells them when the gadget is
    installed or removed (see mtda.support.usb.UsbFunction).

    Services do not call each other: services that need to act during the
    lifecycle of the target implement mtda.machine.power.TargetHooks (they
    signal failures by raising): the agent makes all services listeners
    of the power of the machine, in the order of Server.services (with
    the assistant driver, the documented exception). Each service owns
    its drivers, given to its constructor by the agent (see drivers), and
    forwards the hooks to them after its own logic. Besides their
    drivers, they only use resources of the agent (sessions, events,
    agent state...). The state shared between sessions (power, outlets,
    location and holder of the shared storages, target lock) is kept in
    the agent state (mtda.state): it serializes the operations on the
    power and outlets and stores the state, its single lock is never held
    while drivers are called. The storage services lock their storage
    themselves (see mtda.services.storage) and each service publishes
    the events of what it changed (see publish()). Power scripts and device
    scripts (mtda.scripts) are not services: they use the API of the
    agent like clients do."""

    def __init__(self, server):
        self.server = server

    @property
    def drivers(self):
        """Drivers owned by the service (given to its constructor by the
        agent), without the ones that are not configured."""
        return ()

    def inventory(self, snapshot):
        """One row per driver owned by the service (see
        Server.agent_status()) for the given snapshot of the agent
        state."""
        return [{'kind': driver.role, 'name': None, 'driver': driver.driver,
                 'state': None} for driver in self.drivers]

    # -- TargetHooks ---------------------------------------------------------
    #
    # Only services are listeners of the power of the machine (with the
    # assistant driver, see Server._build_services()): a service forwards
    # each hook to its drivers after its own logic for that hook. Services
    # overriding a hook end it with super().<hook>(); in the stop hooks in
    # a finally clause, so that a failure of the service does not skip its
    # drivers.

    def _forward(self, hook, *args):
        """Run hook on every driver owned by the service: failures are
        logged, the first one is raised once all drivers ran."""
        first = None
        for driver in self.drivers:
            method = getattr(driver, hook, None)
            if method is None:
                continue
            try:
                method(*args)
            except Exception as e:
                self.debug(1, f"{type(driver).__name__}.{hook}() failed: "
                              f"{e}")
                if first is None:
                    first = e
        if first is not None:
            raise first

    def before_target_start(self):
        self._forward('before_target_start')

    def on_target_start(self):
        self._forward('on_target_start')

    def after_target_start(self):
        self._forward('after_target_start')

    def before_target_stop(self):
        self._forward('before_target_stop')

    def on_target_stop(self):
        self._forward('on_target_stop')

    def after_target_stop(self):
        self._forward('after_target_stop')

    def target_changed(self, status):
        self._forward('target_changed', status)

    def refresh_target(self):
        self._forward('refresh_target')

    def load_config(self, parser):
        """Read the settings of the service from the configuration (called
        once the drivers were created)."""

    def start(self):
        """Called when the agent starts (drivers are probed and active).
        Services needing to know about sessions or the target lock
        subscribe here to the sessions of the agent (server.sessions, see
        mtda.session.SessionManager.subscribe()) and to the lock changes
        (server.state.add_lock_listener()), never in their constructor or
        load_config()."""

    def stop(self):
        """Called when the agent stops: cancels the subscriptions made by
        start() (also if it did not complete)."""

    def debug(self, level, msg):
        self.server.debug(level, msg)

    def publish(self, kind, info):
        """Publish the event "<kind> <info>" to the clients. The owner of
        a change publishes its event, only if the value changed (the
        setters of the agent state return whether they changed it)."""
        self.server.notify(kind, info)

    def ping(self, session):
        """Record activity of the calling session."""
        self.server.session_ping(session)


class InstanceService(Service):
    """Service of an instance of a subsystem having instances (see
    mtda.subsystem.Spec) such as a console, a storage or a power outlet,
    named after its configuration section: "<kind>" for [<kind>] (the
    default instance), "<name>" for [<kind>.<name>]. It owns the driver of
    the instance (None if it could not be created): the server builds it
    with the driver returned by Machine.load(), there is no other lookup
    of the driver."""

    kind = None
    # kind of the events describing the instance (see event())
    event_kind = None

    def __init__(self, server, name, driver=None):
        super().__init__(server)
        self.name = name
        self.section = instance_section(self.kind, name)
        self.driver = driver

    @property
    def drivers(self):
        return () if self.driver is None else (self.driver,)

    def inventory_state(self, snapshot):
        """State of the instance reported by inventory() (None if not
        tracked)."""
        return None

    def inventory(self, snapshot):
        state = self.inventory_state(snapshot)
        return [dict(row, name=self.name, state=state)
                for row in super().inventory(snapshot)]

    def event(self, status, *args):
        """Publish the event "<event_kind> <name> <status> [args...]"
        describing the instance (empty args are skipped)."""
        info = ' '.join([self.name, str(status)] +
                        [str(arg) for arg in args if arg not in (None, '')])
        self.publish(self.event_kind, info)

    def what(self):
        """How the instance is called in messages."""
        if self.name in ('primary', self.kind):
            return self.kind
        return f"{self.kind} '{self.name}'"

    def debug(self, level, msg):
        # "<kind>.<method>()" messages name the instance
        if msg.startswith(f'{self.kind}.'):
            msg = self.section + msg[len(self.kind):]
        super().debug(level, msg)
