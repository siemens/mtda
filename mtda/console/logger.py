# ---------------------------------------------------------------------------
# Console logger for MTDA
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
from collections import deque
import sys
import threading
import time

# Local imports
import mtda.constants as CONSTS


class ConsoleLogger:
    """Reads the console driver from a background thread and publishes
    its output. Not a driver: it belongs to its console service
    (mtda.services.console) and keeps the agent (self.mtda) to publish
    events, unlike drivers which only get a DriverContext."""

    def __init__(self, mtda, console, socket=None, topic=None):
        self.mtda = mtda
        self.console = console
        self._prompt = "=> "
        self.prints = True
        self.rx_active = threading.Event()
        self._pauses = 0
        self.rx_alive = False
        self.rx_thread = None
        self.rx_queue = bytearray()
        self.rx_buffer = deque(maxlen=1000)
        self.rx_lock = threading.Lock()
        self.rx_cond = threading.Condition(self.rx_lock)
        self.socket = socket
        self.topic = topic or CONSTS.console_topic('console')
        self.basetime = 0
        self.timestamps = False
        self._time_from = None
        self._time_until = None
        # called with the bytes received, before anything is done with them
        self._listeners = []

    def add_listener(self, listener):
        """Call listener(data) with the bytes received from the console as
        they are received (not timestamped, whether they are printed or
        not), from the thread reading the console: it shall not block."""
        if listener not in self._listeners:
            self._listeners = self._listeners + [listener]

    def remove_listener(self, listener):
        self._listeners = [x for x in self._listeners if x != listener]

    def _notify_listeners(self, data):
        for listener in self._listeners:
            try:
                listener(data)
            except Exception as e:
                self.mtda.debug(1, f"console.logger: listener failed: {e}")

    def start(self):
        self.rx_alive = True
        self.rx_thread = threading.Thread(
            target=self.reader, name='console_rx')
        self.rx_thread.daemon = True
        self.rx_thread.start()

    def stop(self):
        self.rx_alive = False
        self.pause()
        with self.rx_lock:
            self.rx_cond.notify_all()
        # wake the reader up so it exits
        self.rx_active.set()

    def _clear(self):
        self.rx_buffer.clear()
        self.rx_queue = bytearray()

    def clear(self):
        with self.rx_lock:
            self._clear()

    def _dump(self, flush=True):
        """Content of the ring buffer, emptied if flush is True."""
        data = b"".join(self.rx_buffer) + bytes(self.rx_queue)
        if flush:
            self._clear()
        return data.decode("utf-8", "ignore")

    def dump(self):
        with self.rx_lock:
            data = self._dump(flush=False)
        return data

    def flush(self):
        with self.rx_lock:
            data = self._dump(flush=True)
        return data

    def _head(self):
        if len(self.rx_buffer) > 0:
            line = self.rx_buffer.popleft().decode("utf-8", "ignore")
        else:
            line = None
        return line

    def head(self):
        with self.rx_lock:
            line = self._head()
        return line

    def lines(self):
        with self.rx_lock:
            lines = len(self.rx_buffer)
        return lines

    def _matchprompt(self):
        prompt = self._tail(False)
        if prompt is None:
            return False
        if prompt.startswith("\r"):
            prompt = prompt[1:]
        return self._prompt in prompt

    def prompt(self, newPrompt=None):
        with self.rx_lock:
            if newPrompt is not None:
                self._prompt = newPrompt
            p = self._prompt
        return p

    def run(self, cmd, timeout=30):
        """Send cmd and return its output (received until the prompt).
        Not exclusive: rx_lock is released while waiting."""
        self.rx_lock.acquire()
        try:
            self._clear()

            # Send a break to get a prompt
            self.write(b'\x03')

            # Wait for a prompt
            if not self.rx_cond.wait_for(self._matchprompt, timeout):
                return None

            # Send requested command
            self._clear()
            self.write(f"{cmd}\n".encode())

            # Wait for the command to complete
            if not self.rx_cond.wait_for(self._matchprompt, timeout):
                return None

            # Strip first line (command we sent) and flush received bytes
            self._head()
            data = self._dump(flush=True)
        finally:
            self.rx_lock.release()

        return data

    def _tail(self, discard=True):
        if len(self.rx_queue) > 0:
            line = self.rx_queue
        elif len(self.rx_buffer) > 0:
            line = self.rx_buffer[-1]
        else:
            return None
        if discard is True:
            self._clear()
        return line.decode("utf-8", "ignore")

    def tail(self):
        with self.rx_lock:
            line = self._tail()
        return line

    def _match_any(self, what):
        self.mtda.debug(3, "console.logger._match_any()")

        result = False
        line = self._tail(False)
        if line is not None and what in line:
            self.mtda.debug(2, f"matched '{str(what)}'")
            result = True

        self.mtda.debug(3, f"console.logger._match_any: {str(result)}")
        return result

    def wait(self, what, timeout=None):
        """Wait until the last line received contains what (each call
        waits for its own pattern: concurrent waits do not interfere)."""
        self.mtda.debug(3, "console.logger.wait()")

        # Wait for specified string
        with self.rx_lock:
            result = self.rx_cond.wait_for(
                lambda: self._match_any(what), timeout)

        self.mtda.debug(3, f"console.logger.wait: {str(result)}")
        return result

    def write(self, data):
        try:
            self.console.write(data)
        except IOError as e:
            print(f"write error on the console ({e.strerror})!",
                  file=sys.stderr)

    def reset_timer(self):
        self.basetime = 0

    def toggle_prints(self):
        self.prints = not self.prints

    def toggle_timestamps(self):
        self.timestamps = not self.timestamps

    # Print bytes to the console (local or remote)
    def _print(self, data):
        if self.prints is True:
            self.mtda.publish(self.topic, data)

    # Print a string to the console (local or remote)
    def print(self, data):
        if self.prints is True:
            data = codecs.escape_decode(bytes(data, "utf-8"))[0]
            self._print(data)

    def process_rx(self, data):
        self._notify_listeners(bytes(data))

        # Initialize basetime on the 1st byte we receive
        if not self.basetime:
            self.basetime = time.time()

        # Add timestamps
        if self.timestamps is True or self._time_from is not None:
            newdata = bytearray()
            linefeeds = 0
            now = time.time()
            if self._time_from is not None and data.count(self._time_from):
                self.basetime = now
                self.timestamps = True
            for x in data:
                if x == 0xd:
                    continue
                newdata.append(x)
                if x == 0xa:
                    newdata.extend(b'\r')
                    if self.timestamps is True:
                        elapsed = now - self.basetime
                        timestr = f"[{elapsed:4.6f}] "
                        newdata.extend(timestr.encode("utf-8"))
                    linefeeds = linefeeds + 1
            data = newdata
            if self._time_until is not None and data.count(self._time_until):
                self.timestamps = False
        else:
            linefeeds = 1

        # Publish received data
        self._print(data)

        # Prevent concurrent access to the RX buffers
        self.rx_lock.acquire()

        # Add received data
        self.rx_queue.extend(data)

        # Find lines we have in the queue
        while linefeeds > 0:
            sz = len(self.rx_queue)
            off = self.rx_queue.find(b'\n', 0)
            if off >= 0:
                # Will include the line feed character in the buffered line
                off = off + 1
                rem = sz - off

                # Extract line from the RX queue
                line = self.rx_queue[:off]

                # Strip trailing \r
                if len(line) > 1 and line[-2] == 0xd and line[-1] == 0xa:
                    del line[-1:]
                    line[-1] = 0xa

                # Add this line to the circular buffer
                self.rx_buffer.append(line)

                # Remove consumed bytes from the queue
                if rem > 0:
                    self.rx_queue = self.rx_queue[-rem:]
                else:
                    self.rx_queue = bytearray()
            else:
                linefeeds = 0

        # Notify all threads waiting on data (each waits for its own
        # condition, see wait() and run())
        self.rx_cond.notify_all()

        # Release access to the RX buffers
        self.rx_lock.release()

    def reader(self):
        con = self.console
        error = None
        retries = 3

        while self.rx_alive is True:
            self.rx_active.wait()
            if self.rx_alive is False:
                break

            try:
                pauses = self._pauses
                data = con.read(con.pending() or 1)
                self.process_rx(data)
                continue
            except (IOError, TypeError):
                if (self.rx_alive is False or pauses != self._pauses or
                        not self.rx_active.is_set()):
                    # the console was closed by pause() or stop()
                    continue
                error = sys.exc_info()[0]

            try:
                if retries > 0:
                    print("resetting console to recover from read error "
                          "({0})...".format(error), file=sys.stderr)
                    con.close()
                    self.rx_active.wait()
                    con.open()
                    error = None
                else:
                    print("failed to reset the console, "
                          "aborting!", file=sys.stderr)
                    self.rx_alive = False
            except IOError:
                retries = retries - 1

    def pause(self):
        self.mtda.debug(3, "console.logger.pause()")

        with self.rx_lock:
            self.rx_active.clear()
            # reads failing from now on are due to the console being closed
            self._pauses += 1
            result = self.console.close()

        self.mtda.debug(3, f"console.logger.pause(): {result}")
        return result

    def resume(self):
        self.mtda.debug(3, "console.logger.resume()")

        with self.rx_lock:
            result = self.console.open()
            if result is True:
                self.rx_active.set()

        self.mtda.debug(3, f"console.logger.resume(): {result}")
        return result

    @property
    def time_from(self):
        if self._time_from is None:
            result = ""
        else:
            result = self._time_from.encode("utf-8")
        return result

    @time_from.setter
    def time_from(self, from_str):
        if from_str is None:
            self._time_from = None
        else:
            self._time_from = bytes(from_str, 'utf-8')

    @property
    def time_until(self):
        if self._time_until is None:
            result = ""
        else:
            result = self._time_until.encode("utf-8")
        return result

    @time_until.setter
    def time_until(self, until_str):
        if until_str is None:
            self._time_until = None
        else:
            self._time_until = bytes(until_str, 'utf-8')
