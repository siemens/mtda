# ---------------------------------------------------------------------------
# QEMU console driver for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import array
import fcntl
import termios

# Local imports
from mtda.console.interface import ConsoleInterface


class QemuConsole(ConsoleInterface, driver='qemu'):
    """Serial port of a qemu machine, connected to a pair of pipes
    (<pipe>.in and <pipe>.out, see mtda.machine.qemu)."""

    machine = 'qemu'

    def __init__(self, mtda, config=None, role=None):
        super().__init__(mtda, config, role)
        self.pipe = None
        self.opened = False

    """ Configure this console from the provided configuration"""
    def configure(self, conf):
        self.mtda.debug(3, "console.qemu.configure()")

        self.pipe = conf.get('pipe')
        if not self.pipe:
            raise ValueError('no pipe configured (requires a qemu machine)')

    def probe(self):
        self.mtda.debug(3, "console.qemu.probe()")
        return True

    def open(self):
        self.mtda.debug(3, "console.qemu.open()")

        result = self.opened
        if self.opened is False:
            try:
                self.tx = open(self.pipe + ".in", mode="wb", buffering=0)
                self.rx = open(self.pipe + ".out", mode="rb", buffering=0)

                result = True
            finally:
                self.opened = result
        else:
            self.mtda.debug(4, "console.qemu.open(): already opened")

        self.mtda.debug(3, f"console.qemu.open(): {str(result)}")
        return result

    def close(self):
        self.mtda.debug(3, "console.qemu.close()")

        result = True
        if self.opened is True:
            self.tx.close()
            self.rx.close()
            self.opened = False

        self.mtda.debug(3, f"console.qemu.close(): {str(result)}")
        return result

    """ Return number of pending bytes to read"""
    def pending(self):
        self.mtda.debug(3, "console.qemu.pending()")

        result = 0
        if self.opened is True:
            avail = array.array('l', [0])
            fcntl.ioctl(self.rx, termios.FIONREAD, avail, 1)
            result = avail[0]

        self.mtda.debug(3, f"console.qemu.pending(): {str(result)}")
        return result

    """ Read bytes from the console"""
    def read(self, n=1):
        self.mtda.debug(3, "console.qemu.read()")

        result = None
        if self.opened is True:
            try:
                result = self.rx.read(n)
            except BlockingIOError:
                result = None

        if result is None:
            result = b''

        self.mtda.debug(3, f"console.qemu.read(): {str(result)}")
        return result

    """ Write to the console"""
    def write(self, data):
        self.mtda.debug(3, f"console.qemu.write(data={str(data)})")

        result = None
        if self.opened is True:
            result = self.tx.write(data)

        self.mtda.debug(3, f"console.qemu.write(): {str(result)}")
        return result
