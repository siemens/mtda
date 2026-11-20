# ---------------------------------------------------------------------------
# Unit tests for the console logger
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import threading

from mtda.console.logger import ConsoleLogger


class Agent:
    def debug(self, level, msg):
        pass

    def publish(self, topic, data):
        pass


class BlockingConsole:
    """A console whose read() blocks until it is closed, then fails (as
    reading a closed file or socket does)."""

    def __init__(self):
        self.closed = threading.Event()
        self.reading = threading.Event()

    def open(self):
        self.closed.clear()
        return True

    def close(self):
        self.closed.set()
        return True

    def pending(self):
        return 0

    def read(self, n=1):
        self.reading.set()
        self.closed.wait()
        raise OSError('closed')


def test_dump_keeps_the_buffer():
    logger = ConsoleLogger(Agent(), None)
    logger.process_rx(b'one\ntwo\npartial')
    assert logger.dump() == 'one\ntwo\npartial'
    assert logger.dump() == 'one\ntwo\npartial'
    assert logger.lines() == 2

    assert logger.flush() == 'one\ntwo\npartial'
    assert logger.dump() == ''
    assert logger.lines() == 0


def test_listeners_receive_the_raw_bytes():
    logger = ConsoleLogger(Agent(), None)
    received = []
    logger.add_listener(received.append)
    logger.add_listener(received.append)
    logger.toggle_timestamps()
    logger.prints = False
    logger.process_rx(b'U-Boot 2024.01\r\n=> ')
    # not timestamped, whether printed or not, whatever the buffers
    assert received == [b'U-Boot 2024.01\r\n=> ']
    assert '[' in logger.dump()
    logger.flush()
    logger.remove_listener(received.append)
    logger.process_rx(b'more')
    assert received == [b'U-Boot 2024.01\r\n=> ']


def test_failing_listener_does_not_stop_the_logger():
    logger = ConsoleLogger(Agent(), None)
    received = []

    def failing(data):
        raise RuntimeError('oops')
    logger.add_listener(failing)
    logger.add_listener(received.append)
    logger.process_rx(b'line\n')
    assert received == [b'line\n']
    assert logger.dump() == 'line\n'


def test_closing_the_console_is_not_a_read_error(capsys):
    console = BlockingConsole()
    logger = ConsoleLogger(Agent(), console)
    logger.start()
    try:
        assert logger.resume() is True
        assert console.reading.wait(timeout=2)

        # e.g. the target is powered off: the read fails as the console is
        # closed on purpose
        logger.pause()
        console.reading.clear()
        assert logger.resume() is True
        assert console.reading.wait(timeout=2)
    finally:
        logger.stop()
        logger.rx_thread.join(timeout=2)
    assert logger.rx_thread.is_alive() is False
    assert 'resetting console' not in capsys.readouterr().err
