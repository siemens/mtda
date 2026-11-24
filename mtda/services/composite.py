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
from mtda.services import Service


class CompositeService(Service):
    """USB composite gadget of the agent (Server.usb_gadget) providing the
    functions of the UsbFunction drivers (console, storage, network,
    HID...) to the target: installed before the target is started and
    removed once it was stopped (also after a failed start).

    It owns no driver: functions() returns the UsbFunction drivers owned
    by the other services, of which it only calls gadget_installed() and
    gadget_removed()."""

    def __init__(self, server, functions=None):
        super().__init__(server)
        self._functions = functions

    @property
    def gadget(self):
        return self.server.usb_gadget

    def _function_drivers(self):
        if self._functions is None:
            return []
        return list(self._functions())

    def start(self):
        self.debug(3, "composite.start()")
        if self._function_drivers():
            self.gadget.reset()

    def before_target_start(self):
        self.debug(3, "composite.before_target_start()")

        self._install()
        super().before_target_start()

    def _install(self):
        """Install the gadget if functions were configured and it is not
        installed yet, raises PowerError if it could not be."""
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
        # the USB gadget serial consoles were closed by their services
        # (see ConsoleService.after_target_stop())
        for driver in drivers:
            try:
                driver.gadget_removed()
            except Exception as e:
                self.debug(1, f"composite: {type(driver).__name__}."
                              f"gadget_removed() failed: {e}")
        self.gadget.remove()

    def after_target_stop(self):
        self.debug(3, "composite.after_target_stop()")

        try:
            self._remove()
        finally:
            super().after_target_stop()
