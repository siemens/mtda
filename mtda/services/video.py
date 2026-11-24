# ---------------------------------------------------------------------------
# Video service of the MTDA agent
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# System imports
import socket
import threading

# Local imports
from mtda.services import Service


class VideoTunnelEndpoint:
    """Agent end of the video tunnel of a client: the RFB (VNC) connection
    to the video driver, the traffic of the client is relayed through (see
    MtdaServicer.VideoTunnel)."""

    def __init__(self, service, session, sock):
        self.service = service
        self.session = session
        self.socket = sock
        self._release = None
        self._closed = False

    def on_release(self, callback):
        """Call callback(reason) when the client shall release the
        tunnel: before the agent closes it (unless the client closed it)."""
        self._release = callback

    def release(self, reason):
        """Ask the client to release the tunnel and close it."""
        callback = self._release
        if callback is not None:
            callback(reason)
        self.close()

    def ping(self):
        """Record activity of the session using the tunnel."""
        self.service.ping(self.session)

    def close(self):
        """Close the connection to the video driver."""
        if self._closed:
            return
        self._closed = True
        try:
            # wakes up the threads blocked on the socket
            self.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.socket.close()
        except OSError:
            pass
        self.service.tunnel_closed(self)


class VideoService(Service):
    """Video output of the target (stream URL, snapshots and RFB tunnels
    to the video) shown by its driver (None if not configured). The input
    of the clients of the tunnels goes to input (an InputSink, see
    mtda.services.input), None drops it."""

    def __init__(self, server, driver=None, input=None):
        super().__init__(server)
        self.driver = driver
        self.input = input
        self._tunnels = set()
        self._lock = threading.Lock()

    @property
    def drivers(self):
        return () if self.driver is None else (self.driver,)

    def stop(self):
        with self._lock:
            tunnels = list(self._tunnels)
        for tunnel in tunnels:
            tunnel.release('agent stopped')

    def format(self, session=None):
        self.debug(3, "video.format()")

        result = None
        self.ping(session)
        if self.driver is not None:
            result = self.driver.format

        self.debug(3, f"video.format(): {result}")
        return result

    def url(self, host="", opts=None, session=None):
        self.debug(3, f"video.url(host={host}, opts={opts})")

        result = None
        self.ping(session)
        if self.driver is not None:
            result = self.driver.url(host, opts)

        self.debug(3, f"video.url(): {result}")
        return result

    def snapshot(self, session=None):
        self.debug(3, "video.snapshot()")

        result = (None, None)
        self.ping(session)
        if self.driver is not None:
            result = self.driver.snapshot()

        self.debug(3, "video.snapshot(): "
                      f"{len(result[0]) if result[0] else 0} bytes")
        return result

    def tunnel(self, session=None):
        """Open a RFB (VNC) connection to the video for session, returns
        the VideoTunnelEndpoint its traffic is relayed through."""
        self.debug(3, "video.tunnel()")

        self.ping(session)
        if self.driver is None:
            raise RuntimeError('no video configured')
        sock = self.driver.connect(session=session, input=self.input)
        result = VideoTunnelEndpoint(self, session, sock)
        with self._lock:
            self._tunnels.add(result)

        self.debug(3, f"video.tunnel(): opened for {session}")
        return result

    def tunnel_closed(self, tunnel):
        """Called once a tunnel was closed."""
        with self._lock:
            self._tunnels.discard(tunnel)
        self.debug(3, f"video.tunnel(): closed for {tunnel.session}")
