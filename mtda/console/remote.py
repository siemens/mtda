# ---------------------------------------------------------------------------
# Remote console support for MTDA
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

# Local imports
from mtda.console.output import ConsoleOutput
import mtda.constants as CONSTS
from mtda.session_id import Credentials, to_wire
import mtda.tls

# System imports
import grpc
import time

from mtda.grpc import mtda_pb2, mtda_pb2_grpc


def console_name(topic):
    """Name of the console a topic (b'CON:<name>') is for, None if the
    topic is not the one of a console."""
    if isinstance(topic, str):
        topic = topic.encode("utf-8")
    prefix = CONSTS.CHANNEL.CONSOLE_PREFIX
    if not topic.startswith(prefix):
        return None
    return topic[len(prefix):].decode("utf-8")


class RemoteConsole(ConsoleOutput):
    """Streams the output of the consoles of a remote MTDA agent and its
    events over a single gRPC Subscribe stream.

    The output of the active console is written to the screen, the output
    of the other consoles is buffered (the last BUFFER_SIZE bytes of each)
    until select() makes one of them the active console. If no console is
    active, the default console of the agent gets selected on connect.
    names limits the stream to the named consoles (all if None). target is
    the gRPC target dialed instead of host:port (e.g. the socket of an SSH
    tunnel)."""

    BUFFER_SIZE = 1024 * 1024

    def __init__(self, host, port, screen, agent=None, names=None,
                 active=None, session=None, target=None):
        ConsoleOutput.__init__(self, screen)
        if host and ':' in host and not host.startswith('['):
            host = f'[{host}]'
        self.host = host
        self.port = port
        self.target = target or f"{host}:{port}"
        self.names = list(names) if names is not None else None
        self.active = active
        self._agent = agent
        if session is None:
            session = Credentials.resolve()
        self.session = to_wire(session)
        self._buffers = {}
        self._channel = None
        self._stream = None

    def _metadata(self):
        """gRPC invocation metadata carrying the session token."""
        return (('mtda-session', self.session),) if self.session else ()

    def _topics(self):
        """Topics to subscribe to, an empty list for all of them."""
        if self.names is None:
            return []
        topics = [CONSTS.console_topic(name) for name in self.names]
        topics.append(CONSTS.CHANNEL.EVENTS)
        return [topic.decode("utf-8") for topic in topics]

    def dispatch(self, topic, data):
        """Route an incoming message to the right handler.
        topic is always bytes (b'CON:<name>' or b'EVT')."""
        if topic == CONSTS.CHANNEL.EVENTS:
            if isinstance(data, bytes):
                data = data.decode("utf-8")
            self.on_event(data)
            return
        name = console_name(topic)
        if name is None:
            return
        if self.names is not None and name not in self.names:
            return
        if isinstance(data, str):
            data = data.encode("utf-8")
        self.write_console(name, data)

    def write_console(self, name, data):
        """Output data of the name console (shown if it is the active
        console, buffered otherwise)."""
        with self.rx_lock:
            if name == self.active:
                self._write(data)
                return
            buffer = self._buffers.setdefault(name, bytearray())
            buffer += data
            if len(buffer) > self.BUFFER_SIZE:
                del buffer[:len(buffer) - self.BUFFER_SIZE]

    def select(self, name):
        """Make name the active console, its buffered output is written
        first."""
        with self.rx_lock:
            if name == self.active:
                return
            self.active = name
            buffer = self._buffers.pop(name, None)
            if buffer:
                self._write(bytes(buffer))

    def _select_default(self, stub):
        response = stub.ConsoleList(mtda_pb2.Empty(),
                                    metadata=self._metadata(),
                                    timeout=CONSTS.RPC.TIMEOUT)
        for console in response.consoles:
            if console.default:
                self.select(console.name)
                break

    def _connection_event(self, status):
        """Emit a client-side CONNECTION event through the dispatch chain."""
        event = f"{CONSTS.EVENTS.CONNECTION} {status}"
        self.dispatch(CONSTS.CHANNEL.EVENTS, event.encode("utf-8"))

    def reader(self):
        target = self.target
        backoff = 1
        max_backoff = 30
        while not self.exiting:
            try:
                self._channel = mtda.tls.build_channel(target, self._agent)
                stub = mtda_pb2_grpc.MtdaServiceStub(self._channel)
                if self.active is None and self.names != []:
                    self._select_default(stub)
                self._stream = stub.Subscribe(
                    mtda_pb2.SubscribeRequest(topics=self._topics()),
                    metadata=self._metadata())
                connected = False
                for msg in self._stream:
                    if not connected:
                        backoff = 1
                        self._connection_event(CONSTS.CONNECTION.ESTABLISHED)
                        connected = True
                    if self.exiting:
                        return
                    topic = msg.topic
                    if isinstance(topic, str):
                        topic = topic.encode("utf-8")
                    self.dispatch(topic, msg.data)
            except grpc.RpcError:
                if self.exiting:
                    return
                self._connection_event(CONSTS.CONNECTION.LOST)
            finally:
                self._stream = None
                if self._channel is not None:
                    try:
                        self._channel.close()
                    except Exception:
                        pass
                    self._channel = None
            if self.exiting:
                return
            self._connection_event(f"{CONSTS.CONNECTION.RECONNECTING} {backoff}")
            time.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)

    def stop(self):
        super().stop()
        if self._stream is not None:
            try:
                self._stream.cancel()
            except Exception:
                pass
            self._stream = None
        if self._channel is not None:
            self._channel.close()
            self._channel = None
        # cancel()+close() above only request the reader thread's blocking
        # 'for msg in self._stream' to unblock -- join() so stop() doesn't
        # return until it actually has. A caller that forks right after
        # stop() would otherwise race grpc-core's own thread pool, which
        # won't report idle to that fork while this channel is still
        # mid-teardown.
        self.join(timeout=5)
