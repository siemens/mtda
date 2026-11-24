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
from mtda.subsystem import instance_section


class Service:
    """Base class of the agent services.

    Drivers (see mtda.subsystem) talk to a device; a service implements
    the policy the agent applies on top of a subsystem whatever driver is
    used: session and lock checks, events, logging... The agent
    (mtda.server.Server) creates one instance of each service and exposes
    their operations as its API.

    Services do not call each other: services that need to act during the
    lifecycle of the target implement mtda.machine.power.TargetHooks (they
    signal failures by raising) and register with the power of the
    machine. Besides their drivers, they only use resources of the agent
    (sessions, events, USB gadget...). The state arbitrated between
    sessions (power, shared storages and their leases,
    target lock) is kept in the agent state (mtda.state): its rules decide
    what may be done and its single lock is never held while drivers are
    called. Power scripts and device scripts (mtda.scripts) are not
    services: they use the API of the agent like clients do."""

    def __init__(self, server):
        self.server = server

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

    def ping(self, session):
        """Record activity of the calling session."""
        self.server.session_ping(session)


class InstanceService(Service):
    """Service of an instance of a subsystem having instances (see
    mtda.subsystem.Spec) such as a console, a storage or a power outlet,
    named after its configuration section: "<kind>" for [<kind>] (the
    default instance), "<name>" for [<kind>.<name>].

    Instance services take part in the lifecycle of the target (see
    mtda.machine.power.TargetHooks): they are registered with the power of
    the machine at the given position among its listeners."""

    kind = None

    def __init__(self, server, name, index=None):
        super().__init__(server)
        self.name = name
        self.section = instance_section(self.kind, name)
        server.machine.power.register(self, index)

    @property
    def driver(self):
        return self.server.machine.instances(self.kind).get(self.name)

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
