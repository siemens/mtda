# ---------------------------------------------------------------------------
# USB Function console driver for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# Local imports
from mtda.console.serial import SerialConsole
from mtda.support.usb import ConsoleFunction, UsbFunction


class UsbFunctionConsole(UsbFunction, SerialConsole, driver='usbf'):

    def __init__(self, ctx, config=None, role=None):
        super().__init__(ctx, config, role)
        self.hotplug = True
        self.port = None
        self.rate = 9600

    def configure(self, conf):
        self.ctx.debug(3, "console.usbf.configure()")

        super().configure(conf)
        result = True

        self.ctx.debug(3, f"console.usbf.configure(): {result}")
        return result

    def usb_function(self):
        return ConsoleFunction(self.name)

    def bind_usb(self, handle):
        super().bind_usb(handle)
        # the serial port of the agent, unless configured
        if self.port is None:
            self.port = handle.tty
