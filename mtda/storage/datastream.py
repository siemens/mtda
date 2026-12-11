# ---------------------------------------------------------------------------
# Data streams for shared storage
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import abc
import queue

import mtda.constants as CONSTS
from mtda.exceptions import RetryException


class DataStream(object):
    __metaclass__ = abc.ABCMeta

    @abc.abstractmethod
    def prepare(self):
        """ Prepare the data stream"""

    @abc.abstractmethod
    def close(self):
        """ Close the data stream"""

    @abc.abstractmethod
    def push(self, data, callback):
        """ Push data from the client to the backend"""

    @abc.abstractmethod
    def pop(self, timeout=None):
        """ Get queued data from the backend (raises RetryException if none
        within timeout seconds, CONSTS.WRITER.RECV_TIMEOUT if None)"""


class QueueDataStream(DataStream):
    """In-process queue-based data stream of the write of an image (see
    StorageService.begin_write() and ImageWrite).

    The data received by the StorageWriteImage call is pushed onto the
    queue via push() (ImageWrite.push()); the background writer thread
    consumes it via pop().  An empty bytes object (b'') signals the end of
    the image (ImageWrite.end()) — the writer thread will stop cleanly when
    it dequeues that sentinel.  close() ends the stream early (the write
    is aborted)."""

    def __init__(self):
        self._queue = queue.Queue(
            maxsize=int(
                CONSTS.WRITER.HIGH_WATER_MARK / CONSTS.WRITER.WRITE_SIZE
            )
        )
        self._closed = False

    def prepare(self):
        """No network socket required; return None (no port)."""
        return None

    def close(self):
        """Unblock any waiting consumer and producer: queued chunks no
        longer written are dropped to make room for the end sentinel, a
        producer blocked in push() gives up."""
        self._closed = True
        while True:
            try:
                self._queue.put_nowait(b'')
                return
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    pass

    def push(self, data, callback=None):
        """Enqueue a chunk of data.  Blocks if the queue is full
        (back-pressure), raises OSError once the stream was closed."""
        while True:
            if self._closed:
                raise OSError("storage stream closed")
            try:
                self._queue.put(data, timeout=CONSTS.WRITER.PUSH_TIMEOUT)
                break
            except queue.Full:
                pass
        if callback is not None:
            callback()

    def pop(self, timeout=None):
        """Dequeue the next chunk.  Raises RetryException on timeout so the
        writer can apply its retry/give-up logic."""
        if timeout is None:
            timeout = CONSTS.WRITER.RECV_TIMEOUT
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            raise RetryException()
