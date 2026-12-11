# ---------------------------------------------------------------------------
# QEMU Machine Protocol (QMP) support for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import collections
import json
import os
import socket
import stat
import threading
import time

# Local imports
from mtda import commands


class QmpClient:
    """Connection to a QMP socket of qemu.

    Each driver talking to qemu has its own QMP socket (qemu accepts several
    -qmp options, see mtda.machine.qemu), events being sent to all of them.
    The client connects when first used and reconnects (once) when the
    connection was lost, e.g. after qemu was restarted. generation counts
    the successful connections: a new connection does not mean that qemu
    was restarted (the connection may have dropped), so drivers ask qemu
    about the devices they added (see usb_storage_attached())."""

    def __init__(self, path, debug=None, timeout=10):
        self.path = path
        self.timeout = timeout
        self.generation = 0
        self._debug = debug
        self._lock = threading.RLock()
        self._sock = None
        self._buffer = b''
        # events received with the response of the last command
        self._events = collections.deque(maxlen=64)

    @classmethod
    def from_config(cls, conf, debug=None):
        """Client for the "qmp" socket of a driver configuration (provided
        by the qemu machine)."""
        path = conf.get('qmp')
        if not path:
            raise ValueError('no QMP socket configured (requires a qemu '
                             'machine)')
        return cls(path, debug)

    def debug(self, level, msg):
        if self._debug is not None:
            self._debug(level, msg)

    @property
    def connected(self):
        return self._sock is not None

    def connect(self, timeout=30):
        """Connect to the QMP socket (waiting up to timeout seconds for it
        to accept connections), returns True on success."""
        self.debug(3, f"qmp.connect({self.path})")

        with self._lock:
            self.close()
            deadline = time.monotonic() + timeout
            while True:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.connect(self.path)
                    break
                except OSError:
                    sock.close()
                    if time.monotonic() >= deadline:
                        self.debug(1, f"qmp.connect(): {self.path} is not "
                                      "available")
                        return False
                    time.sleep(0.1)

            self._sock = sock
            try:
                if self._recv(deadline) is None:  # greeting
                    raise ConnectionError('no QMP greeting')
                self._send({"execute": "qmp_capabilities"})
                if self._recv(deadline) is None:
                    raise ConnectionError('no QMP capabilities response')
            except (OSError, ValueError) as e:
                self.debug(1, f"qmp.connect(): {e}")
                self.close()
                return False
            self.generation += 1
            return True

    def close(self):
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
            self._sock = None
            self._buffer = b''
            self._events.clear()

    def execute(self, command, arguments=None):
        """Execute a QMP command, returns its "return" value or None if it
        failed (or qemu could not be reached)."""
        self.debug(3, f"qmp.execute({command})")

        msg = {"execute": command}
        if arguments:
            msg["arguments"] = arguments

        response = None
        with self._lock:
            for attempt in range(2):
                if self._sock is None and self.connect(self.timeout) is False:
                    return None
                try:
                    self._events.clear()
                    self._send(msg)
                    response = self._recv()
                    if response is None:
                        raise ConnectionError('connection closed')
                    break
                except (OSError, ValueError) as e:
                    # e.g. qemu was restarted: connect again and retry
                    self.debug(2, f"qmp.execute(): {e}")
                    self.close()
            else:
                self.debug(1, f"qmp.execute(): no response to '{command}'")
                return None

        if "error" in response:
            self.debug(1, f"qmp.execute(): '{command}' failed: "
                          f"{response['error']}")
            return None

        result = response.get("return")
        self.debug(3, f"qmp.execute(): {result}")
        return result

    def ping(self):
        """Check that qemu may be reached (connecting again if it was
        restarted, see generation)."""
        return self.execute("query-version") is not None

    def wait_event(self, name, match=None, timeout=10):
        """Wait for an event received after the last command (or with its
        response) whose data contains match, returns the event or None on
        timeout."""
        self.debug(3, f"qmp.wait_event({name})")

        match = match or {}

        def matches(msg):
            data = msg.get("data", {})
            return (msg.get("event") == name and
                    all(data.get(k) == v for k, v in match.items()))

        with self._lock:
            while self._events:
                msg = self._events.popleft()
                if matches(msg):
                    return msg
            if self._sock is None:
                return None

            deadline = time.monotonic() + timeout
            try:
                while True:
                    msg = self._read(deadline)
                    if msg is None:
                        # EOF: qemu is gone
                        self.close()
                        return None
                    if matches(msg):
                        return msg
            except socket.timeout:
                self.debug(2, f"qmp.wait_event(): no '{name}' event")
                return None
            except (OSError, ValueError) as e:
                self.debug(1, f"qmp.wait_event(): {e}")
                self.close()
                return None

    def _send(self, msg):
        self._sock.settimeout(None)
        self._sock.sendall((json.dumps(msg) + "\n").encode())

    def _recv(self, deadline=None):
        """Next message that is not an event (events are kept for
        wait_event()), None on EOF."""
        while True:
            msg = self._read(deadline)
            if msg is None or "event" not in msg:
                return msg
            self._events.append(msg)

    def _read(self, deadline=None):
        """Next message, None on EOF. Raises socket.timeout if none was
        received before deadline (the connection may still be used)."""
        while b'\n' not in self._buffer:
            if deadline is None:
                self._sock.settimeout(None)
            else:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout('timed out')
                self._sock.settimeout(remaining)
            data = self._sock.recv(4096)
            if not data:
                return None
            self._buffer += data
        line, self._buffer = self._buffer.split(b'\n', 1)
        return json.loads(line)


def usb_storage_attach(qmp, id, file, bootindex):
    """Attach file to the target as an usb-storage device named id,
    returns True on success."""
    qmp.debug(3, f"qmp.usb_storage_attach({id}, {file})")

    info = commands.check_output(
            ['qemu-img', 'info', '--output=json', file],
            encoding="utf-8")
    fmt = json.loads(info)['format']
    # qemu opens block devices with the host_device driver only
    try:
        protocol = 'host_device' if stat.S_ISBLK(os.stat(file).st_mode) \
            else 'file'
    except OSError:
        protocol = 'file'

    reason = "blockdev-add failed"
    added = qmp.execute("blockdev-add", {
        "driver": fmt,
        "node-name": id,
        "file": {"driver": protocol, "filename": file},
    }) is not None
    if added is True:
        reason = "device_add failed"
        # hot-plugged devices need an explicit bootindex to be added to
        # the firmware boot order (SeaBIOS/OVMF both read it from fw_cfg's
        # bootorder, which is otherwise only populated from devices
        # present at qemu startup)
        added = qmp.execute("device_add", {
            "driver": "usb-storage",
            "id": id,
            "drive": id,
            "removable": True,
            "bootindex": bootindex,
        }) is not None
        if added is False:
            qmp.execute("blockdev-del", {"node-name": id})

    if added is True:
        qmp.debug(2, f"qmp.usb_storage_attach(): usb-storage '{id}' "
                     "connected")
    else:
        qmp.debug(1, f"qmp.usb_storage_attach(): usb-storage '{id}' could "
                     f"not be added ({reason})!")
    return added


def usb_storage_attached(qmp, id):
    """Whether qemu has the block device of the usb-storage device named
    id (it is gone once qemu was restarted), None if qemu could not be
    queried."""
    nodes = qmp.execute("query-named-block-nodes", {"flat": True})
    if nodes is None:
        return None
    return any(node.get("node-name") == id for node in nodes)


def usb_storage_detach(qmp, id, timeout=10):
    """Detach the usb-storage device named id from the target, returns
    True on success."""
    qmp.debug(3, f"qmp.usb_storage_detach({id})")

    result = qmp.execute("device_del", {"id": id}) is not None
    if result is True:
        # the block device may only be deleted once the device is gone
        if qmp.wait_event("DEVICE_DELETED", {"device": id}, timeout) is None:
            qmp.debug(1, f"qmp.usb_storage_detach(): '{id}' not confirmed "
                         "removed, trying blockdev-del anyway")
        qmp.execute("blockdev-del", {"node-name": id})
        qmp.debug(2, f"qmp.usb_storage_detach(): usb-storage '{id}' removed")
    else:
        qmp.debug(1, f"qmp.usb_storage_detach(): usb-storage '{id}' could "
                     "not be removed!")
    return result
