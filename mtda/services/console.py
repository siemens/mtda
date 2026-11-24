# ---------------------------------------------------------------------------
# Console service of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import codecs
import sys

# Local imports
import mtda.constants as CONSTS
from mtda.services import InstanceService
from mtda.support.usb import UsbFunction


class ConsoleService(InstanceService):
    """A console of the target, named after its configuration section
    ("console" for [console], "<name>" for [console.<name>]): logs the
    output of the console driver in a ConsoleLogger, which publishes it to
    subscribers on topic "CON:<name>", while the target is on, and lets
    sessions that are not locked out interact with the target."""

    kind = 'console'

    def __init__(self, server, name, driver=None):
        super().__init__(server, name, driver)
        self.topic = CONSTS.console_topic(name)
        self.logger = None
        self._time_from_pwr = None
        self._time_from_str = None
        self._time_until_str = None

    def load_config(self, parser):
        if self.driver is None:
            return
        self.debug(3, "console.load_config()")

        if not parser.has_section(self.section):
            return
        config = parser[self.section]
        timestamps = config.getboolean('timestamps', fallback=None)
        self._time_from_pwr = timestamps
        if timestamps is None or timestamps is True:
            # check 'time-from' / 'time-until' settings if timestamps is
            # either yes or unspecified
            if 'time-until' in config:
                self._time_until_str = config['time-until']
                self._time_from_pwr = True
            if 'time-from' in config:
                self._time_from_str = config['time-from']
                self._time_from_pwr = False

    def start(self):
        if self.driver is None:
            return

        from mtda.console.logger import ConsoleLogger
        self.logger = ConsoleLogger(self.server, self.driver,
                                    topic=self.topic)
        if self._time_from_str is not None:
            self.logger.time_from = self._time_from_str
        if self._time_until_str is not None:
            self.logger.time_until = self._time_until_str
        if self._time_from_pwr is True:
            self.logger.toggle_timestamps()
        self.logger.start()

    def stop(self):
        if self.logger is not None:
            self.logger.stop()

    def after_target_start(self):
        if self.logger is not None:
            self.logger.resume()
        super().after_target_start()

    def before_target_stop(self):
        try:
            if self.logger is not None:
                self.logger.reset_timer()
                self.logger.pause()
        finally:
            super().before_target_stop()

    def after_target_stop(self):
        # USB gadget serial consoles are closed before the composite
        # service removes acm.GS* in configfs (it follows the console
        # services): the kernel blocks rmdir() in gserial_free_port() until
        # all file descriptors to /dev/ttyGS* are closed
        try:
            if (isinstance(self.driver, UsbFunction) and
                    self.logger is not None):
                self.logger.pause()
        finally:
            super().after_target_stop()

    def clear(self, session=None):
        self.debug(3, "console.clear()")

        result = None
        self.ping(session)
        if self.logger is not None:
            result = self.logger.clear()

        self.debug(3, f"console.clear(): {str(result)}")
        return result

    def dump(self, session=None):
        self.debug(3, "console.dump()")

        result = None
        self.ping(session)
        if self.logger is not None:
            result = self.logger.dump()

        self.debug(3, f"console.dump(): {str(result)}")
        return result

    def flush(self, session=None):
        self.debug(3, "console.flush()")

        result = None
        self.ping(session)
        if self.logger is not None:
            result = self.logger.flush()

        self.debug(3, f"console.flush(): {str(result)}")
        return result

    def head(self, session=None):
        self.debug(3, "console.head()")

        result = None
        self.ping(session)
        if self.logger is not None:
            result = self.logger.head()

        self.debug(3, f"console.head(): {str(result)}")
        return result

    def lines(self, session=None):
        self.debug(3, "console.lines()")

        result = 0
        self.ping(session)
        if self.logger is not None:
            result = self.logger.lines()

        self.debug(3, f"console.lines(): {str(result)}")
        return result

    def listen(self, listener):
        """Call listener(data) with the bytes received from the console (see
        ConsoleLogger.add_listener()), returns whether it will be."""
        if self.logger is None:
            return False
        self.logger.add_listener(listener)
        return True

    def unlisten(self, listener):
        if self.logger is not None:
            self.logger.remove_listener(listener)

    def print(self, data, session=None):
        self.debug(3, "console.print()")

        result = None
        self.ping(session)
        if self.logger is not None:
            result = self.logger.print(data)

        self.debug(3, f"console.print(): {str(result)}")
        return result

    def prompt(self, newPrompt=None, session=None):
        self.debug(3, "console.prompt()")

        result = None
        self.ping(session)
        if self.logger is not None:
            result = self.logger.prompt(newPrompt)

        self.debug(3, f"console.prompt(): {str(result)}")
        return result

    def run(self, cmd, session=None):
        self.debug(3, "console.run()")

        result = None
        self.ping(session)
        if self.logger is not None:
            result = self.logger.run(cmd)

        self.debug(3, f"console.run(): {str(result)}")
        return result

    def send(self, data, raw=False, session=None):
        self.debug(3, "console.send()")

        result = None
        self.ping(session)
        if self.logger is not None:
            if not isinstance(data, bytes):
                if raw is False:
                    data = codecs.escape_decode(bytes(data, "utf-8"))[0]
                else:
                    data = data.encode("utf-8")
            result = self.logger.write(data)

        self.debug(3, f"console.send(): {str(result)}")
        return result

    def tail(self, session=None):
        self.debug(3, "console.tail()")

        result = None
        self.ping(session)
        if self.logger is not None:
            result = self.logger.tail()

        self.debug(3, f"console.tail(): {str(result)}")
        return result

    def toggle_timestamps(self):
        self.debug(3, "console.toggle_timestamps()")

        result = None
        if self.logger is not None:
            result = self.logger.toggle_timestamps()
        else:
            print(f"no {self.what()} configured/found!", file=sys.stderr)

        self.debug(3, f"console.toggle_timestamps(): {str(result)}")
        return result

    def wait(self, what, timeout=None, session=None):
        self.debug(3, "console.wait()")

        result = None
        self.ping(session)
        if session is not None and timeout is None:
            timeout = CONSTS.RPC.TIMEOUT
            self.server.warn(f'{self.section}.wait() called without '
                             f'timeout, using default ({timeout})')
        if self.logger is not None:
            result = self.logger.wait(what, timeout)

        self.debug(3, f"console.wait(): {str(result)}")
        return result
