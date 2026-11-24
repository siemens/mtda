# ---------------------------------------------------------------------------
# Machine (target) of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import re
import subprocess

# Local imports
import mtda.constants as CONSTS
from mtda.machine.backend import lookup_backend
from mtda.machine.power import MachinePower


class Machine:
    """The target controlled by the agent: its type ("physical", "qemu"
    or "docker", from the [machine] section), the backend running it (see
    mtda.machine.backend), the drivers of its subsystems and its power
    (see mtda.machine.power).

    The machine creates the drivers (load()) and runs their device
    lifecycle (device wait, probe(), activate(), deactivate()): it owns
    their lifetime, the services of the agent own their use. It has no
    getters for the drivers: load() returns them once, to the server
    which hands them to the services (see Server._build_services()).

    The backend resolves the configuration of each driver before it is
    created and is activated before the drivers (deactivated after
    them).

    The backend and the drivers get the driver context (ctx, see
    mtda.subsystem.DriverContext), not the agent: the machine keeps the
    agent (mtda) for its power and the device wait timeout only (and
    gives it to the assistant driver, the documented exception)."""

    def __init__(self, mtda, ctx):
        # imported here: mtda.subsystem imports mtda.machine.power
        from mtda.subsystem import SubsystemManager

        self.mtda = mtda
        self.ctx = ctx
        self.type = 'physical'
        self.backend = lookup_backend(self.type)(ctx)
        self.power = MachinePower(mtda, self)
        self.subsystems = SubsystemManager(ctx, resolve=self._resolve,
                                           agent=mtda)

    def load(self, parser):
        """Create the backend and drivers from the configuration, returns
        the drivers (see mtda.subsystem.Drivers): the machine runs their
        device lifecycle, the services of the agent own their use."""
        type = parser.get('machine', 'type', fallback='physical')
        backend = lookup_backend(type)(self.ctx)
        if parser.has_section('machine'):
            defaults = parser.defaults()
            own = getattr(parser, '_sections', {}).get('machine', ())
            for key in parser['machine']:
                if key in defaults and key not in own:
                    continue
                if (key == 'type' or key in backend.OPTIONS or
                        any(re.fullmatch(p, key)
                            for p in backend.OPTION_PATTERNS)):
                    continue
                raise RuntimeError(f"unknown option '{key}' in [machine]")
        self.type = type
        self.backend = backend
        self.backend.configure(parser)
        self.subsystems.load(parser, resolve=self._resolve)
        return self.subsystems.drivers()

    def _resolve(self, kind, name, driver_cls, conf):
        return self.backend.resolve(kind, name, driver_cls, conf)

    # -- life cycle ----------------------------------------------------------

    def probe(self):
        """Probe the backend, wait for the devices of the drivers (see
        Subsystem.devices()) then probe the drivers, returns False if one
        of them failed or a device did not show up in time."""
        if self.backend.probe() is False:
            return False
        timeout = getattr(self.mtda, 'device_wait_timeout',
                          CONSTS.DEFAULTS.DEVICE_WAIT_TIMEOUT)
        if self.subsystems.wait_for_devices(timeout) is False:
            return False
        return self.subsystems.probe()

    def activate(self):
        """Start the backend then the drivers, returns False if the backend
        or a driver could not be started."""
        try:
            started = self.backend.activate()
        except (OSError, RuntimeError, ValueError,
                subprocess.CalledProcessError) as e:
            self.ctx.error(f"{self.type} machine: {e}")
            started = False
        if started is False:
            self.ctx.error(f"{self.type} machine could not be started!")
            return False
        if self.subsystems.activate() is False:
            try:
                self.backend.deactivate()
            except (OSError, RuntimeError, ValueError,
                    subprocess.CalledProcessError) as e:
                self.ctx.error(f"{self.type} machine: {e}")
            return False
        return True

    def deactivate(self):
        self.subsystems.deactivate()
        self.backend.deactivate()

    def start(self):
        """Bring the power of the target to a known state (see
        MachinePower.start()), once the services are started."""
        self.power.start()

    def stop(self):
        """Power the target off (see MachinePower.stop()), before the
        services are stopped."""
        self.power.stop()
