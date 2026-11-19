# ---------------------------------------------------------------------------
# Unit tests for the copies of files from/to the shared storages
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os
import stat

import pytest

import mtda.constants as CONSTS
from mtda.blockdev import Layout
from mtda.constants import LEASE
from mtda.storage import files

from conftest import FakeAttachment
from test_services import make_storage_server, run_with_timeout

OWNER = 'owner'
OTHER = 'other'


# -- files --------------------------------------------------------------------

@pytest.fixture
def root(tmp_path):
    """A file system: /etc/passwd, /etc/group, /boot/vmlinuz-6.1 and
    links to it."""
    root = tmp_path / 'root'
    (root / 'etc').mkdir(parents=True)
    (root / 'etc' / 'passwd').write_text('root:x:0:0::/root:/bin/sh\n'
                                         'alice:x:1234:1234::/:/bin/sh\n')
    (root / 'etc' / 'group').write_text('root:x:0:\nstaff:x:50:\n')
    (root / 'boot').mkdir()
    (root / 'boot' / 'vmlinuz-6.1').write_bytes(b'kernel')
    os.symlink('/boot/vmlinuz-6.1', root / 'boot' / 'vmlinuz')
    os.symlink('vmlinuz-6.1', root / 'boot' / 'relative')
    os.symlink('/../../..', root / 'escape')
    return root


@pytest.mark.parametrize('path,expected', [
    ('/boot/vmlinuz-6.1', 'boot/vmlinuz-6.1'),
    ('boot/vmlinuz', 'boot/vmlinuz-6.1'),
    ('/boot/relative', 'boot/vmlinuz-6.1'),
    ('/../../etc/passwd', 'etc/passwd'),
    ('/escape/etc/passwd', 'etc/passwd'),
    ('/boot/./../boot/new', 'boot/new'),
])
def test_resolve_within_root(root, path, expected):
    assert files.resolve(str(root), path) == str(root / expected)


def test_resolve_link_loop(root):
    os.symlink('loop', root / 'loop')
    with pytest.raises(OSError, match='too many levels'):
        files.resolve(str(root), '/loop')


def test_relative(root):
    assert files.relative(str(root), str(root / 'boot' / 'x')) == '/boot/x'
    assert files.relative(str(root), str(root / '.hidden')) == '/.hidden'
    assert files.relative(str(root), str(root)) == '/'


def test_ids_from_file_system(root):
    assert files.uid(str(root), 'alice') == 1234
    assert files.uid(str(root), '42') == 42
    assert files.gid(str(root), 'staff') == 50
    with pytest.raises(ValueError, match="unknown user 'bob'"):
        files.uid(str(root), 'bob')
    with pytest.raises(ValueError, match="unknown group 'wheel'"):
        files.gid(str(root), 'wheel')


def test_ids_from_host(tmp_path):
    assert files.uid(str(tmp_path), 'root') == 0
    assert files.gid(str(tmp_path), 'root') == 0


@pytest.mark.parametrize('perms,mode', [('0755', 0o755), ('644', 0o644),
                                        ('4755', 0o4755)])
def test_parse_perms(perms, mode):
    assert files.parse_perms(perms) == mode


@pytest.mark.parametrize('perms', ['abc', '0888', '77777', '-1'])
def test_invalid_perms(perms):
    with pytest.raises(ValueError, match='invalid permissions'):
        files.parse_perms(perms)


def test_destination(root):
    r = str(root)
    assert files.destination(r, '/boot/new') == str(root / 'boot' / 'new')
    assert files.destination(r, '/boot', 'x') == str(root / 'boot' / 'x')
    assert files.destination(r, '/boot/', 'x') == str(root / 'boot' / 'x')
    assert files.destination(r, '/', 'x') == str(root / 'x')
    # the target of links is written
    assert files.destination(r, '/boot/vmlinuz') == \
        str(root / 'boot' / 'vmlinuz-6.1')
    with pytest.raises(IsADirectoryError):
        files.destination(r, '/boot')
    with pytest.raises(FileNotFoundError, match='no such directory'):
        files.destination(r, '/missing/x')


def test_source(root):
    assert files.source(str(root), '/boot/vmlinuz') == \
        str(root / 'boot' / 'vmlinuz-6.1')
    with pytest.raises(IsADirectoryError):
        files.source(str(root), '/boot')
    with pytest.raises(FileNotFoundError):
        files.source(str(root), '/missing')


def test_write_new_file(root):
    dst = str(root / 'boot' / 'new')
    assert files.write(str(root), dst, iter([b'ab', b'c']), 3) == 3
    st = os.stat(dst)
    assert stat.S_IMODE(st.st_mode) == 0o644
    with open(dst, 'rb') as f:
        assert f.read() == b'abc'


def test_overwrite_keeps_mode(root):
    dst = root / 'boot' / 'vmlinuz-6.1'
    os.chmod(dst, 0o600)
    files.write(str(root), str(dst), [b'new'])
    assert dst.read_bytes() == b'new'
    assert stat.S_IMODE(os.stat(dst).st_mode) == 0o600


def test_write_attributes(root):
    dst = str(root / 'boot' / 'tool')
    uid, gid = os.getuid(), os.getgid()
    files.write(str(root), dst, [b'x'], owner=str(uid), group=str(gid),
                perms='0750')
    st = os.stat(dst)
    assert (st.st_uid, st.st_gid) == (uid, gid)
    assert stat.S_IMODE(st.st_mode) == 0o750


def test_incomplete_write_removes_new_file(root):
    dst = root / 'boot' / 'new'
    with pytest.raises(OSError, match='incomplete transfer'):
        files.write(str(root), str(dst), [b'ab'], 3)
    assert not dst.exists()
    assert sorted(os.listdir(root / 'boot')) == ['relative', 'vmlinuz',
                                                 'vmlinuz-6.1']


@pytest.mark.parametrize('size', [10, None])
def test_failed_overwrite_keeps_file(root, size):
    dst = root / 'boot' / 'vmlinuz-6.1'

    def chunks():
        yield b'new'
        if size is None:
            raise ConnectionError('cancelled')

    with pytest.raises(OSError):
        files.write(str(root), str(dst), chunks(), size)
    assert dst.read_bytes() == b'kernel'
    assert sorted(os.listdir(root / 'boot')) == ['relative', 'vmlinuz',
                                                 'vmlinuz-6.1']


def test_overwrite_replaces_file(root):
    dst = root / 'boot' / 'vmlinuz-6.1'
    before = os.stat(dst).st_ino
    with open(dst, 'rb') as reader:
        files.write(str(root), str(dst), [b'new'])
        # readers of the previous file are not affected
        assert reader.read() == b'kernel'
    assert dst.read_bytes() == b'new'
    assert os.stat(dst).st_ino != before
    assert sorted(os.listdir(root / 'boot')) == ['relative', 'vmlinuz',
                                                 'vmlinuz-6.1']


def test_unsupported_inherited_attributes_ignored(root, monkeypatch):
    """File systems such as vfat may refuse modes, only requested ones are
    errors."""
    def fchmod(fd, mode):
        raise PermissionError('not supported')

    monkeypatch.setattr(files.os, 'fchmod', fchmod)
    dst = root / 'boot' / 'new'
    files.write(str(root), str(dst), [b'x'])
    assert dst.read_bytes() == b'x'
    with pytest.raises(PermissionError):
        files.write(str(root), str(dst), [b'y'], perms='0640')
    assert dst.read_bytes() == b'x'


def test_invalid_attributes_checked_first(root):
    dst = root / 'boot' / 'new'
    with pytest.raises(ValueError):
        files.write(str(root), str(dst), [b'x'], owner='bob')
    assert not dst.exists()


# -- copies of the storage service ------------------------------------------

@pytest.fixture
def server(make_server, fake_nbd):
    """A started server with fake power and two storages (the target is
    off)."""
    s = make_storage_server(make_server, names=('primary', 'data'))
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def fs(tmp_path, storage, part):
    """Directory holding the files of the part partition of storage."""
    return tmp_path / 'fs' / f'fake-{storage}{part}'


def test_copy_to(server, fake_nbd, tmp_path):
    s = server
    path, size = s.storage_copy_to('p1', '/kernel', iter([b'abc']), 3,
                                   session=OWNER)
    assert (path, size) == ('/kernel', 3)
    assert (fs(tmp_path, 'primary', 'p1') / 'kernel').read_bytes() == b'abc'
    # attached to the host, released once copied
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    assert s.storage_service.lease is None
    assert fake_nbd == []
    assert FakeAttachment.detached == FakeAttachment.attached


def test_copy_to_directory(server, tmp_path):
    s = server
    fs(tmp_path, 'primary', 'p2').joinpath('boot').mkdir(parents=True)
    path, _ = s.storage_copy_to('p2', '/boot', iter([b'x']), 1,
                                src_name='vmlinuz', session=OWNER)
    assert path == '/boot/vmlinuz'


def test_copy_to_unpartitioned(server, tmp_path):
    s = server
    with pytest.raises(RuntimeError, match='select a partition'):
        s.storage_copy_to(None, '/x', iter([b'x']), session=OWNER)
    assert s.storage_service.lease is None
    FakeAttachment.LAYOUT = Layout(100, None, 'ext4')
    assert s.storage_copy_to(None, '/x', iter([b'x']), session=OWNER) == \
        ('/x', 1)
    assert (fs(tmp_path, 'primary', '') / 'x').read_bytes() == b'x'


def test_copy_from(server, tmp_path):
    s = server
    fs(tmp_path, 'data', 'p2').mkdir(parents=True)
    (fs(tmp_path, 'data', 'p2') / 'fstab').write_bytes(b'0123456789')
    with s.storage_copy_from('p2', 'fstab', session=OWNER,
                             name='data') as source:
        assert source.size == 10
        assert s.storage_services['data'].lease.kind == LEASE.COPY
        assert b''.join(source) == b'0123456789'
    assert s.storage_services['data'].lease is None
    # read-only device when its file systems may be mounted from it
    assert [a.readonly for a in FakeAttachment.attached] == [True]


def test_copy_from_needing_recovery(server, tmp_path, monkeypatch):
    """File systems needing recovery cannot be mounted (even read-only)
    from a read-only device: they are mounted read-only from a writable
    one."""
    import mtda.blockdev
    s = server
    fs(tmp_path, 'data', 'p2').mkdir(parents=True)
    (fs(tmp_path, 'data', 'p2') / 'fstab').write_bytes(b'data')
    mount = mtda.blockdev.mount
    mounts = []

    def recovering_mount(device, mountpoint, readonly=False):
        attachment = FakeAttachment.attached[-1]
        mounts.append((attachment.readonly, readonly))
        if attachment.readonly:
            raise RuntimeError('cannot mount, write-protected')
        return mount(device, mountpoint, readonly)

    monkeypatch.setattr(mtda.blockdev, 'mount', recovering_mount)
    with s.storage_copy_from('p2', 'fstab', session=OWNER,
                             name='data') as source:
        assert b''.join(source) == b'data'
    assert mounts == [(True, True), (False, True)]
    assert len(FakeAttachment.detached) == 2
    assert s.storage_services['data'].lease is None


def test_copy_from_missing_file(server):
    s = server
    with pytest.raises(FileNotFoundError):
        s.storage_copy_from('p1', '/missing', session=OWNER)
    assert s.storage_service.lease is None


def test_copy_between_partitions(server, tmp_path):
    s = server
    fs(tmp_path, 'primary', 'p1').mkdir(parents=True)
    (fs(tmp_path, 'primary', 'p1') / 'a').write_bytes(b'data')
    assert s.storage_copy('p1', '/a', 'p2', '/b', perms='0600',
                          session=OWNER) == ('/b', 4)
    b = fs(tmp_path, 'primary', 'p2') / 'b'
    assert b.read_bytes() == b'data'
    assert stat.S_IMODE(os.stat(b).st_mode) == 0o600
    assert len(FakeAttachment.attached) == 1
    assert s.storage_service.lease is None


def test_copy_to_same_file(server, tmp_path):
    s = server
    fs(tmp_path, 'primary', 'p1').mkdir(parents=True)
    (fs(tmp_path, 'primary', 'p1') / 'a').write_bytes(b'data')
    with pytest.raises(ValueError, match='same file'):
        s.storage_copy('p1', '/a', 'p1', '/', session=OWNER)
    assert (fs(tmp_path, 'primary', 'p1') / 'a').read_bytes() == b'data'


def test_copy_between_storages(server, tmp_path):
    s = server
    fs(tmp_path, 'data', 'p1').mkdir(parents=True)
    (fs(tmp_path, 'data', 'p1') / 'a').write_bytes(b'data')
    assert s.storage_copy('p1', '/a', 'p2', '/', src_name='data',
                          session=OWNER) == ('/a', 4)
    assert (fs(tmp_path, 'primary', 'p2') / 'a').read_bytes() == b'data'
    assert s.storage_services['data'].lease is None
    assert s.storage_service.lease is None


def test_copy_refused_while_leased(server):
    s = server
    s.storage_mount('p1', session=OTHER)
    with pytest.raises(RuntimeError, match=f'mounted by {OTHER}'):
        s.storage_copy_to('p1', '/x', iter([b'x']), session=OWNER)


def test_copy_uses_own_mount(server, tmp_path):
    s = server
    s.storage_mount('p1', session=OWNER)
    assert s.storage_copy_to('p2', '/x', iter([b'x']), session=OWNER) == \
        ('/x', 1)
    # the partition stays mounted with the storage
    lease = s.storage_service.lease
    assert lease.kind == LEASE.MOUNT
    assert sorted(lease.mounts.points) == [1, 2]


def test_copy_to_read_only_mount(server):
    s = server
    s.storage_mount('p1', readonly=True, session=OWNER)
    with pytest.raises(RuntimeError, match='read-only'):
        s.storage_copy_to('p1', '/x', iter([b'x']), session=OWNER)


def test_copy_refused_when_target_on(server):
    s = server
    assert s.target_on() is True
    with pytest.raises(RuntimeError, match='target is on'):
        s.storage_copy_to('p1', '/x', iter([b'x']), session=OWNER)


# -- servicer -----------------------------------------------------------------

def test_servicer_copy_to(server, tmp_path):
    from test_consoles import FakeContext
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    chunks = [mtda_pb2.StorageCopyChunk(
                  file=mtda_pb2.StorageFile(name='data', part='p1',
                                            path='/'),
                  src_name='x', size=3, has_size=True, perms='0700'),
              mtda_pb2.StorageCopyChunk(data=b'ab'),
              mtda_pb2.StorageCopyChunk(data=b'c')]
    r = MtdaServicer(server).StorageCopyTo(iter(chunks), FakeContext())
    assert (r.path, r.size) == ('/x', 3)
    x = fs(tmp_path, 'data', 'p1') / 'x'
    assert x.read_bytes() == b'abc'
    assert stat.S_IMODE(os.stat(x).st_mode) == 0o700


def test_servicer_copy_from(server, tmp_path):
    from test_consoles import FakeContext
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    fs(tmp_path, 'primary', 'p2').mkdir(parents=True)
    (fs(tmp_path, 'primary', 'p2') / 'f').write_bytes(b'xyz')
    chunks = list(MtdaServicer(server).StorageCopyFrom(
        mtda_pb2.StorageFile(part='p2', path='/f'), FakeContext()))
    assert (chunks[0].has_size, chunks[0].size) == (True, 3)
    assert b''.join(c.data for c in chunks[1:]) == b'xyz'
    assert server.storage_service.lease is None


def test_servicer_copy(server, tmp_path):
    from test_consoles import FakeContext
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    fs(tmp_path, 'data', 'p2').mkdir(parents=True)
    (fs(tmp_path, 'data', 'p2') / 'f').write_bytes(b'xyz')
    r = MtdaServicer(server).StorageCopy(mtda_pb2.StorageCopyRequest(
        src=mtda_pb2.StorageFile(name='data', part='p2', path='/f'),
        dst=mtda_pb2.StorageFile(part='p1', path='/g')), FakeContext())
    assert (r.path, r.size) == ('/g', 3)
    assert (fs(tmp_path, 'primary', 'p1') / 'g').read_bytes() == b'xyz'


# -- client -------------------------------------------------------------------

class FakeImpl:
    def __init__(self, data=b''):
        self.calls = []
        self.data = data

    def storage_list(self, **kwargs):
        return [('primary', 'fake', True), ('data', 'fake', False)]

    def storage_copy_to(self, part, path, chunks, size=None, src_name=None,
                        owner=None, group=None, perms=None, name=None,
                        **kwargs):
        data = b''.join(chunks)
        self.calls.append(('to', name, part, path, data, size, src_name,
                           owner, group, perms))
        return path.rstrip('/') + '/' + src_name if path.endswith('/') \
            else path, len(data)

    def storage_copy_from(self, part, path, name=None, **kwargs):
        self.calls.append(('from', name, part, path))
        return len(self.data), iter([self.data])

    def storage_copy(self, src_part, src_path, dst_part, dst_path,
                     src_name=None, owner=None, group=None, perms=None,
                     name=None, **kwargs):
        self.calls.append(('copy', src_name, src_part, src_path, name,
                           dst_part, dst_path))
        return dst_path, 4

    def close(self):
        pass


@pytest.fixture
def client(write_config):
    from mtda.client import Client
    c = Client('192.0.2.1', session=OWNER, config_files=write_config(''))
    c._impl = FakeImpl()
    yield c


def test_client_upload(client, tmp_path):
    from mtda.client import StoragePath
    src = tmp_path / 'vmlinuz'
    src.write_bytes(b'kernel')
    copy, size = client.storage_copy(str(src), ':p1:/boot/', perms='0644')
    assert copy == StoragePath('primary', 'p1', '/boot/vmlinuz')
    assert size == 6
    assert client._impl.calls == [('to', 'primary', 'p1', '/boot/', b'kernel',
                                   6, 'vmlinuz', None, None, '0644')]


def test_client_upload_directory(client, tmp_path):
    with pytest.raises(IsADirectoryError):
        client.storage_copy(str(tmp_path), 'data:p1:/x')


def test_client_download(client, tmp_path):
    client._impl.data = b'fstab'
    dst = tmp_path / 'out'
    dst.mkdir()
    copy, size = client.storage_copy('data:p2:/etc/fstab', str(dst))
    assert (copy, size) == (str(dst / 'fstab'), 5)
    assert (dst / 'fstab').read_bytes() == b'fstab'
    assert client._impl.calls == [('from', 'data', 'p2', '/etc/fstab')]


def test_client_download_incomplete(client, tmp_path):
    client._impl.storage_copy_from = lambda *a, **kw: (10, iter([b'x']))
    dst = tmp_path / 'out' / 'f'
    dst.parent.mkdir()
    dst.write_bytes(b'previous')
    with pytest.raises(IOError, match='incomplete'):
        client.storage_copy(':/f', str(dst))
    # the previous file is kept
    assert dst.read_bytes() == b'previous'
    assert os.listdir(dst.parent) == ['f']


def test_client_download_attributes(client, tmp_path):
    with pytest.raises(RuntimeError, match='only apply to copies to'):
        client.storage_copy(':/f', str(tmp_path / 'f'), owner='root')


def test_client_remote_copy(client):
    from mtda.client import StoragePath
    copy, size = client.storage_copy('data:p1:/a', ':p2:/b', name='data')
    # an empty storage name selects the storage given with name
    assert client._impl.calls == [('copy', 'data', 'p1', '/a', 'data', 'p2',
                                   '/b')]
    assert copy == StoragePath('data', 'p2', '/b')


def test_client_local_copy(client, tmp_path):
    with pytest.raises(RuntimeError, match='shall be a file of a storage'):
        client.storage_copy(str(tmp_path / 'a'), './b:c')


def test_cli_copy(tmp_path, capsys):
    from test_cli_storage import FakeClient, args
    import importlib.util
    from importlib.machinery import SourceFileLoader
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..',
                                        '..'))
    loader = SourceFileLoader('mtda_cli', os.path.join(root, 'mtda-cli'))
    spec = importlib.util.spec_from_loader('mtda_cli', loader)
    mtda_cli = importlib.util.module_from_spec(spec)
    loader.exec_module(mtda_cli)
    app = mtda_cli.Application()
    app.agent = FakeClient(storage_copy=(':p1:/x', 2048))
    assert app.storage_cmd(args(subcommand='copy', source='x',
                                destination=':p1:/', owner='root',
                                group=None, perms=None)) == 0
    assert app.agent.calls == [('storage_copy', ('x', ':p1:/'),
                                {'owner': 'root', 'group': None,
                                 'perms': None, 'name': None})]
    assert capsys.readouterr().out == 'x -> :p1:/x (2 KiB)\n'
    app.agent = FakeClient(storage_copy=FileNotFoundError('x: missing'))
    assert app.storage_cmd(args(subcommand='copy', source='x',
                                destination=':p1:/', owner=None,
                                group=None, perms=None)) == 1
    assert 'x: missing' in capsys.readouterr().err


def test_copy_over_grpc(server, write_config, tmp_path):
    import concurrent.futures
    import grpc
    from mtda.client import Client, StoragePath
    from mtda.grpc import mtda_pb2_grpc
    from mtda.grpc.servicer import MtdaServicer
    grpc_server = grpc.server(concurrent.futures.ThreadPoolExecutor(
        max_workers=4))
    mtda_pb2_grpc.add_MtdaServiceServicer_to_server(MtdaServicer(server),
                                                    grpc_server)
    port = grpc_server.add_insecure_port('127.0.0.1:0')
    grpc_server.start()
    client = Client(f'127.0.0.1:{port}', session=OWNER,
                    config_files=write_config(''))
    try:
        src = tmp_path / 'big'
        data = os.urandom(3 * 1024 * 1024 + 7)
        src.write_bytes(data)
        assert client.storage_copy(str(src), ':p1:/') == \
            (StoragePath('primary', 'p1', '/big'), len(data))
        assert client.storage_copy(':p1:/big', 'data:p2:/copy') == \
            (StoragePath('data', 'p2', '/copy'), len(data))
        out = tmp_path / 'out'
        assert client.storage_copy('data:p2:/copy', str(out)) == \
            (str(out), len(data))
        assert out.read_bytes() == data
        with pytest.raises(grpc.RpcError, match='no such file'):
            client.storage_copy(':p1:/missing', str(out))
    finally:
        client.stop()
        grpc_server.stop(grace=1)
    assert server.storage_service.lease is None
    assert server.storage_services['data'].lease is None
