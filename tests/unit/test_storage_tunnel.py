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
import shutil
import socket
import subprocess
import time

import grpc
import pytest

import mtda.constants as CONSTS
from mtda.grpc import mtda_pb2
from mtda.session_id import Session
from mtda.storage.medium import Medium

from conftest import (FakeTunnel, RelayContext, Requests,
                      make_storage_server, run_with_timeout)

OWNER = Session('owner')


def open_msg(name='', readonly=False):
    return mtda_pb2.NbdMessage(open=mtda_pb2.NbdOpen(name=name,
                                                     readonly=readonly))


def test_relay_export_error(make_server):
    from mtda.grpc.servicer import MtdaServicer
    responses = MtdaServicer(make_server()).StorageNbd(
        Requests(open_msg()), RelayContext())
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
    s.storage_service.driver.hotplug = True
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
    assert tunnel.socket is export.socket
    assert not hasattr(tunnel, 'on_release')
    tunnel.close()
    assert export.stopped is True


def test_export_kept_on_power_off(server):
    s = server
    assert s.target_on() is True
    tunnel = s.storage_export(session=OWNER)
    assert run_with_timeout(s.target_off) is True
    # the hotplugged storage stays exported
    assert s.exports[0].stopped is False
    tunnel.close()
    assert s.exports[0].stopped is True


def test_relay_closes_export_tunnel(server):
    """The relay of a tunnel without on_release() (the NBD tunnel) stops
    the export once the stream of the client ended."""
    from mtda.grpc.servicer import MtdaServicer
    requests = Requests(open_msg())
    responses = MtdaServicer(server).StorageNbd(requests, RelayContext())
    msg = next(responses)
    assert msg.control.type == mtda_pb2.NbdControl.READY
    requests.end()
    server.exports[0].peer.close()
    assert run_with_timeout(lambda: list(responses)) == []
    assert server.exports[0].stopped is True


def test_nbd_control_has_no_release_request():
    assert not hasattr(mtda_pb2.NbdControl, 'RELEASE_REQUESTED')
    assert hasattr(mtda_pb2.VideoControl, 'RELEASE_REQUESTED')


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
    from mtda.grpc.gate import GateInterceptor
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
    s.storage_service.driver.hotplug = True
    s.storage_service.driver.mode = CONSTS.STORAGE.ON_HOST
    s.storage_service.driver.format = 'qcow2'
    monkeypatch.setattr(FakeStorage, 'medium',
                        lambda self: Medium(str(cow)))
    assert s.start() is True

    server = grpc.server(concurrent.futures.ThreadPoolExecutor(
        max_workers=8), interceptors=[GateInterceptor(s)])
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(s), server)
    port = server.add_insecure_port('127.0.0.1:0')
    server.start()
    s.port = port
    s.image = image
    s.cow = cow
    yield s
    server.stop(grace=1)
    s.stop()


@pytest.mark.slow
def test_tunnel_end_to_end(agent, write_config, tmp_path):
    from mtda.client import Client
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER.name,
                    config_files=write_config(''))
    path = str(tmp_path / 'client' / 'nbd.sock')
    tunnel = client.storage_tunnel(path)
    try:
        assert os.path.exists(agent.storage_service.socket_path)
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
    assert wait_for(lambda: not os.path.exists(
        agent.storage_service.socket_path))
    out = subprocess.check_output(['qemu-io', '-f', 'qcow2', '-c',
                                   'read -P 0xab 4096 4096', str(agent.cow)],
                                  text=True)
    assert 'read 4096/4096' in out
    # the base image is untouched
    assert agent.image.read_bytes() == b'\0' * 1024 * 1024


def wait_for(predicate, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


@pytest.mark.slow
def test_tunnel_refused_while_target_on(agent, write_config, tmp_path):
    from mtda.client import Client
    agent.storage_service.driver.hotplug = False
    agent.state.set_power(status=CONSTS.POWER.ON)
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER.name,
                    config_files=write_config(''))
    try:
        with pytest.raises(RuntimeError, match='while the target is on'):
            client.storage_tunnel(str(tmp_path / 'nbd.sock'))
    finally:
        client.stop()


@pytest.mark.slow
def test_tunnel_closed_by_target_lock(agent, write_config, tmp_path):
    """Locking the target cancels the calls of the other sessions: their
    exports are stopped."""
    from mtda.client import Client
    client = Client(f'127.0.0.1:{agent.port}', session=OWNER.name,
                    config_files=write_config(''))
    path = str(tmp_path / 'nbd.sock')
    tunnel = client.storage_tunnel(path)
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.connect(path)
    try:
        assert conn.recv(8) == b'NBDMAGIC'
        assert agent.target_lock(session=Session('other', 'key-other'),
                                 force=True) is True
        assert tunnel.closed.wait(10)
        assert wait_for(lambda: not os.path.exists(
            agent.storage_service.socket_path))
    finally:
        conn.close()
        tunnel.close()
        client.stop()


def test_local_mount_reports_release_reason(monkeypatch):
    """The reason given to release() is reported, not the end of the
    tunnel following it."""
    from mtda.tunnel import LocalMount
    mount = LocalMount(None, 'agent', 'storage')
    mount.tunnel = FakeTunnel()
    monkeypatch.setattr(mount, 'stop', lambda: None)
    mount.release('interrupted')
    mount.tunnel.closed.set()
    mount.wait()
    assert mount.reason == 'interrupted'
    lost = LocalMount(None, 'agent', 'storage')
    lost.tunnel = FakeTunnel()
    monkeypatch.setattr(lost, 'stop', lambda: None)
    lost.tunnel.closed.set()
    lost.wait()
    assert lost.reason == 'connection to the agent lost'
