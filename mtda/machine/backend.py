# ---------------------------------------------------------------------------
# Backends of the machines of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import importlib
import re


class Backend:
    """Base class of the backends of a machine: what runs the target (a
    qemu process, a docker container or nothing for physical targets).

    Backends derive from it and name the machine type they implement,
    which registers them for lookup_backend() (the type must match the
    module name, i.e. the backend lives in mtda/machine/<type>.py)::

        class QemuBackend(Backend, type='qemu'):

    The backend reads its settings from the [machine] section and resolves
    the configuration of the drivers before they are created: it rejects
    drivers made for another type of machine and provides the endpoints
    (pipes, sockets...) drivers talk to. Drivers never reference the
    backend. The backend gets the driver context (self.ctx, see
    mtda.subsystem.DriverContext), not the agent.

    Backends of virtual machines switch the power of the target
    (supports_power, see power_on()): physical machines are powered by
    the listeners of the power of the machine (board power outlets, see
    mtda.machine.power.MachinePower)."""

    type = None
    supports_firmware = False
    supports_power = False
    # settings of the backend in [machine], besides type
    OPTIONS = ()
    OPTION_PATTERNS = ()

    _registry = {}

    def __init_subclass__(cls, type=None, **kwargs):
        super().__init_subclass__(**kwargs)
        if type is not None:
            cls.type = type
            Backend._registry[type] = cls

    def __init__(self, ctx):
        self.ctx = ctx

    def configure(self, parser):
        """Read the settings of the backend from the configuration."""

    def resolve(self, kind, name, driver_cls, conf):
        """Return the configuration of the name driver of a kind of
        subsystem, given its class and configuration section, raises
        ValueError if the driver may not be used with this machine."""
        machine = getattr(driver_cls, 'machine', None)
        if machine is not None and machine != self.type:
            driver = getattr(driver_cls, 'driver', None)
            raise ValueError(f"{kind} driver '{driver}' requires a "
                             f"{machine} machine")
        return dict(conf)

    def probe(self):
        """Check that the machine may be run (before the drivers are
        probed), returns False otherwise."""
        return True

    def activate(self):
        """Called when the agent starts, before the drivers are activated,
        returns False if the machine could not be started."""

    def deactivate(self):
        """Called when the agent stops, after the drivers were
        deactivated."""

    def power_on(self):
        """Power the target on, returns whether it was."""
        raise NotImplementedError(
            f'power is not supported for {self.type} machines')

    def power_off(self):
        """Power the target off, returns whether it was."""
        raise NotImplementedError(
            f'power is not supported for {self.type} machines')

    def power_status(self):
        """Power status of the target (CONSTS.POWER.ON, OFF or UNSURE)."""
        raise NotImplementedError(
            f'power is not supported for {self.type} machines')

    def check_firmware(self, mode):
        """Raise ValueError if the firmware may not be switched to mode."""
        raise NotImplementedError(
            f'firmware is not supported for {self.type} machines')

    def firmware(self, mode=None):
        """Return the firmware of the machine, select it first if mode is
        given. Switching the firmware may restart the machine: the target
        must be off."""
        raise NotImplementedError(
            f'firmware is not supported for {self.type} machines')


def lookup_backend(type):
    """Return the backend class implementing the given type of machine.
    Its module is only imported here, so the dependencies of backends that
    are not configured are never loaded."""
    if re.fullmatch(r'[a-z][a-z0-9_]*', type or '') is None:
        raise ValueError(f"invalid machine type '{type}'")
    try:
        importlib.import_module(f'mtda.machine.{type}')
        return Backend._registry[type]
    except (ImportError, KeyError):
        raise ValueError(f"unknown machine type '{type}'") from None
