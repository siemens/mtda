# ---------------------------------------------------------------------------
# Unit tests for the local mounts of the shared storages (client side)
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import json
import os
import signal
import threading
from types import SimpleNamespace

import pytest

from mtda import blockdev, tunnel
from mtda.blockdev import Layout, Partition
from mtda.tunnel import LocalMount


class FakeTunnel:
    def __init__(self, path, name, readonly):
        self.path = path
        self.name = name
        self.readonly = readonly
        self.on_release = None
        self.closed = threading.Event()
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        self.closed.set()


class FakeClient:
    def __init__(self):
        self.tunnels = []

    def storage_tunnel(self, path, name=None, readonly=False):
        t = FakeTunnel(path, name, readonly)
        self.tunnels.append(t)
        return t


@pytest.fixture
def host(monkeypatch, tmp_path):
    """This machine: runtime and media directories in tmp_path, a free
    /dev/nbd5 and the commands run (nbd-client -d closes the tunnel)."""
    commands = []
    mounted = []
    client = FakeClient()
    monkeypatch.setattr(tunnel, 'RUN_DIR', str(tmp_path / 'run'))
    monkeypatch.setattr(tunnel, 'MEDIA_DIR', str(tmp_path / 'media'))
    monkeypatch.setattr(blockdev, 'load_nbd_module', lambda: None)
    monkeypatch.setattr(blockdev, 'free_nbd_device', lambda: '/dev/nbd5')
    monkeypatch.setattr(blockdev, 'wait_for_nbd',
                        lambda device, timeout=10: True)
    monkeypatch.setattr(blockdev, 'wait_for', lambda path, timeout: True)
    monkeypatch.setattr(blockdev, 'inspect', lambda device: Layout(
        100, 'dos', partitions=[Partition(1, None, 10, 'vfat'),
                                Partition(2, None, 90, 'ext4')]))

    def mount(device, mountpoint, readonly=False):
        os.makedirs(mountpoint, exist_ok=True)
        mounted.append((device, mountpoint, readonly))
        return True

    def umount(mountpoint, lazy=False, remove=True):
        mounted[:] = [m for m in mounted if m[1] != mountpoint]
        return True

    def run(cmd, **kwargs):
        commands.append(cmd)
        if cmd[:2] == ['nbd-client', '-d']:
            for t in client.tunnels:
                t.closed.set()
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(blockdev, 'mount', mount)
    monkeypatch.setattr(blockdev, 'umount', umount)
    monkeypatch.setattr(tunnel.subprocess, 'run', run)
    return SimpleNamespace(commands=commands, mounted=mounted,
                           client=client, tmp=tmp_path)


def test_local_mount(host):
    mount = LocalMount(host.client, 'agent', 'storage')
    paths = mount.start()
    base = host.tmp / 'media' / 'agent' / 'storage'
    assert paths == [str(base / 'p1'), str(base / 'p2')]
    t = host.client.tunnels[0]
    assert t.path == str(host.tmp / 'run' / 'agent' / 'nbd-storage.sock')
    assert (t.name, t.readonly) == ('storage', False)
    assert host.commands == [['nbd-client', '-unix', t.path, '/dev/nbd5']]
    state = LocalMount.load('agent', 'storage')
    assert state['pid'] == os.getpid()
    assert state['device'] == '/dev/nbd5'
    assert state['mountpoints'] == paths

    # released when the agent asks for it
    t.on_release('target powered off')
    mount.wait()
    assert mount.reason == 'target powered off'
    assert host.mounted == []
    assert ['nbd-client', '-d', '/dev/nbd5'] in host.commands
    assert t.close_calls == 1
    assert LocalMount.load('agent', 'storage') is None


def test_local_mount_partition_on_mountpoint(host):
    target = str(host.tmp / 'mnt')
    mount = LocalMount(host.client, 'agent', 'data', 'p2', target,
                       readonly=True)
    assert mount.start() == [target]
    assert host.mounted == [('/dev/nbd5p2', target, True)]
    assert host.client.tunnels[0].readonly is True
    mount.release('done')
    mount.wait()
    assert host.mounted == []


def test_local_mount_without_file_system(host, monkeypatch):
    monkeypatch.setattr(blockdev, 'inspect', lambda device: Layout(100))
    mount = LocalMount(host.client, 'agent', 'storage')
    # the NBD device may still be used
    assert mount.start() == []
    assert mount.device == '/dev/nbd5'
    mount.stop()


def test_local_mount_failure_cleans_up(host, monkeypatch):
    mount = LocalMount(host.client, 'agent', 'storage', 'p3')
    with pytest.raises(RuntimeError, match='partition 3 not found'):
        mount.start()
    assert ['nbd-client', '-d', '/dev/nbd5'] in host.commands
    assert host.client.tunnels[0].close_calls == 1
    assert LocalMount.load('agent', 'storage') is None


def test_local_mount_nbd_client_failure(host, monkeypatch):
    def run(cmd, **kwargs):
        host.commands.append(cmd)
        return SimpleNamespace(returncode=1, stdout='', stderr='no nbd')

    monkeypatch.setattr(tunnel.subprocess, 'run', run)
    mount = LocalMount(host.client, 'agent', 'storage')
    with pytest.raises(RuntimeError, match='nbd-client failed: no nbd'):
        mount.start()
    # nothing to disconnect, the tunnel is closed
    assert ['nbd-client', '-d', '/dev/nbd5'] not in host.commands
    assert host.client.tunnels[0].close_calls == 1


def test_local_mount_lost_connection(host):
    mount = LocalMount(host.client, 'agent', 'storage')
    mount.start()
    host.client.tunnels[0].closed.set()
    mount.wait()
    assert mount.reason == 'connection to the agent lost'
    assert host.mounted == []


def test_already_mounted(host):
    mount = LocalMount(host.client, 'agent', 'storage')
    mount.start()
    try:
        with pytest.raises(RuntimeError, match='already mounted'):
            LocalMount(host.client, 'agent', 'storage').start()
    finally:
        mount.stop()


def test_mount_left_behind_cleaned_up(host, monkeypatch, capsys):
    """A mount whose process died is cleaned up before mounting again."""
    state = write_state(host, 4242)
    monkeypatch.setattr(tunnel, '_alive', lambda pid: False)
    monkeypatch.setattr(blockdev, 'nbd_in_use', lambda name: True)
    host.mounted.append(('/dev/nbd5p1', state['mountpoints'][0], False))
    mount = LocalMount(host.client, 'agent', 'storage')
    mount.start()
    assert 'cleaning up the previous mount' in capsys.readouterr().err
    assert host.commands[0] == ['nbd-client', '-d', '/dev/nbd5']
    assert [m[0] for m in host.mounted] == ['/dev/nbd5p1', '/dev/nbd5p2']
    assert LocalMount.load('agent', 'storage')['pid'] == os.getpid()
    mount.stop()


def test_busy_mount_unmounted_lazily(host, monkeypatch, capsys):
    mount = LocalMount(host.client, 'agent', 'storage')
    mount.start()
    timeouts = []

    def umount_safely(path, timeout=0, remove=True):
        timeouts.append(timeout)
        return path.endswith('p2')

    monkeypatch.setattr(blockdev, 'umount_safely', umount_safely)
    mount.stop()
    err = capsys.readouterr().err
    assert 'p2 busy (see fuser -m), unmounted lazily' in err
    assert 'p1' not in err
    assert 0 < timeouts[0] <= tunnel.BUSY_TIMEOUT
    assert ['nbd-client', '-d', '/dev/nbd5'] in host.commands


def write_state(host, pid, storage='storage'):
    os.makedirs(LocalMount.run_dir('agent'), exist_ok=True)
    state = {'pid': pid, 'device': '/dev/nbd5',
             'mountpoints': [str(host.tmp / 'm' / 'p1')],
             'socket': str(host.tmp / 'run' / 'agent' / 'nbd.sock')}
    with open(LocalMount.state_file('agent', storage), 'w') as f:
        json.dump(state, f)
    return state


def test_unmount_not_mounted(host):
    assert LocalMount.unmount('agent', 'storage') is False


def test_unmount_stops_server(host, monkeypatch):
    write_state(host, 4242)
    alive = {4242}
    signals = []

    def kill(pid, sig):
        if pid not in alive:
            raise ProcessLookupError()
        if sig:
            signals.append(sig)
            alive.discard(pid)

    monkeypatch.setattr(tunnel.os, 'kill', kill)
    assert LocalMount.unmount('agent', 'storage') is True
    assert signals == [signal.SIGTERM]
    assert LocalMount.load('agent', 'storage') is None


def test_unmount_stuck_server(host, monkeypatch):
    write_state(host, 4242)
    monkeypatch.setattr(tunnel.os, 'kill', lambda pid, sig: None)
    with pytest.raises(RuntimeError, match='use --force'):
        LocalMount.unmount('agent', 'storage', timeout=0)


def test_forced_unmount(host, monkeypatch):
    state = write_state(host, 4242)
    alive = {4242}
    signals = []

    def kill(pid, sig):
        if pid not in alive:
            raise ProcessLookupError()
        if sig:
            signals.append(sig)
            alive.discard(pid)

    monkeypatch.setattr(tunnel.os, 'kill', kill)
    monkeypatch.setattr(blockdev, 'nbd_in_use', lambda name: True)
    host.mounted.append(('/dev/nbd5p1', state['mountpoints'][0], False))
    assert LocalMount.unmount('agent', 'storage', force=True) is True
    assert signals == [signal.SIGKILL]
    # what the killed process left behind is cleaned up
    assert host.mounted == []
    assert host.commands == [['nbd-client', '-d', '/dev/nbd5']]
    assert LocalMount.load('agent', 'storage') is None


def test_requirements(monkeypatch):
    monkeypatch.setattr(tunnel.sys, 'platform', 'darwin')
    with pytest.raises(RuntimeError, match='only supported on Linux'):
        LocalMount.check_requirements()
    monkeypatch.setattr(tunnel.sys, 'platform', 'linux')
    monkeypatch.setattr(tunnel.os, 'geteuid', lambda: 1000)
    with pytest.raises(RuntimeError, match='sudo'):
        LocalMount.check_requirements()
    monkeypatch.setattr(tunnel.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(tunnel.shutil, 'which', lambda cmd: None)
    with pytest.raises(RuntimeError, match='nbd-client not found'):
        LocalMount.check_requirements()


def test_files_named_after_agent_and_storage(host):
    assert LocalMount.state_file('host:1/x', 'data') == \
        str(host.tmp / 'run' / 'host_1_x' / 'data.json')
    assert LocalMount.log_file('agent', 'data') == \
        str(host.tmp / 'run' / 'agent' / 'data.log')


def test_local_connect_without_mount(host):
    conn = LocalMount(host.client, 'agent', 'storage', mount=False)
    assert conn.start() == []
    assert host.mounted == []
    assert conn.device == '/dev/nbd5'
    assert len(conn.layout.partitions) == 2
    state = LocalMount.load('agent', 'storage')
    assert state['mode'] == 'connect'
    assert state['mountpoints'] == []
    with pytest.raises(RuntimeError, match='already connected'):
        LocalMount(host.client, 'agent', 'storage', mount=False).start()
    conn.stop()
    assert LocalMount.load('agent', 'storage') is None


def test_local_connect_with_owner(host, monkeypatch):
    set_calls = []
    restore_calls = []
    prev = {'/dev/nbd5': [0, 6, 0o660], '/dev/nbd5p1': [0, 6, 0o660]}
    monkeypatch.setattr(blockdev, 'resolve_user',
                        lambda user: 1001 if user == 'alice' else 0)
    monkeypatch.setattr(blockdev, 'set_owner',
                        lambda dev, layout, uid: set_calls.append(
                            (dev, len(layout.partitions), uid)) or prev)
    monkeypatch.setattr(blockdev, 'restore_owner',
                        lambda p: restore_calls.append(dict(p)))
    conn = LocalMount(host.client, 'agent', 'storage', mount=False,
                      owner='alice')
    assert conn.start() == []
    assert set_calls == [('/dev/nbd5', 2, 1001)]
    state = LocalMount.load('agent', 'storage')
    assert state['ownership'] == prev
    conn.stop()
    assert restore_calls == [prev, prev]


def test_forced_unmount_restores_owner(host, monkeypatch):
    state = write_state(host, 4242)
    prev = {'/dev/nbd5': [0, 6, 0o660]}
    state['mode'] = 'connect'
    state['ownership'] = prev
    with open(LocalMount.state_file('agent', 'storage'), 'w') as f:
        json.dump(state, f)
    monkeypatch.setattr(tunnel, '_alive', lambda pid: False)
    monkeypatch.setattr(blockdev, 'nbd_in_use', lambda name: True)
    restored = []
    monkeypatch.setattr(blockdev, 'restore_owner',
                        lambda p: restored.append(dict(p)))
    assert LocalMount.unmount('agent', 'storage', force=True) is True
    assert restored == [prev, prev]
