# ---------------------------------------------------------------------------
# HID mouse driver for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import select
import struct

# Local imports
from mtda.mouse.controller import MouseController
from mtda.support.usb import UsbFunction
import mtda.constants as CONSTS


class HidMouseController(UsbFunction, MouseController, driver='hid'):

    LEFT_BUTTON = 0x01
    RIGHT_BUTTON = 0x02
    MIDDLE_BUTTON = 0x04

    # Timeout (seconds) for writes
    TIMEOUT = 1

    def __init__(self, mtda, config=None, role=None):
        super().__init__(mtda, config, role)
        self.dev = None
        self.fd = None

    def configure(self, conf):
        self.mtda.debug(3, "mouse.hid.configure()")

        result = self.gadget.register('mouse')
        if 'device' in conf:
            self.dev = conf['device']
        else:
            self.dev = CONSTS.USB.HID_MOUSE
        self.mtda.debug(4, f"mouse.hid.configure(): will use {self.dev}")

        self.mtda.debug(3, f"mouse.hid.configure(): {result}")
        return result

    def probe(self):
        self.mtda.debug(3, "mouse.hid.probe()")

        result = True
        if self.dev is None:
            result = False
            self.mtda.debug(1, f"mouse.hid.probe(): {self.dev} not configured")

        self.mtda.debug(3, f"mouse.hid.probe(): {result}")
        return result

    def _write(self, report):
        self.mtda.debug(3, "mouse.hid._write()")

        if self.fd is None:
            self.mtda.debug(4, f"mouse.hid._write(): opening {self.dev}")
            self.fd = open(self.dev, mode="r+b", buffering=0)

        outs = [self.fd]
        readable, writable, error = select.select([], outs, [], self.TIMEOUT)
        if len(writable) > 0:
            result = self.fd.write(report)
        else:
            result = 0

        self.mtda.debug(3, f"mouse.hid._write(): {result}")
        return result

    def idle(self):
        self.mtda.debug(3, "mouse.hid.idle()")

        result = True
        if self.fd is not None:
            self.fd.close()
            self.fd = None

        self.mtda.debug(3, f"mouse.hid.idle(): {result}")
        return result

    def gadget_removed(self):
        self.idle()

    def move(self, x, y, buttons=0):
        self.mtda.debug(3, f"mouse.hid.move({x}, {y}, {buttons})")

        x = int(x * CONSTS.MOUSE.MAX_X)
        y = int(y * CONSTS.MOUSE.MAX_Y)
        report = struct.pack('<BHH', buttons, x, y)

        self.mtda.debug(4, f"mouse.hid.move(): {report.hex(' ')}")
        result = self._write(report)

        self.mtda.debug(3, f"mouse.hid.move(): {result}")
        return result
