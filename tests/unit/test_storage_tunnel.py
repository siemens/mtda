# ---------------------------------------------------------------------------
# Unit tests for the NBD tunnels of the shared storages
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import concurrent.futures
import os
import queue
import shutil
import socket
import subprocess
import threading
import time

import grpc
import pytest

import mtda.constants as CONSTS
from mtda.constants import LEASE
from mtda.grpc import mtda_pb2
from mtda.storage.medium import Medium

from test_services import lease, make_storage_server, run_with_timeout

OWNER = 'owner'
OTHER = 'other'


class Context:
    """grpc.ServicerContext of a StorageNbd call."""

    def __init__(self, session=OWNER):
        self.session = session
        self.active = True
        self.callbacks = []

    def invocation_metadata(self):
        return (('mtda-session', self.session),)

    def is_active(self):
        return self.active

    def add_callback(self, callback):
        self.callbacks.append(callback)

    def abort(self, code, details):
        raise RuntimeError(details)

    def cancel(self):
        self.active = False
        for callback in self.callbacks:
            callback()


class FakeTunnel:
    """Agent end of a tunnel connected to a socket pair: the test plays
    qemu-nbd on the other end."""

    def __init__(self):
        self.socket, self.peer = socket.socketpair()
        self.release = None
        self.pings = 0
        self.closed = threading.Event()

    def on_release(self, callback):
        self.release = callback

    def ping(self):
        self.pings += 1

    def close(self):
        self.socket.close()
        self.closed.set()


class Requests:
    """Request iterator of a StorageNbd call fed by the test."""

    def __init__(self, *messages):
        self.queue = queue.Queue()
        for msg in messages:
            self.queue.put(msg)

    def put(self, msg):
        self.queue.put(msg)

    def end(self):
        self.queue.put(None)

    def __iter__(self):
        return self

    def __next__(self):
        msg = self.queue.get(timeout=5)
        if msg is None:
            raise StopIteration
        return msg


def open_msg(name='', readonly=False):
    return mtda_pb2.NbdMessage(open=mtda_pb2.NbdOpen(name=name,
                                                     readonly=readonly))


def data_msg(data):
    return mtda_pb2.NbdMessage(data=data)


@pytest.fixture
def relay(make_server, monkeypatch):
    """StorageNbd call of OWNER relayed through a FakeTunnel: returns the
    tunnel, the requests, the context and the responses."""
    from mtda.grpc.servicer import MtdaServicer
    s = make_server()
    tunnel = FakeTunnel()
    exported = []

    def storage_export(readonly, session=None, name=None):
        exported.append((readonly, session, name))
        return tunnel

    monkeypatch.setattr(s, 'storage_export', storage_export)
    requests = Requests(open_msg('data', True))
    context = Context()
    responses = MtdaServicer(s).StorageNbd(requests, context)
    first = next(responses)
    assert first.control.type == mtda_pb2.NbdControl.READY
    assert exported == [(True, OWNER, 'data')]
    yield tunnel, requests, context, responses
    context.cancel()
    requests.end()


def test_relay_data(relay):
    tunnel, requests, context, responses = relay
    requests.put(data_msg(b'request'))
    assert tunnel.peer.recv(100) == b'request'
    tunnel.peer.sendall(b'reply')
    assert next(responses).data == b'reply'


def test_relay_queue_bounded(make_server, monkeypatch):
    """qemu-nbd is not read faster than the client gets its data."""
    from mtda.grpc import servicer
    monkeypatch.setattr(servicer._NbdRelay, 'QUEUE_SIZE', 2)
    relays = []
    init = servicer._NbdRelay.__init__

    def capture(self, *args):
        init(self, *args)
        relays.append(self)

    monkeypatch.setattr(servicer._NbdRelay, '__init__', capture)
    s = make_server()
    tunnel = FakeTunnel()
    monkeypatch.setattr(s, 'storage_export',
                        lambda readonly, session=None, name=None: tunnel)
    requests = Requests(open_msg())
    context = Context()
    responses = servicer.MtdaServicer(s).StorageNbd(requests, context)
    assert next(responses).control.type == mtda_pb2.NbdControl.READY
    queued = relays[0].queue

    def wait_queued(count):
        deadline = time.monotonic() + 5
        while queued.qsize() < count and time.monotonic() < deadline:
            time.sleep(0.01)
        return queued.qsize()

    # two messages queued
    for i in range(2):
        tunnel.peer.sendall(bytes([i]) * 4)
        assert wait_queued(i + 1) == i + 1
    # the third one waits for room in the queue, the fourth one in the
    # socket
    tunnel.peer.sendall(b'\x02' * 4)
    time.sleep(0.2)
    tunnel.peer.sendall(b'\x03' * 4)
    time.sleep(0.2)
    assert queued.qsize() == 2
    assert [next(responses).data for _ in range(4)] == \
        [bytes([i]) * 4 for i in range(4)]
    context.cancel()
    requests.end()


def test_relay_release_request(relay):
    tunnel, requests, context, responses = relay
    tunnel.release('agent stopped')
    msg = next(responses)
    assert msg.control.type == mtda_pb2.NbdControl.RELEASE_REQUESTED
    assert msg.control.message == 'agent stopped'


def test_relay_release_request_before_end(relay):
    """An export stopped at once (e.g. forced release): the request to
    release it is sent before the stream ends."""
    tunnel, requests, context, responses = relay
    tunnel.release(f'released by {OTHER} (forced)')
    # qemu-nbd stopped
    tunnel.peer.close()
    messages = list(responses)
    assert [(m.control.type, m.control.message) for m in messages] == [
        (mtda_pb2.NbdControl.RELEASE_REQUESTED,
         f'released by {OTHER} (forced)')]
    assert tunnel.closed.is_set()


def test_relay_release_request_after_export_stopped(relay):
    tunnel, requests, context, responses = relay
    tunnel.peer.close()
    time.sleep(0.2)
    tunnel.release(f'session {OWNER} inactive')
    messages = list(responses)
    assert [m.control.message for m in messages] == [
        f'session {OWNER} inactive']


def test_relay_ends_with_client(relay):
    tunnel, requests, context, responses = relay
    # the end of the requests closes the connection to qemu-nbd for
    # writing, which then exits
    requests.end()
    assert tunnel.peer.recv(100) == b''
    tunnel.peer.close()
    assert list(responses) == []
    assert tunnel.closed.is_set()


def test_relay_ends_when_cancelled(relay):
    tunnel, requests, context, responses = relay
    context.cancel()
    assert list(responses) == []
    assert tunnel.closed.is_set()


def test_relay_pings_session(relay, monkeypatch):
    from mtda.grpc import servicer
    tunnel, requests, context, responses = relay
    monkeypatch.setattr(servicer._NbdRelay, 'PING_INTERVAL', -1)
    tunnel.peer.sendall(b'x')
    next(responses)
    assert tunnel.pings > 0


def test_relay_requires_open(make_server):
    from mtda.grpc.servicer import MtdaServicer
    responses = MtdaServicer(make_server()).StorageNbd(
        Requests(data_msg(b'x')), Context())
    with pytest.raises(RuntimeError, match='opened first'):
        next(responses)


def test_relay_export_error(make_server):
    from mtda.grpc.servicer import MtdaServicer
    responses = MtdaServicer(make_server()).StorageNbd(
        Requests(open_msg()), Context())
    msg = next(responses)
    assert msg.control.type == mtda_pb2.NbdControl.ERROR
    assert 'no storage configured' in msg.control.message
    assert list(responses) == []


# -- exports of the storage service -------------------------------------------

@pytest.fixture
def server(make_server, fake_nbd, monkeypatch, tmp_path):
    """A started server with a storage exported with a fake qemu-nbd."""
    import mtda.services.storage
    exports = []

    class Export:
        def __init__(self, medium, path, readonly=None):
            self.medium = medium
            self.path = path
            self.readonly = readonly
            self.stopped = False
            exports.append(self)

        def start(self):
            pass

        def connect(self):
            self.socket, self.peer = socket.socketpair()
            return self.socket

        def stop(self):
            self.stopped = True

    monkeypatch.setattr(mtda.services.storage, 'NbdExport', Export)
    s = make_storage_server(make_server)
    s.storage.hotplug = True
    assert run_with_timeout(s.start) is True
    s.exports = exports
    yield s
    s.stop()


def test_export(server, tmp_path):
    s = server
    tunnel = s.storage_export(True, session=OWNER)
    export = s.exports[0]
    assert export.readonly is True
    assert export.medium.path == '/dev/fake-primary'
    assert export.path == str(tmp_path / 'run' / 'nbd' / 'storage.sock')
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    lease = s.storage_service.lease
    assert (lease.kind, lease.session) == (LEASE.EXPORT, OWNER)
    assert s.storage_locked(session=OTHER) is True
    with pytest.raises(RuntimeError, match=f'exported to {OWNER}'):
        s.storage_mount(session=OTHER)
    tunnel.close()
    assert export.stopped is True
    assert s.storage_service.lease is None


def test_export_conflicts_with_mount(server):
    s = server
    s.storage_mount(session=OTHER)
    with pytest.raises(RuntimeError, match=f'mounted by {OTHER}'):
        s.storage_export(session=OWNER)
    assert s.exports == []


def test_export_kept_on_power_off(server):
    s = server
    assert s.target_on() is True
    tunnel = s.storage_export(session=OWNER)
    requested = []
    tunnel.on_release(requested.append)
    assert run_with_timeout(s.target_off) is True
    # the hotplugged storage stays exported
    assert requested == []
    assert s.storage_service.lease.kind == LEASE.EXPORT
    tunnel.close()
    assert s.storage_service.lease is None


def test_export_released_by_session(server):
    s = server
    tunnel = s.storage_export(session=OWNER)
    tunnel.on_release(lambda reason: threading.Thread(
        target=tunnel.close).start())
    assert run_with_timeout(lambda: s.storage_release(session=OWNER)) is True
    assert s.storage_service.lease is None
    assert s.exports[0].stopped is True


# -- end to end ----------------------------------------------------------------

@pytest.fixture
def agent(make_server, tmp_path, monkeypatch):
    """A gRPC server whose storage is an image exported with qemu-nbd
    (needs qemu-img and qemu-nbd, no privileges: the client side is served
    by qemu-io instead of the kernel)."""
    for tool in ('qemu-img', 'qemu-nbd', 'qemu-io'):
        if shutil.which(tool) is None:
            pytest.skip(f'{tool} not found')
    from mtda.grpc import mtda_pb2_grpc
    from mtda.grpc.servicer import MtdaServicer
    from conftest import FakeStorage

    image = tmp_path / 'disk.img'
    cow = tmp_path / 'disk.qcow2'
    subprocess.check_call(['qemu-img', 'create', '-q', '-f', 'raw',
                           str(image), '1M'])
    subprocess.check_call(['qemu-img', 'create', '-q', '-f', 'qcow2', '-F',
                           'raw', '-b', str(image), str(cow)])
    monkeypatch.setattr(CONSTS.STORAGE, 'RUN_DIR', str(tmp_path / 'run'))

    s = make_storage_server(make_server)
    s.storage.hotplug = True
    s.storage.mode = CONSTS.STORAGE.ON_HOST
    s.storage.format = 'qcow2'
    monkeypatch.setattr(FakeStorage, 'medium',
                        lambda self: Medium(str(cow)))
    assert s.start() is True

    server = grpc.server(concurrent.futures.ThreadPoolExecutor(
        max_workers=8))
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(s), server)
    port = server.add_insecure_port('127.0.0.1:0')
    server.start()
    s.port = port
    s.image = image
    s.cow = cow
    yield s
    server.stop(grace=1)
    s.stop()


def test_tunnel_end_to_end(agent, write_config, tmp_path):
    from mtda.client import Client
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER,
                    config_files=write_config(''))
    path = str(tmp_path / 'client' / 'nbd.sock')
    tunnel = client.storage_tunnel(path)
    try:
        assert agent.storage_service.lease.kind == LEASE.EXPORT
        url = f'nbd+unix:///?socket={path}'
        # write through the tunnel: the qcow2 image receives the data
        subprocess.check_call(['qemu-io', '-f', 'raw', '-c',
                               'write -P 0xab 4096 4096', url],
                              stdout=subprocess.DEVNULL)
        assert tunnel.closed.wait(10)
    finally:
        tunnel.close()
        client.stop()
    # the export ended with the connection of the client
    lease = agent.storage_service.lease
    assert lease is None or lease.done.wait(5)
    assert agent.storage_service.lease is None
    assert not os.path.exists(agent.storage_service.socket_path)
    out = subprocess.check_output(['qemu-io', '-f', 'qcow2', '-c',
                                   'read -P 0xab 4096 4096', str(agent.cow)],
                                  text=True)
    assert 'read 4096/4096' in out
    # the base image is untouched
    assert agent.image.read_bytes() == b'\0' * 1024 * 1024


def test_tunnel_refused(agent, write_config, tmp_path):
    from mtda.client import Client
    lease(agent.storage_service, session=OTHER)
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER,
                    config_files=write_config(''))
    try:
        with pytest.raises(RuntimeError, match=f'written by {OTHER}'):
            client.storage_tunnel(str(tmp_path / 'nbd.sock'))
    finally:
        client.stop()


def test_tunnel_release_requested(agent, write_config, tmp_path):
    from mtda.client import Client
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER,
                    config_files=write_config(''))
    path = str(tmp_path / 'nbd.sock')
    tunnel = client.storage_tunnel(path)
    released = []

    def on_release(reason):
        released.append(reason)
        # the NBD client disconnects
        conn.close()

    tunnel.on_release = on_release
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.connect(path)
    try:
        # qemu-nbd greets its client through the tunnel
        assert conn.recv(8) == b'NBDMAGIC'
        # a single connection is served: no one else may connect
        assert not os.path.exists(path)
        assert run_with_timeout(
            lambda: agent.storage_release(session=OWNER)) is True
        assert released == [f'released by {OWNER}']
        assert tunnel.closed.wait(10)
        assert agent.storage_service.lease is None
    finally:
        tunnel.close()
        client.stop()


def test_agent_stop_releases_tunnel(agent, write_config, tmp_path):
    """Before the agent stops, the clients are asked to release their
    exports while their data may still be written."""
    from mtda.client import Client
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER,
                    config_files=write_config(''))
    path = str(tmp_path / 'nbd.sock')
    tunnel = client.storage_tunnel(path)
    released = []

    def on_release(reason):
        released.append(reason)
        conn.close()

    tunnel.on_release = on_release
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.connect(path)
    try:
        assert conn.recv(8) == b'NBDMAGIC'
        run_with_timeout(agent.release_storage)
        assert released == ['agent stopped']
        assert tunnel.closed.wait(10)
        assert agent.storage_service.lease is None
        with pytest.raises(RuntimeError, match='the agent is stopping'):
            client.storage_tunnel(str(tmp_path / 'other.sock'))
    finally:
        tunnel.close()
        client.stop()


def test_tunnel_forced_release(agent, write_config, tmp_path):
    """A storage released by force by another session: its client is told
    why before the tunnel closes."""
    from mtda.client import Client
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER,
                    config_files=write_config(''))
    path = str(tmp_path / 'nbd.sock')
    tunnel = client.storage_tunnel(path)
    released = []
    tunnel.on_release = lambda reason: released.append(
        (reason, tunnel.closed.is_set()))
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.connect(path)
    try:
        assert conn.recv(8) == b'NBDMAGIC'
        assert run_with_timeout(lambda: agent.storage_release(
            force=True, session=OTHER)) is True
        assert tunnel.closed.wait(10)
        assert released == [(f'released by {OTHER} (forced)', False)]
        assert agent.storage_service.lease is None
    finally:
        conn.close()
        tunnel.close()
        client.stop()


def test_local_mount_reports_release_reason(monkeypatch):
    """The reason given by the agent is reported, not the end of the
    tunnel following it."""
    from mtda.tunnel import LocalMount
    mount = LocalMount(None, 'agent', 'storage')
    mount.tunnel = FakeTunnel()
    monkeypatch.setattr(mount, 'stop', lambda: None)
    mount._on_release(f'released by {OTHER} (forced)')
    mount.tunnel.closed.set()
    mount.wait()
    assert mount.reason == f'released by {OTHER} (forced)'
    lost = LocalMount(None, 'agent', 'storage')
    lost.tunnel = FakeTunnel()
    monkeypatch.setattr(lost, 'stop', lambda: None)
    lost.tunnel.closed.set()
    lost.wait()
    assert lost.reason == 'connection to the agent lost'
