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
from mtda.support.usb import UsbFunction


class UsbFunctionConsole(UsbFunction, SerialConsole, driver='usbf'):

    def __init__(self, mtda, config=None, role=None):
        super().__init__(mtda, config, role)
        self.hotplug = True
        self.port = None
        self.rate = 9600

    def configure(self, conf):
        self.mtda.debug(3, "console.usbf.configure()")

        super().configure(conf)
        index = self.gadget.register('console', name=self.name)
        if self.port is None:
            self.port = f"/dev/ttyGS{index}"
        result = True

        self.mtda.debug(3, f"console.usbf.configure(): {result}")
        return result

    def configure_systemd(self, dir):
        return None
