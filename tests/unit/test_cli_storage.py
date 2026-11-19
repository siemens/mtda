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

import importlib.util
import json
import os
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


@pytest.fixture(scope='module')
def mtda_cli():
    loader = SourceFileLoader('mtda_cli', os.path.join(ROOT, 'mtda-cli'))
    spec = importlib.util.spec_from_loader('mtda_cli', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakeClient:
    """Records the calls made by the commands."""

    def __init__(self, **results):
        self.calls = []
        self.results = results

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)

        def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            result = self.results.get(name)
            if callable(result):
                result = result(*args, **kwargs)
            elif isinstance(result, Exception):
                raise result
            return result
        return call


@pytest.fixture
def app(mtda_cli):
    app = mtda_cli.Application()
    app.agent = FakeClient()
    app.remote = 'agent'
    return app


def args(**kwargs):
    kwargs.setdefault('name', None)
    return SimpleNamespace(**kwargs)


def test_storage_info(app, capsys):
    app.agent.results['storage_layout'] = {
        'format': 'qcow2', 'size': 8 * 1024**3, 'table': 'gpt',
        'fstype': None, 'label': None, 'partitions': [
            {'number': 1, 'size': 256 * 1024**2, 'fstype': 'vfat',
             'label': 'BOOT'},
            {'number': 2, 'size': 1024**2, 'fstype': None, 'label': None}]}
    assert app.storage_info(args(name='data')) == 0
    assert app.agent.calls == [('storage_layout', (), {'name': 'data'})]
    out = capsys.readouterr().out.splitlines()
    assert out[0] == 'Format     : qcow2'
    assert out[1] == 'Size       : 8.00 GiB'
    assert out[2] == 'Partitions : gpt'
    assert out[3].split() == ['p1', '256', 'MiB', 'vfat', 'BOOT']
    assert out[4].split() == ['p2', '1', 'MiB', '-']


def test_storage_info_unpartitioned(app, capsys):
    app.agent.results['storage_layout'] = {
        'format': 'raw', 'size': 1024**2, 'table': None, 'fstype': 'ext4',
        'label': 'data', 'partitions': []}
    assert app.storage_info(args()) == 0
    assert 'File system: ext4 (data)' in capsys.readouterr().out


def test_storage_info_error(app, capsys):
    app.agent.results['storage_layout'] = RuntimeError('not attached')
    assert app.storage_cmd(args(subcommand='info')) == 1
    assert 'not attached' in capsys.readouterr().err


def test_storage_list(app, capsys):
    app.agent.results['storage_list'] = [
        ('primary', 'qemu', True),
        ('data', 'qemu', False),
        ('backup', 'qemu', False),
    ]

    def fake_status(*args, **kwargs):
        name = kwargs.get('name')
        if name in ('primary', 'backup'):
            return ('HOST', False, 0)
        return ('TARGET', False, 0)

    def fake_layout(*args, **kwargs):
        name = kwargs.get('name')
        if name == 'primary':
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

    app.agent.results['storage_status'] = fake_status
    app.agent.results['storage_layout'] = fake_layout

    assert app.storage_cmd(args(subcommand='list')) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ['NAME', 'DRIVER', 'ATTACHED', 'SIZE',
                                'PARTITIONS']
    assert lines[1].split() == ['*', 'primary', 'qemu', 'host', '8.00', 'GiB',
                                '2', '(p1:', '256', 'MiB,', 'p2:', '1', 'MiB)']
    assert lines[2].split() == ['data', 'qemu', 'target', '-', '-']
    assert lines[3].split() == ['backup', 'qemu', 'host', '1.00', 'GiB',
                                'none', '(ext4)']


def test_storage_list_empty(app, capsys):
    app.agent.results['storage_list'] = []
    assert app.storage_cmd(args(subcommand='list')) == 0
    assert capsys.readouterr().out == ''


@pytest.mark.parametrize('part,mountpoint,expected', [
    (None, None, (None, None)),
    ('p1', None, ('p1', None)),
    ('2', None, ('2', None)),
    ('disk', None, ('disk', None)),
    ('/mnt/x', None, (None, '/mnt/x')),
    ('p1', '/mnt/x', ('p1', '/mnt/x')),
])
def test_mount_targets(app, part, mountpoint, expected):
    assert app._mount_targets(part, mountpoint) == expected


def test_mount_targets_relative(app, tmp_path):
    assert app._mount_targets('mnt', None) == (None, str(tmp_path / 'mnt'))


def test_mount_targets_invalid_partition(app):
    with pytest.raises(RuntimeError, match="invalid partition 'x'"):
        app._mount_targets('x', '/mnt')


def mount_args(**kwargs):
    defaults = dict(subcommand='mount', remote_mount=False, foreground=False,
                    ro=False, ready_fd=None, part=None, mountpoint=None)
    if 'remote' in kwargs and 'remote_mount' not in kwargs:
        kwargs['remote_mount'] = kwargs.pop('remote')
    defaults.update(kwargs)
    return args(**defaults)


def test_mount_remote(app, capsys):
    app.agent.results['storage_mount'] = ['/media/mtda/storage/p1']
    assert app.storage_cmd(mount_args(remote=True, part='p1', ro=True,
                                      name='data')) == 0
    assert app.agent.calls == [('storage_mount', ('p1',),
                                {'readonly': True, 'name': 'data'})]
    assert capsys.readouterr().out == '/media/mtda/storage/p1\n'


@pytest.mark.parametrize('kwargs,error', [
    ({'mountpoint': '/mnt'}, 'mount point'),
    ({'foreground': True}, '--foreground'),
])
def test_mount_remote_invalid(app, capsys, kwargs, error):
    assert app.storage_cmd(mount_args(remote=True, **kwargs)) == 1
    assert error in capsys.readouterr().err
    assert app.agent.calls == []


def test_mount_local_requirements(app, capsys, monkeypatch):
    from mtda.tunnel import LocalMount

    def check():
        raise RuntimeError('local mounts require root privileges')

    monkeypatch.setattr(LocalMount, 'check_requirements', check)
    assert app.storage_cmd(mount_args()) == 1
    assert 'root privileges' in capsys.readouterr().err


def test_mount_local_foreground(app, mtda_cli, capsys, monkeypatch):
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

    monkeypatch.setattr('mtda.tunnel.LocalMount', Mount)
    monkeypatch.setattr(app, '_mount_in_background',
                        lambda storage: pytest.fail('background'))
    app.agent.results['storage_name'] = 'storage'
    signals = []
    monkeypatch.setattr(mtda_cli.signal, 'signal',
                        lambda signum, handler: signals.append(signum))
    assert app.storage_cmd(mount_args(foreground=True, part='p1')) == 0
    assert created == [('agent', 'storage', 'p1', None, False)]
    out = capsys.readouterr().out
    assert "storage 'storage' of agent attached to /dev/nbd1" in out
    assert 'mounted on /media/mtda/agent/storage/p1' in out
    assert "storage 'storage' unmounted (signal 2)" in out
    assert signals


def test_mount_local_background(app, capsys, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'check_requirements', lambda: None)
    app.agent.results['storage_name'] = 'data'
    started = []
    monkeypatch.setattr(app, '_mount_in_background',
                        lambda storage: started.append(storage) or 0)
    assert app.storage_cmd(mount_args(name='data')) == 0
    assert started == ['data']


def test_umount_remote(app, capsys, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'load', lambda agent, storage: None)
    app.agent.results.update(storage_name='storage', storage_release=True)
    assert app.storage_cmd(args(subcommand='umount', force=False)) == 0
    assert app.agent.calls[-1] == ('storage_release', (),
                                   {'force': False, 'name': 'storage'})


def test_umount_not_mounted(app, capsys, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'load', lambda agent, storage: None)
    app.agent.results.update(storage_name='storage', storage_release=False)
    assert app.storage_cmd(args(subcommand='umount', force=False)) == 1
    assert "storage 'storage' is not mounted" in capsys.readouterr().err


@pytest.mark.parametrize('force', [False, True])
def test_umount_local(app, monkeypatch, force):
    from mtda.tunnel import LocalMount
    unmounted = []
    monkeypatch.setattr(LocalMount, 'load', lambda agent, storage: {})
    monkeypatch.setattr(LocalMount, 'unmount',
                        lambda agent, storage, force: unmounted.append(
                            (agent, storage, force)) or True)
    app.agent.results.update(storage_name='storage', storage_release=False)
    assert app.storage_cmd(args(subcommand='umount', force=force)) == 0
    assert unmounted == [('agent', 'storage', force)]
    # the agent is only asked to release the storage when forced
    released = [c for c in app.agent.calls if c[0] == 'storage_release']
    assert released == ([('storage_release', (),
                          {'force': True, 'name': 'storage'})]
                        if force else [])


@pytest.mark.parametrize('result,status', [
    ({'device': '/dev/nbd2', 'mountpoints': ['/m/p1']}, 0),
    ({'error': 'no free NBD device'}, 1),
    (None, 1),
])
def test_mount_in_background(app, mtda_cli, capsys, monkeypatch, tmp_path,
                             result, status):
    import mtda.tunnel
    monkeypatch.setattr(mtda.tunnel, 'RUN_DIR', str(tmp_path / 'run'))
    monkeypatch.setattr(mtda_cli.sys, 'argv',
                        ['mtda-cli', '-r', 'agent', 'storage', 'mount'])
    app.agent.results['session'] = 'alice@laptop'
    started = []

    class Popen:
        def __init__(self, cmd, env=None, pass_fds=(), **kwargs):
            started.append((cmd, env, kwargs))
            fd = int(cmd[cmd.index('--ready-fd') + 1])
            assert pass_fds == (fd,)
            if result is not None:
                os.write(fd, json.dumps(result).encode())

        def kill(self):
            pass

    monkeypatch.setattr(mtda_cli.subprocess, 'Popen', Popen)
    assert app._mount_in_background('storage') == status
    cmd, env, kwargs = started[0]
    assert cmd[2:7] == ['-r', 'agent', 'storage', 'mount', '--foreground']
    assert env['MTDA_SESSION'] == 'alice@laptop'
    assert kwargs['start_new_session'] is True
    out, err = capsys.readouterr()
    if status == 0:
        assert 'attached to /dev/nbd2' in out
        assert 'mounted on /m/p1' in out
    elif result is None:
        assert 'the mount failed (see' in err
    else:
        assert 'no free NBD device' in err


@pytest.mark.parametrize('message,hint', [
    ("shared storage in use (mounted by me@host)",
     "('mtda-cli storage umount')"),
    ("shared storage 'data' in use (exported to me@host)",
     "('mtda-cli storage -n data umount')"),
    ("shared storage in use (mounted by bob)", None),
    ("shared storage in use (written by me@host)", None),
    ("shared storage in use (mounted by me@host), run 'storage umount' "
     "first", None),
])
def test_refusal_hints_umount(app, capsys, message, hint):
    app.agent.results['session'] = 'me@host'
    app.agent.results['target_on'] = RuntimeError(message)
    assert app.target_cmd(args(subcommand='on')) == 1
    err = capsys.readouterr().err.splitlines()
    assert err[0] == message
    if hint is None:
        assert len(err) == 1
    else:
        assert err[1].endswith(hint)
        assert 'mounted by this session' in err[1]


def test_storage_mount_cli_args(mtda_cli, monkeypatch):
    """Ensure that 'storage mount --remote/--local' does not overwrite global -r/--remote."""
    created_clients = []
    client_remotes = []
    orig_client = mtda_cli.Client

    def fake_client(remote=None, **kwargs):
        client_remotes.append(remote)
        c = orig_client(remote, **kwargs)
        created_clients.append(c)
        return c

    monkeypatch.setattr(mtda_cli, 'Client', fake_client)

    app = mtda_cli.Application()
    captured_args = []
    monkeypatch.setattr(app, 'storage_mount', lambda a: captured_args.append(a) or 0)

    # 1. With top-level -r agent and subcommand --remote
    monkeypatch.setattr(mtda_cli.sys, 'argv',
                        ['mtda-cli', '-r', 'agent', 'storage', 'mount', '--remote', 'p1'])
    try:
        with pytest.raises(SystemExit) as exc:
            app.main()
        assert exc.value.code == 0
        assert client_remotes[-1] == 'agent'
        assert captured_args[-1].remote_mount is True
        assert captured_args[-1].part == 'p1'

        # 2. With top-level -r agent and default (local mount)
        app2 = mtda_cli.Application()
        monkeypatch.setattr(app2, 'storage_mount', lambda a: captured_args.append(a) or 0)
        monkeypatch.setattr(mtda_cli.sys, 'argv',
                            ['mtda-cli', '-r', 'agent', 'storage', 'mount', 'p1', '/mnt'])
        with pytest.raises(SystemExit) as exc:
            app2.main()
        assert exc.value.code == 0
        assert client_remotes[-1] == 'agent'
        assert captured_args[-1].remote_mount is False

        # 3. Without top-level -r, with subcommand --remote
        app3 = mtda_cli.Application()
        monkeypatch.setattr(app3, 'storage_mount', lambda a: captured_args.append(a) or 0)
        monkeypatch.setattr(mtda_cli.sys, 'argv',
                            ['mtda-cli', 'storage', 'mount', '--remote', 'p1'])
        with pytest.raises(SystemExit) as exc:
            app3.main()
        assert exc.value.code == 0
        assert client_remotes[-1] is None
        assert captured_args[-1].remote_mount is True
    finally:
        for c in created_clients:
            c.stop()


def connect_args(**kwargs):
    defaults = dict(subcommand='connect', foreground=False, ro=False,
                    user=None, ready_fd=None)
    defaults.update(kwargs)
    return args(**defaults)


def test_connect_foreground(app, mtda_cli, capsys, monkeypatch):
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

    monkeypatch.setattr('mtda.tunnel.LocalMount', Mount)
    monkeypatch.setattr('mtda.blockdev.resolve_user', lambda user: 1001)
    monkeypatch.setattr(app, '_mount_in_background',
                        lambda storage: pytest.fail('background'))
    app.agent.results['storage_name'] = 'storage'
    signals = []
    monkeypatch.setattr(mtda_cli.signal, 'signal',
                        lambda signum, handler: signals.append(signum))
    assert app.storage_cmd(
        connect_args(foreground=True, ro=True, user='alice')) == 0
    assert created == [('agent', 'storage', True, False, 'alice')]
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "storage 'storage' of agent connected to /dev/nbd1"
    assert out[1].split() == ['/dev/nbd1p1', '256', 'MiB', 'vfat', 'BOOT']
    assert out[2].split() == ['/dev/nbd1p2', '512', 'MiB', 'ext4', 'root']
    assert out[3] == 'press Ctrl-C to disconnect'
    assert out[4] == "storage 'storage' disconnected (signal 2)"
    assert signals


def test_connect_user_validation_before_background(app, capsys, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'check_requirements', lambda: None)
    monkeypatch.delenv('SUDO_USER', raising=False)
    monkeypatch.setattr(app, '_mount_in_background',
                        lambda storage: pytest.fail('background'))
    assert app.storage_cmd(connect_args(user='')) == 1
    assert 'SUDO_USER is not set' in capsys.readouterr().err


def test_connect_in_background(app, mtda_cli, capsys, monkeypatch, tmp_path):
    import mtda.tunnel
    monkeypatch.setattr(mtda.tunnel, 'RUN_DIR', str(tmp_path / 'run'))
    monkeypatch.setattr(mtda_cli.sys, 'argv',
                        ['mtda-cli', '-r', 'agent', 'storage', 'connect',
                         '--user'])
    app.agent.results['session'] = 'alice@laptop'
    started = []
    result = {'device': '/dev/nbd2',
              'partitions': [{'path': '/dev/nbd2p1', 'size': 256 * 1024**2,
                              'fstype': 'vfat', 'label': 'BOOT'}]}

    class Popen:
        def __init__(self, cmd, env=None, pass_fds=(), **kwargs):
            started.append((cmd, env, kwargs))
            fd = int(cmd[cmd.index('--ready-fd') + 1])
            os.write(fd, json.dumps(result).encode())

        def kill(self):
            pass

    monkeypatch.setattr(mtda_cli.subprocess, 'Popen', Popen)
    assert app._mount_in_background('storage') == 0
    cmd, env, kwargs = started[0]
    assert cmd[2:8] == ['-r', 'agent', 'storage', 'connect', '--user',
                        '--foreground']
    out = capsys.readouterr().out
    assert "storage 'storage' of agent connected to /dev/nbd2" in out
    assert '/dev/nbd2p1' in out


def test_disconnect_not_connected(app, capsys, monkeypatch):
    from mtda.tunnel import LocalMount
    monkeypatch.setattr(LocalMount, 'load', lambda agent, storage: None)
    app.agent.results.update(storage_name='storage', storage_release=False)
    assert app.storage_cmd(args(subcommand='disconnect', force=False)) == 1
    assert "storage 'storage' is not connected" in capsys.readouterr().err


def test_storage_connect_cli_args(mtda_cli, monkeypatch):
    created_clients = []
    orig_client = mtda_cli.Client

    def fake_client(remote=None, **kwargs):
        c = orig_client(remote, **kwargs)
        created_clients.append(c)
        return c

    monkeypatch.setattr(mtda_cli, 'Client', fake_client)

    captured = []
    try:
        for argv, expected in [
            (['mtda-cli', 'storage', 'connect'], (None, False, False)),
            (['mtda-cli', 'storage', 'connect', '--user', '--ro',
              '--foreground'], ('', True, True)),
            (['mtda-cli', 'storage', 'connect', '--user', 'alice'],
             ('alice', False, False)),
        ]:
            app = mtda_cli.Application()
            monkeypatch.setattr(app, 'storage_connect',
                                lambda a: captured.append(a) or 0)
            monkeypatch.setattr(mtda_cli.sys, 'argv', argv)
            with pytest.raises(SystemExit) as exc:
                app.main()
            assert exc.value.code == 0
            a = captured[-1]
            assert (a.user, a.ro, a.foreground) == expected
    finally:
        for c in created_clients:
            c.stop()
