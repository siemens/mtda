# ---------------------------------------------------------------------------
# Unit tests for the storage commands of mtda-cli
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

import click
import pytest

from cli_fakes import FakeClient, invoke
from mtda.cli.commands import storage_local


@pytest.fixture
def client():
    return FakeClient()


def test_storage_info(client):
    client.results['storage_layout'] = {
        'format': 'qcow2', 'size': 8 * 1024**3, 'table': 'gpt',
        'fstype': None, 'label': None, 'partitions': [
            {'number': 1, 'size': 256 * 1024**2, 'fstype': 'vfat',
             'label': 'BOOT'},
            {'number': 2, 'size': 1024**2, 'fstype': None, 'label': None}]}
    result = invoke(['storage', 'info', '-n', 'data'], client)
    assert result.exit_code == 0
    assert client.calls == [('storage_layout', (), {'name': 'data'})]
    out = result.stdout.splitlines()
    assert out[0] == 'Format     : qcow2'
    assert out[1] == 'Size       : 8.00 GiB'
    assert out[2] == 'Partitions : gpt'
    assert out[3].split() == ['p1', '256', 'MiB', 'vfat', 'BOOT']
    assert out[4].split() == ['p2', '1', 'MiB', '-']


def test_storage_info_unpartitioned(client):
    client.results['storage_layout'] = {
        'format': 'raw', 'size': 1024**2, 'table': None, 'fstype': 'ext4',
        'label': 'data', 'partitions': []}
    result = invoke(['storage', 'info'], client)
    assert result.exit_code == 0
    assert 'File system: ext4 (data)' in result.stdout


def test_storage_info_error(client):
    client.results['storage_layout'] = RuntimeError('not attached')
    result = invoke(['storage', 'info'], client)
    assert result.exit_code == 1
    assert 'not attached' in result.stderr


def test_storage_list(client):
    client.results['storage_list'] = [
        ('default', 'qemu', True, True, True, False),
        ('data', 'qemu', False, False, True, False),
        ('backup', 'qemu', False, False, False, True),
    ]

    def fake_status(*args, **kwargs):
        name = kwargs.get('name')
        if name in ('default', 'backup'):
            return ('HOST', False, 0)
        return ('TARGET', False, 0)

    def fake_layout(*args, **kwargs):
        name = kwargs.get('name')
        if name == 'default':
            return {
                'format': 'qcow2', 'size': 8 * 1024**3, 'table': 'gpt',
                'fstype': None, 'label': None,
                'partitions': [
                    {'number': 1, 'size': 256 * 1024**2, 'fstype': 'vfat',
                     'label': 'BOOT'},
                    {'number': 2, 'size': 1024**2, 'fstype': None,
                     'label': None},
                ]
            }
        elif name == 'backup':
            return {
                'format': 'raw', 'size': 1024**3, 'table': None,
                'fstype': 'ext4', 'label': None, 'partitions': []
            }
        raise RuntimeError('shared storage not attached to host')

    client.results['storage_status'] = fake_status
    client.results['storage_layout'] = fake_layout

    result = invoke(['storage', 'list'], client)
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[0].split() == ['NAME', 'DRIVER', 'HOTPLUG', 'FOLLOW',
                                'ATTACHED', 'SIZE', 'PARTITIONS']
    assert lines[1].split() == ['*', 'default', 'qemu', 'yes', 'no', 'host',
                                '8.00', 'GiB', '2', '(p1:', '256', 'MiB,',
                                'p2:', '1', 'MiB)']
    assert lines[2].split() == ['data', 'qemu', 'yes', 'no', 'target', '-',
                                '-']
    assert lines[3].split() == ['backup', 'qemu', 'no', 'yes', 'host', '1.00',
                                'GiB', 'none', '(ext4)']
    assert client.calls[0] == ('storage_list', (), {'details': True})
    # columns are aligned
    assert lines[0].index('DRIVER') == lines[1].index('qemu') == \
        lines[2].index('qemu')


def test_storage_list_empty(client):
    client.results['storage_list'] = []
    result = invoke(['storage', 'list'], client)
    assert result.exit_code == 0
    assert result.stdout == ''


@pytest.mark.parametrize('verb,method,message', [
    ('host', 'storage_to_host', 'to the host'),
    ('target', 'storage_to_target', 'to the target'),
    ('commit', 'storage_commit', 'could not commit'),
    ('rollback', 'storage_rollback', 'could not rollback'),
])
def test_storage_switches(client, verb, method, message):
    client.results[method] = True
    result = invoke(['storage', verb, '-n', 'data'], client)
    assert result.exit_code == 0
    assert client.calls == [(method, (), {'name': 'data'})]
    client.results[method] = False
    result = invoke(['storage', verb], client)
    assert result.exit_code == 1
    assert message in result.stderr


def test_storage_write(client, tmp_path):
    image = tmp_path / 'image.wic'
    image.write_bytes(b'')
    result = invoke(['storage', 'write', str(image), '-n', 'data'], client)
    assert result.exit_code == 0
    assert client.calls[1] == ('storage_write_image', (str(image),),
                               {'name': 'data'})
    # the screen showing the progress is detached
    assert client.calls[-1] == ('console_remote', (None, None), {})
    client.results['storage_write_image'] = OSError('no space left')
    result = invoke(['storage', 'write', str(image)], client)
    assert result.exit_code == 1
    assert "'storage write' failed! (no space left)" in result.stderr


def test_storage_write_rpc_error(client, tmp_path):
    import grpc

    class RpcError(grpc.RpcError):
        def details(self):
            return 'qemu-nbd not found on the agent'

        def __str__(self):
            return '<_InactiveRpcError of RPC ...>'

    image = tmp_path / 'image.wic'
    image.write_bytes(b'')
    client.results['storage_write_image'] = RpcError()
    result = invoke(['storage', 'write', str(image)], client)
    assert result.exit_code == 1
    assert "'storage write' failed! (qemu-nbd not found on the agent)" \
        in result.stderr


@pytest.mark.parametrize('part,mountpoint,expected', [
    (None, None, (None, None)),
    ('p1', None, ('p1', None)),
    ('2', None, ('2', None)),
    ('disk', None, ('disk', None)),
    ('/mnt/x', None, (None, '/mnt/x')),
    ('p1', '/mnt/x', ('p1', '/mnt/x')),
])
def test_mount_targets(part, mountpoint, expected):
    assert storage_local.mount_targets(part, mountpoint) == expected


def test_mount_targets_relative(tmp_path):
    assert storage_local.mount_targets('mnt', None) == \
        (None, str(tmp_path / 'mnt'))


def test_mount_targets_invalid_partition():
    with pytest.raises(click.UsageError, match="invalid partition 'x'"):
        storage_local.mount_targets('x', '/mnt')


def test_mount_on_agent(client):
    client.results['storage_mount'] = ['/media/mtda/storage/p1']
    result = invoke(['storage', 'mount', 'p1', '--on-agent', '--ro', '-n',
                     'data'], client)
    assert result.exit_code == 0
    assert client.calls == [('storage_mount', ('p1',),
                             {'readonly': True, 'name': 'data'})]
    assert result.stdout == '/media/mtda/storage/p1\n'


@pytest.mark.parametrize('argv,error', [
    (['/mnt'], 'mount point'),
    (['--foreground'], '--foreground'),
])
def test_mount_on_agent_invalid(client, argv, error):
    result = invoke(['storage', 'mount', '--on-agent'] + argv, client)
    assert result.exit_code == 2
    assert error in result.stderr
    assert client.calls == []


def test_mount_local_requirements(client, monkeypatch):
    from mtda.tunnel import LocalMount

    def check():
        raise RuntimeError('local mounts require root privileges')

    monkeypatch.setattr(LocalMount, 'check_requirements', check)
    result = invoke(['storage', 'mount'], client)
    assert result.exit_code == 1
    assert 'root privileges' in result.stderr


def no_background(*args, **kwargs):
    pytest.fail('background')


def _fake_foreground_mount(monkeypatch, client, mount_cls):
    monkeypatch.setattr('mtda.tunnel.LocalMount', mount_cls)
    monkeypatch.setattr(storage_local.background, 'run_detached',
                        no_background)
    client.results['storage_name'] = 'storage'
    signals = []
    monkeypatch.setattr(storage_local.background.signal, 'signal',
                        lambda signum, handler: signals.append(signum))
    return signals


def _fake_background_popen(monkeypatch, tmp_path, client, result):
    import io
    import sys
    import mtda.tunnel
    from mtda.cli import background
    monkeypatch.setattr(mtda.tunnel, 'RUN_DIR', str(tmp_path / 'run'))
    monkeypatch.setattr(mtda.tunnel.LocalMount, 'check_requirements',
                        lambda: None)
    client.results.update(session='alice@laptop', storage_name='storage')
    started = []

    class Stdin(io.BytesIO):
        def __init__(self, dup_fd):
            super().__init__()
            self._dup_fd = dup_fd

        def close(self):
            try:
                spec = json.loads(self.getvalue())
                entry = started[-1]
                entry['spec'] = spec
                assert entry['kwargs']['pass_fds'] == (spec['ready_fd'],)
                if result is not None:
                    os.write(self._dup_fd, json.dumps(result).encode())
            finally:
                os.close(self._dup_fd)
                super().close()

    class Popen:
        def __init__(self, cmd, env=None, stdin=None, **kwargs):
            assert cmd == [sys.executable, '-m', 'mtda.cli.background']
            assert stdin == background.subprocess.PIPE
            dup_fd = os.dup(kwargs['pass_fds'][0])
            self.stdin = Stdin(dup_fd)
            started.append({'cmd': cmd, 'env': env, 'kwargs': kwargs,
                            'spec': None})

        def kill(self):
            pass

    monkeypatch.setattr(background.subprocess, 'Popen', Popen)
    return started


def test_mount_local_foreground(client, monkeypatch):
    created = []

    class Mount:
        @staticmethod
        def check_requirements():
            pass

        def __init__(self, client, agent, storage, part, mountpoint,
                     readonly):
            created.append((agent, storage, part, mountpoint, readonly))
            self.device = '/dev/nbd1'
            self.reason = 'signal 2'

        def start(self):
            return ['/media/mtda/agent/storage/p1']

        def wait(self):
            pass

    signals = _fake_foreground_mount(monkeypatch, client, Mount)
    result = invoke(['storage', 'mount', 'p1', '--foreground'], client)
    assert result.exit_code == 0
    assert created == [('agent', 'storage', 'p1', None, False)]
    out = result.stdout
    assert "storage 'storage' of agent attached to /dev/nbd1" in out
    assert 'mounted on /media/mtda/agent/storage/p1' in out
    assert "storage 'storage' unmounted (signal 2)" in out
    assert signals


def test_mount_local_background(client, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'check_requirements', lambda: None)
    client.results.update(storage_name='data', session='alice@laptop')
    started = []

    def run_detached(ctx, log, failure, timeout, task, params=None):
        started.append((log, ctx.client.session(), task, params))
        return {'device': '/dev/nbd2', 'mountpoints': ['/m/p1']}

    monkeypatch.setattr(storage_local.background, 'run_detached',
                        run_detached)
    result = invoke(['storage', 'mount', '-n', 'data'], client)
    assert result.exit_code == 0
    assert started == [(LocalMount.log_file('agent', 'data'),
                        'alice@laptop', 'storage.mount',
                        {'storage': 'data', 'part': None,
                         'mountpoint': None, 'ro': False})]
    assert 'mounted on /m/p1' in result.stdout


def test_umount_remote(client, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'load', lambda agent, storage: None)
    client.results.update(storage_name='storage', storage_unmount=True)
    result = invoke(['storage', 'umount'], client)
    assert result.exit_code == 0
    assert client.calls[-1] == ('storage_unmount', (), {'name': 'storage'})


def test_umount_not_mounted(client, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'load', lambda agent, storage: None)
    client.results.update(storage_name='storage', storage_unmount=False)
    result = invoke(['storage', 'umount'], client)
    assert result.exit_code == 1
    assert "storage 'storage' is not mounted" in result.stderr
    assert client.calls[-1] == ('storage_unmount', (), {'name': 'storage'})


def test_disconnect_not_connected(client, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'load', lambda agent, storage: None)
    client.results.update(storage_name='storage', storage_unmount=True)
    result = invoke(['storage', 'disconnect'], client)
    assert result.exit_code == 1
    assert "storage 'storage' is not connected" in result.stderr
    # connections are local only: the agent is not asked to unmount
    assert [c for c in client.calls if c[0] == 'storage_unmount'] == []


@pytest.mark.parametrize('verb', ['umount', 'disconnect'])
@pytest.mark.parametrize('force', [False, True])
def test_umount_local(client, monkeypatch, verb, force):
    from mtda.tunnel import LocalMount
    unmounted = []
    monkeypatch.setattr(LocalMount, 'load', lambda agent, storage: {})
    monkeypatch.setattr(LocalMount, 'unmount',
                        lambda agent, storage, force: unmounted.append(
                            (agent, storage, force)) or True)
    client.results.update(storage_name='storage', storage_unmount=False)
    argv = ['storage', verb, '-n', 'storage']
    result = invoke(argv + (['--force'] if force else []), client)
    assert result.exit_code == 0
    assert unmounted == [('agent', 'storage', force)]
    assert ('storage_name', ('storage',), {}) in client.calls
    # unmounted locally: the agent mount is left alone (--force only kills
    # the local mount process)
    assert [c for c in client.calls if c[0] == 'storage_unmount'] == []


@pytest.mark.parametrize('result,status', [
    ({'device': '/dev/nbd2', 'mountpoints': ['/m/p1']}, 0),
    ({'error': 'no free NBD device'}, 1),
    (None, 1),
])
def test_mount_in_background(client, monkeypatch, tmp_path, result, status):
    started = _fake_background_popen(monkeypatch, tmp_path, client, result)
    res = invoke(['storage', 'mount', '--', 'p1', '/tmp/-dir'], client)
    assert res.exit_code == status
    entry = started[0]
    assert entry['env']['MTDA_SESSION'] == 'alice@laptop'
    assert entry['kwargs']['start_new_session'] is True
    assert entry['spec']['task'] == 'storage.mount'
    assert entry['spec']['remote'] == 'agent'
    assert entry['spec']['params'] == {
        'storage': 'storage', 'part': 'p1',
        'mountpoint': '/tmp/-dir', 'ro': False}
    if status == 0:
        assert 'attached to /dev/nbd2' in res.stdout
        assert 'mounted on /m/p1' in res.stdout
    elif result is None:
        assert 'the mount failed (see' in res.stderr
    else:
        assert 'no free NBD device' in res.stderr


def test_report_ready():
    from mtda.cli import background
    r, w = os.pipe()
    background.report_ready(w, {'device': '/dev/nbd0'})
    with os.fdopen(r) as f:
        assert json.load(f) == {'device': '/dev/nbd0'}


@pytest.mark.parametrize('argv,expected', [
    ([], (None, False, False)),
    (['--user', '--ro', '--foreground'], ('', True, True)),
    (['--user', 'alice'], ('alice', False, False)),
    (['--user', 'alice', '--ro'], ('alice', True, False)),
])
def test_storage_connect_args(client, monkeypatch, tmp_path, argv, expected):
    from mtda.tunnel import LocalMount
    created = []
    users = []

    class Mount(LocalMount):
        @staticmethod
        def check_requirements():
            pass

        def __init__(self, client, agent, storage, readonly=False,
                     mount=True, owner=None):
            created.append((owner, readonly))

    user, ro, foreground = expected
    if not foreground:
        started = _fake_background_popen(
            monkeypatch, tmp_path, client,
            {'device': '/dev/nbd2', 'partitions': []})
    monkeypatch.setattr('mtda.tunnel.LocalMount', Mount)
    monkeypatch.setattr('mtda.blockdev.resolve_user',
                        lambda user: users.append(user) or 1001)
    monkeypatch.setattr(storage_local, 'serve', lambda *args, **kwargs: 0)
    client.results['storage_name'] = 'storage'
    result = invoke(['storage', 'connect'] + argv, client)
    assert result.exit_code == 0, result.stderr
    assert users == ([] if user is None else [user])
    if foreground:
        assert created == [(user, ro)]
    else:
        assert created == []
        spec = started[0]['spec']
        assert spec['task'] == 'storage.connect'
        assert spec['params'] == {'storage': 'storage', 'ro': ro,
                                  'user': user}
        from mtda.cli.context import Context
        ctx = Context(remote='agent')
        ctx.client = client
        assert storage_local.run_connect(ctx, **spec['params']) == 0
        assert created == [(user, ro)]


def test_connect_foreground(client, monkeypatch):
    from mtda.blockdev import Layout, Partition
    created = []

    class Mount:
        @staticmethod
        def check_requirements():
            pass

        def __init__(self, client, agent, storage, readonly=False,
                     mount=True, owner=None):
            created.append((agent, storage, readonly, mount, owner))
            self.device = '/dev/nbd1'
            self.layout = Layout(1024**3, 'gpt', partitions=[
                Partition(1, '/dev/nbd1p1', 256 * 1024**2, 'vfat', 'BOOT'),
                Partition(2, None, 512 * 1024**2, 'ext4', 'root'),
            ])
            self.reason = 'signal 2'

        def start(self):
            return []

        def wait(self):
            pass

    signals = _fake_foreground_mount(monkeypatch, client, Mount)
    monkeypatch.setattr('mtda.blockdev.resolve_user', lambda user: 1001)
    result = invoke(['storage', 'connect', '--foreground', '--ro', '--user',
                     'alice'], client)
    assert result.exit_code == 0
    assert created == [('agent', 'storage', True, False, 'alice')]
    out = result.stdout.splitlines()
    assert out[0] == "storage 'storage' of agent connected to /dev/nbd1"
    assert out[1].split() == ['/dev/nbd1p1', '256', 'MiB', 'vfat', 'BOOT']
    assert out[2].split() == ['/dev/nbd1p2', '512', 'MiB', 'ext4', 'root']
    assert out[3] == 'press Ctrl-C to disconnect'
    assert out[4] == "storage 'storage' disconnected (signal 2)"
    assert signals


def test_connect_user_validation_before_background(client, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'check_requirements', lambda: None)
    monkeypatch.delenv('SUDO_USER', raising=False)
    monkeypatch.setattr(storage_local.background, 'run_detached',
                        no_background)
    result = invoke(['storage', 'connect', '--user'], client)
    assert result.exit_code == 1
    assert 'SUDO_USER is not set' in result.stderr


def test_connect_in_background(client, monkeypatch, tmp_path):
    monkeypatch.setattr('mtda.blockdev.resolve_user', lambda user: 1001)
    result = {'device': '/dev/nbd2',
              'partitions': [{'path': '/dev/nbd2p1', 'size': 256 * 1024**2,
                              'fstype': 'vfat', 'label': 'BOOT'}]}
    started = _fake_background_popen(monkeypatch, tmp_path, client, result)
    res = invoke(['storage', 'connect', '--user'], client)
    assert res.exit_code == 0
    entry = started[0]
    assert entry['spec']['task'] == 'storage.connect'
    assert entry['spec']['params'] == {
        'storage': 'storage', 'ro': False, 'user': ''}
    assert "storage 'storage' of agent connected to /dev/nbd2" in res.stdout
    assert '/dev/nbd2p1' in res.stdout


def test_background_worker_dispatch_and_error(monkeypatch):
    import io
    from mtda.cli import background
    calls = []

    def fake_mount(ctx, ready_fd=None, **params):
        calls.append((ctx.remote, ctx.config, ctx.key, params))
        background.report_ready(ready_fd, {'device': '/dev/nbd3',
                                           'mountpoints': []})
        return 0

    monkeypatch.setattr(storage_local, 'run_mount', fake_mount)
    r, w = os.pipe()
    stdin = io.StringIO(json.dumps({
        'task': 'storage.mount',
        'params': {'storage': 'data', 'ro': True},
        'remote': 'host:5556',
        'config': '/etc/mtda.ini',
        'key': 'secret',
        'ready_fd': w,
    }))
    assert background._run_worker(stdin=stdin) == 0
    with os.fdopen(r) as f:
        assert json.load(f) == {'device': '/dev/nbd3', 'mountpoints': []}
    assert calls == [('host:5556', '/etc/mtda.ini', 'secret',
                      {'storage': 'data', 'ro': True})]

    # unknown task reports its error on ready_fd
    r, w = os.pipe()
    stdin = io.StringIO(json.dumps({'task': 'no.such.task', 'ready_fd': w}))
    assert background._run_worker(stdin=stdin) == 1
    with os.fdopen(r) as f:
        assert 'error' in json.load(f)


def test_mount_remote_option_is_global(monkeypatch):
    """-r/--remote is the agent address."""
    import mtda.client
    remotes = []

    class Client(FakeClient):
        def __init__(self, remote=None, **kwargs):
            super().__init__(storage_mount=[])
            remotes.append(remote)

        def remote(self):
            return remotes[-1]

    monkeypatch.setattr(mtda.client, 'Client', Client)
    result = invoke(['-r', 'agent', 'storage', 'mount', '--on-agent', 'p1'])
    assert result.exit_code == 0, result.stderr
    assert remotes == ['agent']
