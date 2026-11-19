# ---------------------------------------------------------------------------
# USB composite gadget service of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# Local imports
import mtda.constants as CONSTS
from mtda.exceptions import PowerError
from mtda.machine.power import TargetHooks
from mtda.services import Service
from mtda.support.usb import UsbFunction


class CompositeService(Service, TargetHooks):
    """USB composite gadget of the agent (Server.usb_gadget) providing the
    functions of the UsbFunction drivers (console, storage, network,
    HID...) to the target: installed before the target is started and
    removed once it was stopped (also after a failed start)."""

    def __init__(self, server):
        super().__init__(server)
        server.machine.power.register(self)

    @property
    def gadget(self):
        return self.server.usb_gadget

    def _function_drivers(self):
        return [driver for driver in self.server.subsystems
                if isinstance(driver, UsbFunction)]

    def start(self):
        self.debug(3, "composite.start()")
        if self._function_drivers():
            self.gadget.reset()

    def before_target_start(self):
        self.debug(3, "composite.before_target_start()")

        drivers = self._function_drivers()
        if not drivers or self.gadget.installed:
            return
        try:
            result = self.gadget.install()
            reason = 'no USB device controller' if result is not True \
                else None
        except Exception as e:
            self.debug(1, "composite.before_target_start(): "
                          f"gadget install failed: {e}")
            result, reason = False, str(e)
        if result is not True:
            raise PowerError('cannot power on: the USB gadget could not be '
                             f'installed ({reason})')
        self._check_media()
        for driver in drivers:
            driver.gadget_installed()

    def _check_media(self):
        """Record where the storages whose medium was to be inserted when
        the gadget was installed are: not attached to the target if their
        medium could not be (the target is powered on without it), attached
        again once it could be."""
        state = self.server.state
        for name, attached in self.gadget.attached.items():
            storage = state.snapshot().storages.get(name)
            if storage is None:
                continue
            if attached is not True and \
                    storage.location == CONSTS.STORAGE.ON_TARGET:
                state.set_storage(name, location=CONSTS.STORAGE.UNKNOWN)
            elif attached is True and \
                    storage.location == CONSTS.STORAGE.UNKNOWN:
                state.set_storage(name, location=CONSTS.STORAGE.ON_TARGET)

    def _remove(self):
        """Remove the gadget, its function drivers are told first."""
        drivers = self._function_drivers()
        if not drivers:
            return
        # Close any open USB gadget serial consoles before removing acm.GS*
        # in configfs: the kernel blocks rmdir() in gserial_free_port()
        # until all file descriptors to /dev/ttyGS* are closed.
        for service in self.server.console_services.values():
            if isinstance(service.driver, UsbFunction) and \
                    service.logger is not None:
                service.logger.pause()
        for driver in drivers:
            try:
                driver.gadget_removed()
            except Exception as e:
                self.debug(1, f"composite: {type(driver).__name__}."
                              f"gadget_removed() failed: {e}")
        self.gadget.remove()

    def after_target_stop(self):
        self.debug(3, "composite.after_target_stop()")

        self._remove()
