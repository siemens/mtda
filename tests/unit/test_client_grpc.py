# ---------------------------------------------------------------------------
# Unit tests for the client gRPC adapter
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import json
import threading
import time

import pytest

from mtda.client import Client, _GrpcImpl
from mtda.grpc import mtda_pb2
import mtda.constants as CONSTS

SESSION = 'default-session'
TIMEOUT = 7


class FakeStub:
    """Records every RPC made through it."""

    RESPONSES = {
        'AgentVersion': mtda_pb2.AgentVersionResponse(version='1.0'),
        'ConsoleClear': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'ConsoleDump': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'ConsoleFlush': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'ConsoleHead': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'ConsoleLines': mtda_pb2.ConsoleLinesResponse(lines=3),
        'ConsoleList': mtda_pb2.ConsoleListResponse(consoles=[
            mtda_pb2.ConsoleInfo(name='console', driver='serial',
                                 default=True),
            mtda_pb2.ConsoleInfo(name='debug', driver='qemu')]),
        'ConsolePrint': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'ConsolePrompt': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'ConsoleRun': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'ConsoleSend': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'ConsoleTail': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'EnvGet': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'EnvSet': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'KeyboardPress': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'KeyboardWrite': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'MouseMove': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'StorageBmapDict': mtda_pb2.BoolResponse(value=True),
        'StorageClose': mtda_pb2.BoolResponse(value=True),
        'StorageCommit': mtda_pb2.BoolResponse(value=True),
        'StorageCompression': mtda_pb2.StringResponse(
            has_value=True, value='ok'),
        'StorageCopy': mtda_pb2.StorageCopyResponse(path='/b', size=3),
        'StorageCopyTo': mtda_pb2.StorageCopyResponse(path='/b/x', size=3),
        'StorageFlush': mtda_pb2.BoolResponse(value=True),
        'StorageLayout': mtda_pb2.StorageLayoutResponse(
            format='qcow2', size=100, table='gpt', partitions=[
                mtda_pb2.StoragePartition(number=1, size=10, fstype='vfat',
                                          label='BOOT'),
                mtda_pb2.StoragePartition(number=2, size=90)]),
        'StorageList': mtda_pb2.StorageListResponse(storages=[
            mtda_pb2.StorageInfo(name='storage', driver='qemu',
                                 default=True, follow=True),
            mtda_pb2.StorageInfo(name='data', driver='usbf', cow=True,
                                 hotplug=True)]),
        'StorageMount': mtda_pb2.StorageMountResponse(
            mountpoints=['/media/mtda/storage/p1']),
        'StorageOpen': mtda_pb2.StorageOpenResponse(),
        'StorageUnmount': mtda_pb2.BoolResponse(value=True),
        'StorageRollback': mtda_pb2.BoolResponse(value=True),
        'StorageStatus': mtda_pb2.StorageStatusResponse(
            status='HOST', writing=True, written=12),
        'StorageSwap': mtda_pb2.StorageToggleResponse(status='HOST'),
        'StorageToHost': mtda_pb2.BoolResponse(value=True),
        'StorageToTarget': mtda_pb2.BoolResponse(value=True),
        'StorageToggle': mtda_pb2.StorageToggleResponse(status='HOST'),
        'PowerList': mtda_pb2.PowerListResponse(switches=[
            mtda_pb2.PowerInfo(name='psu', driver='gpio', follow=True,
                               status='ON'),
            mtda_pb2.PowerInfo(name='debugger', driver='usbrelay',
                               status='OFF')]),
        'PowerOff': mtda_pb2.BoolResponse(value=True),
        'PowerOn': mtda_pb2.BoolResponse(value=True),
        'PowerStatus': mtda_pb2.TargetStatusResponse(status='OFF'),
        'PowerToggle': mtda_pb2.TargetStatusResponse(status='ON'),
        'TargetFirmware': mtda_pb2.StringResponse(has_value=True, value='ok'),
        'TargetLock': mtda_pb2.BoolResponse(value=True),
        'TargetLocked': mtda_pb2.BoolResponse(value=True),
        'TargetOff': mtda_pb2.BoolResponse(value=True),
        'TargetOn': mtda_pb2.BoolResponse(value=True),
        'TargetOwner': mtda_pb2.TargetOwnerResponse(
            has_owner=True, owner=SESSION, remaining=300, mine=True),
        'TargetStatus': mtda_pb2.TargetStatusResponse(status='ON'),
        'TargetToggle': mtda_pb2.TargetStatusResponse(status='ON'),
        'TargetUnlock': mtda_pb2.BoolResponse(value=True),
        'TargetUptime': mtda_pb2.TargetUptimeResponse(uptime=1.0),
        'ToggleTimestamps': mtda_pb2.BoolResponse(value=True),
        'VideoFormat': mtda_pb2.VideoFormatResponse(
            has_value=True, value='MJPG'),
        'VideoUrl': mtda_pb2.StringResponse(
            has_value=True, value='http://localhost'),
    }

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)

        def rpc(request, metadata=None, timeout=None):
            self.calls.append((name, request, dict(metadata or ()),
                               timeout))
            if name in ('ConsoleWait', 'VideoSnapshot'):
                return iter(())
            if name == 'StorageCopyTo':
                self.calls[-1] = (name, list(request), dict(metadata or ()),
                                  timeout)
            if name == 'StorageCopyFrom':
                return iter([
                    mtda_pb2.StorageCopyChunk(size=3, has_size=True),
                    mtda_pb2.StorageCopyChunk(data=b'ab'),
                    mtda_pb2.StorageCopyChunk(data=b'c')])
            return self.RESPONSES[name]
        return rpc

    @property
    def last(self):
        return self.calls[-1]


@pytest.fixture
def stub():
    return FakeStub()


@pytest.fixture
def impl(stub):
    return _GrpcImpl(stub, SESSION, TIMEOUT)


@pytest.fixture
def client(write_config, stub):
    c = Client('192.0.2.1', session=SESSION,
               config_files=write_config(''))
    c._impl._stub = stub
    yield c
    c.stop()


# (method, args, rpc name)
CALLS = [
    ('agent_version', (), 'AgentVersion'),
    ('console_clear', (), 'ConsoleClear'),
    ('console_dump', (), 'ConsoleDump'),
    ('console_flush', (), 'ConsoleFlush'),
    ('console_head', (), 'ConsoleHead'),
    ('console_lines', (), 'ConsoleLines'),
    ('console_list', (), 'ConsoleList'),
    ('console_print', ('x',), 'ConsolePrint'),
    ('console_prompt', (), 'ConsolePrompt'),
    ('console_run', ('ls',), 'ConsoleRun'),
    ('console_send', ('x',), 'ConsoleSend'),
    ('console_tail', (), 'ConsoleTail'),
    ('console_wait', ('x', 1), 'ConsoleWait'),
    ('env_get', ('foo',), 'EnvGet'),
    ('env_set', ('foo', 'bar'), 'EnvSet'),
    ('keyboard_press', ('a',), 'KeyboardPress'),
    ('keyboard_write', ('a',), 'KeyboardWrite'),
    ('mouse_move', (1, 2, 0), 'MouseMove'),
    ('storage_close', (), 'StorageClose'),
    ('storage_commit', (), 'StorageCommit'),
    ('storage_flush', (10,), 'StorageFlush'),
    ('storage_layout', (), 'StorageLayout'),
    ('storage_list', (), 'StorageList'),
    ('storage_mount', (), 'StorageMount'),
    ('storage_open', (10,), 'StorageOpen'),
    ('storage_unmount', (), 'StorageUnmount'),
    ('storage_rollback', (), 'StorageRollback'),
    ('storage_status', (), 'StorageStatus'),
    ('storage_swap', (), 'StorageSwap'),
    ('storage_to_host', (), 'StorageToHost'),
    ('storage_to_target', (), 'StorageToTarget'),
    ('storage_toggle', (), 'StorageToggle'),
    ('storage_copy', ('p1', '/a', 'p2', '/b'), 'StorageCopy'),
    ('power_list', (), 'PowerList'),
    ('power_off', ('psu',), 'PowerOff'),
    ('power_on', ('psu',), 'PowerOn'),
    ('power_status', ('psu',), 'PowerStatus'),
    ('power_toggle', ('psu',), 'PowerToggle'),
    ('target_firmware', (), 'TargetFirmware'),
    ('target_lock', (), 'TargetLock'),
    ('target_locked', (), 'TargetLocked'),
    ('target_off', (), 'TargetOff'),
    ('target_on', (), 'TargetOn'),
    ('target_owner', (), 'TargetOwner'),
    ('target_status', (), 'TargetStatus'),
    ('target_toggle', (), 'TargetToggle'),
    ('target_unlock', (), 'TargetUnlock'),
    ('target_uptime', (), 'TargetUptime'),
    ('toggle_timestamps', (), 'ToggleTimestamps'),
    ('video_format', (), 'VideoFormat'),
    ('video_url', (), 'VideoUrl'),
    ('video_snapshot', (), 'VideoSnapshot'),
]


@pytest.mark.parametrize('session_mode,expected_session', [
    ('default', SESSION),
    ('explicit', 'web-1'),
])
@pytest.mark.parametrize('method,args,rpc', CALLS,
                         ids=[c[0] for c in CALLS])
def test_session_metadata(impl, stub, method, args, rpc,
                          session_mode, expected_session):
    # mtda-www serves several browser sessions through one client and
    # passes each call's session explicitly
    kwargs = {'session': expected_session} if session_mode == 'explicit' \
        else {}
    getattr(impl, method)(*args, **kwargs)
    name, _, metadata, _ = stub.last
    assert name == rpc
    assert metadata.get('mtda-session') == expected_session


def test_timeout_applied(impl, stub):
    impl.target_on()
    assert stub.last[3] == TIMEOUT


def test_no_session_no_metadata(stub):
    impl = _GrpcImpl(stub, None, TIMEOUT)
    impl.target_on()
    assert stub.last[2] == {}


def test_return_values(impl):
    assert impl.target_on() is True
    assert impl.target_owner() == SESSION
    assert impl.target_owner(details=True) == (SESSION, 300, None, True)
    assert impl.target_status() == 'ON'
    assert impl.storage_status() == ('HOST', True, 12)
    assert impl.console_lines() == 3
    assert impl.console_head() == 'ok'


def test_console_list(impl):
    assert impl.console_list() == [('console', 'serial', True),
                                   ('debug', 'qemu', False)]


def test_storage_list(impl):
    assert impl.storage_list() == [('storage', 'qemu', True),
                                   ('data', 'usbf', False)]
    assert impl.storage_list(details=True) == [
        ('storage', 'qemu', True, False, False, True),
        ('data', 'usbf', False, True, True, False)]


def test_power_list(impl):
    assert impl.power_list() == [('psu', 'gpio', True, 'ON'),
                                 ('debugger', 'usbrelay', False, 'OFF')]


@pytest.mark.parametrize('method', ['power_off', 'power_on',
                                    'power_status', 'power_toggle'])
def test_power_name(impl, stub, method):
    getattr(impl, method)('debugger')
    assert stub.last[1].name == 'debugger'


def test_power_return_values(impl):
    assert impl.power_on('psu') is True
    assert impl.power_status('psu') == 'OFF'


@pytest.mark.parametrize('method', ['target_off', 'target_on',
                                    'target_status', 'target_toggle'])
def test_target_takes_no_name(impl, stub, method):
    getattr(impl, method)()
    assert isinstance(stub.last[1], mtda_pb2.Empty)


# (method, args) of the calls taking a console name
CONSOLE_CALLS = [
    ('console_clear', ()),
    ('console_dump', ()),
    ('console_flush', ()),
    ('console_head', ()),
    ('console_lines', ()),
    ('console_print', ('x',)),
    ('console_prompt', ()),
    ('console_run', ('ls',)),
    ('console_send', ('x',)),
    ('console_tail', ()),
    ('console_wait', ('x', 1)),
    ('toggle_timestamps', ()),
]


@pytest.mark.parametrize('method,args', CONSOLE_CALLS,
                         ids=[c[0] for c in CONSOLE_CALLS])
def test_console_name(impl, stub, method, args):
    getattr(impl, method)(*args)
    assert stub.last[1].name == ''
    getattr(impl, method)(*args, name='debug')
    assert stub.last[1].name == 'debug'


# (method, args) of the calls taking a storage name
STORAGE_CALLS = [
    ('storage_bmap_dict', (None,)),
    ('storage_bmap_dict', ({'ImageSize': 1},)),
    ('storage_close', ()),
    ('storage_commit', ()),
    ('storage_compression', (1,)),
    ('storage_flush', (10,)),
    ('storage_layout', ()),
    ('storage_mount', ()),
    ('storage_open', (10,)),
    ('storage_unmount', ()),
    ('storage_rollback', ()),
    ('storage_status', ()),
    ('storage_swap', ()),
    ('storage_to_host', ()),
    ('storage_to_target', ()),
    ('storage_toggle', ()),
]


@pytest.mark.parametrize('method,args', STORAGE_CALLS,
                         ids=[f'{c[0]}-{i}'
                              for i, c in enumerate(STORAGE_CALLS)])
def test_storage_name(impl, stub, method, args):
    getattr(impl, method)(*args)
    assert stub.last[1].name == ''
    getattr(impl, method)(*args, name='data')
    assert stub.last[1].name == 'data'


def test_client_forwards_storage_name(client, stub):
    client.storage_to_host(name='data')
    assert stub.last[0] == 'StorageToHost'
    assert stub.last[1].name == 'data'
    assert stub.last[2]['mtda-session'] == SESSION


def test_client_forwards_console_name(client, stub):
    client.console_send('x', name='debug')
    assert stub.last[1].name == 'debug'
    assert stub.last[2]['mtda-session'] == SESSION


def test_console_send_escapes(impl, stub):
    impl.console_send('a\\n')
    assert stub.last[1].data == b'a\n'
    impl.console_send('a\\n', raw=True)
    assert stub.last[1].data == b'a\\n'


def test_console_prompt_get_only(impl, stub):
    impl.console_prompt()
    assert stub.last[1].get_only is True
    impl.console_prompt('=>')
    assert stub.last[1].get_only is False
    assert stub.last[1].new_prompt == '=>'


def test_storage_mount_part(impl, stub):
    assert impl.storage_mount() == ['/media/mtda/storage/p1']
    assert stub.last[1].has_part is False
    assert stub.last[1].readonly is False
    impl.storage_mount('2', readonly=True)
    assert stub.last[1].readonly is True
    assert stub.last[1].has_part is True
    assert stub.last[1].part == '2'
    impl.storage_mount(3)
    assert stub.last[1].part == '3'


def test_storage_layout(impl):
    assert impl.storage_layout() == {
        'format': 'qcow2', 'size': 100, 'table': 'gpt', 'fstype': None,
        'label': None, 'partitions': [
            {'number': 1, 'size': 10, 'fstype': 'vfat', 'label': 'BOOT'},
            {'number': 2, 'size': 90, 'fstype': None, 'label': None}]}


def test_storage_bmap_dict(impl, stub):
    impl.storage_bmap_dict(None)
    assert stub.last[1].has_dict is False
    impl.storage_bmap_dict({'ImageSize': 1})
    assert stub.last[1].has_dict is True
    assert '"ImageSize": 1' in stub.last[1].json


def test_keyboard_press_request(impl, stub):
    impl.keyboard_press('x', repeat=2, ctrl=True)
    req = stub.last[1]
    assert (req.key, req.repeat, req.ctrl, req.shift) == ('x', 2, True,
                                                          False)


def test_client_injects_its_session(client, stub):
    client.target_on()
    assert stub.last[2]['mtda-session'] == SESSION
    client.console_send('x')
    assert stub.last[2]['mtda-session'] == SESSION


def test_client_explicit_session_wins(client, stub):
    client.console_send('x', session='web-2')
    assert stub.last[2]['mtda-session'] == 'web-2'
    client.target_on()
    assert stub.last[2]['mtda-session'] == SESSION


@pytest.mark.parametrize('data', [bytearray(b'ab'), memoryview(b'ab')])
def test_console_send_bytes_like(impl, stub, data):
    impl.console_send(data)
    assert stub.last[1].data == b'ab'


def test_storage_chunks_bytes_like():
    from mtda.client import _GrpcStorageSocket

    class Stub:
        def StorageWrite(self, chunks, metadata=None, timeout=None):
            self.data = [c.data for c in chunks]
            return mtda_pb2.StorageWriteResponse(ok=True)

    stub = Stub()
    sock = _GrpcStorageSocket(stub, SESSION, TIMEOUT)
    sock.send(bytearray(b'a'))
    sock.send(memoryview(b'b'))
    sock.send(b'')
    sock.close()
    assert stub.data == [b'a', b'b', b'']
    assert sock._result is True


def test_storage_chunks_name_storage():
    from mtda.client import _GrpcStorageSocket

    class Stub:
        def StorageWrite(self, chunks, metadata=None, timeout=None):
            self.names = [c.name for c in chunks]
            return mtda_pb2.StorageWriteResponse(ok=True)

    stub = Stub()
    sock = _GrpcStorageSocket(stub, SESSION, TIMEOUT, 'data')
    sock.send(b'a')
    sock.send(b'b')
    sock.send(b'')
    sock.close()
    # the first chunk names the storage
    assert stub.names == ['data', '', '']


def test_storage_chunks_call_ended():
    # once the call ended (e.g. cancelled by the agent as the target got
    # locked by another key), send() raises instead of blocking forever on
    # the full queue
    from mtda.client import _GrpcStorageSocket

    class Cancelled(Exception):
        def details(self):
            return 'target locked by alice'

    class Stub:
        def StorageWrite(self, chunks, metadata=None, timeout=None):
            next(chunks)
            raise Cancelled()

    sock = _GrpcStorageSocket(Stub(), SESSION, TIMEOUT)
    sock.POLL_SECONDS = 0.01
    sock.send(b'a')
    sock._thread.join(5)
    with pytest.raises(ConnectionError, match='target locked by alice'):
        for _ in range(sock._queue.maxsize + 2):
            sock.send(b'b')
    assert sock._result is False


def test_storage_chunks_call_ended_while_blocked():
    from mtda.client import _GrpcStorageSocket

    release = threading.Event()

    class Stub:
        def StorageWrite(self, chunks, metadata=None, timeout=None):
            release.wait(5)
            raise RuntimeError('cancelled')

    sock = _GrpcStorageSocket(Stub(), SESSION, TIMEOUT)
    sock.POLL_SECONDS = 0.01
    for _ in range(sock._queue.maxsize):
        sock.send(b'a')
    release.set()
    # the queue is full: blocked until the call ended
    with pytest.raises(ConnectionError, match='cancelled'):
        sock.send(b'b')


def test_storage_copy(impl, stub):
    assert impl.storage_copy('p1', '/a', None, '/b', src_name='data',
                             owner='root', perms='0755',
                             name='storage') == ('/b', 3)
    req = stub.last[1]
    assert (req.src.name, req.src.part, req.src.path) == ('data', 'p1', '/a')
    assert (req.dst.name, req.dst.part, req.dst.path) == ('storage', '',
                                                          '/b')
    assert (req.owner, req.group, req.perms) == ('root', '', '0755')
    # copies are not limited by the RPC timeout
    assert stub.last[3] is None


def test_storage_copy_from(impl, stub):
    size, chunks = impl.storage_copy_from('p2', '/etc/x', name='data')
    assert size == 3
    assert b''.join(chunks) == b'abc'
    req = stub.last[1]
    assert (req.name, req.part, req.path) == ('data', 'p2', '/etc/x')
    assert stub.last[2]['mtda-session'] == SESSION


def test_storage_copy_to(impl, stub):
    assert impl.storage_copy_to('p1', '/b/', iter([b'ab', b'c']), 3, 'x',
                                group='adm', name='data') == ('/b/x', 3)
    first, *data = stub.last[1]
    assert (first.file.name, first.file.part, first.file.path) == \
        ('data', 'p1', '/b/')
    assert (first.src_name, first.group, first.size, first.has_size) == \
        ('x', 'adm', 3, True)
    assert [c.data for c in data] == [b'ab', b'c']


@pytest.mark.parametrize('spec,expected', [
    (':p1:/boot/vmlinuz', (None, 'p1', '/boot/vmlinuz')),
    (':/rawfile', (None, None, '/rawfile')),
    ('data:p2:/etc/fstab', ('data', 'p2', '/etc/fstab')),
    ('data:P2:etc/fstab', ('data', 'p2', 'etc/fstab')),
    (':p1:/a:b', (None, 'p1', '/a:b')),
    (':/p1:x', (None, None, '/p1:x')),
    ('data:p2', ('data', None, 'p2')),
])
def test_storage_path(spec, expected):
    from mtda.client import StoragePath
    path = StoragePath.parse(spec)
    assert (path.name, path.part, path.path) == expected


@pytest.mark.parametrize('spec', ['file', './a:b', '/tmp/a:b', 'a/b:c',
                                  '../x:y', 'a.b:c'])
def test_local_path(spec):
    from mtda.client import StoragePath
    assert StoragePath.parse(spec) is None


@pytest.mark.parametrize('spec', [':', 'data:', ':p1:'])
def test_storage_path_without_path(spec):
    from mtda.client import StoragePath
    with pytest.raises(ValueError, match='no path'):
        StoragePath.parse(spec)


def test_storage_path_str():
    from mtda.client import StoragePath
    assert str(StoragePath('data', 'p2', '/x')) == 'data:p2:/x'
    assert str(StoragePath(None, None, '/x')) == ':/x'


def test_storage_unmount(impl, stub):
    impl.storage_unmount()
    assert stub.last[1].name == ''
    impl.storage_unmount(name='data')
    assert stub.last[1].name == 'data'


def test_client_storage_name(client, stub):
    assert client.storage_name('data') == 'data'
    assert stub.calls == []
    assert client.storage_name() == 'storage'
    assert stub.last[0] == 'StorageList'


@pytest.mark.parametrize('path,expected', [
    ('image.wic', CONSTS.IMAGE.ZST),  # compressed on the fly
    ('image.wic.zst', CONSTS.IMAGE.ZST),
    ('image.wic.gz', CONSTS.IMAGE.GZ),
    ('image.wic.bz2', CONSTS.IMAGE.BZ2),
    ('image.wic.xz', CONSTS.IMAGE.XZ),
])
def test_image_file_compression(impl, stub, tmp_path, path, expected):
    from mtda.client import ImageFile
    image = tmp_path / path
    image.write_bytes(b'x')
    file = ImageFile.new(str(image), impl, SESSION, 512, 'data')
    file.prepare()
    assert file.compression() == expected.value
    # no call: the compression is sent when the storage is opened
    assert stub.calls == []


@pytest.mark.parametrize('lines,expected', [
    (['True'], True),
    (['False'], False),
    ([], None),
])
def test_console_wait_result(impl, stub, lines, expected):
    # the agent returns whether the string was received in time
    stub.ConsoleWait = lambda request, metadata=None, timeout=None: iter(
        mtda_pb2.ConsoleLineResponse(line=line) for line in lines)
    assert impl.console_wait('login:', 1) is expected


# -- write of an image (StorageWriteImage) ------------------------------------

class WriteCallError(Exception):
    """Error of a StorageWriteImage call (as grpc.RpcError)."""

    def __init__(self, details):
        super().__init__(details)
        self._details = details

    def details(self):
        return self._details


class FakeWriteCall:
    """A StorageWriteImage call: its requests are read by a thread (each
    one once go is set), finished (result) is answered to end. The first
    response is opened unless open_error is given."""

    def __init__(self, requests, metadata, open_error=None,
                 result=(True, '', 42)):
        self.metadata = dict(metadata or ())
        self.requests = []
        self.cancelled = False
        self.result = result
        self.go = threading.Event()
        self.go.set()
        self.stream_closed = threading.Event()
        self._responses = __import__('queue').Queue()
        if open_error is not None:
            self._responses.put(open_error)
        else:
            self._responses.put(mtda_pb2.StorageWriteImageResponse(
                opened=mtda_pb2.StorageWriteOpened()))
        self._thread = threading.Thread(target=self._consume,
                                        args=(requests,), daemon=True)
        self._thread.start()

    def _consume(self, requests):
        for req in requests:
            self.go.wait(5)
            self.requests.append(req)
            if req.WhichOneof('msg') == 'end' and self.result is not None:
                ok, reason, written = self.result
                self.finish(ok, reason, written)
        self.stream_closed.set()

    def finish(self, ok, reason='', written=0):
        self._responses.put(mtda_pb2.StorageWriteImageResponse(
            finished=mtda_pb2.StorageWriteFinished(
                ok=ok, reason=reason, written=written)))

    def fail(self, details):
        """The agent ended the call."""
        self._responses.put(WriteCallError(details))

    def cancel(self):
        self.cancelled = True
        self._responses.put(WriteCallError('Cancelled'))

    def __iter__(self):
        return self

    def __next__(self):
        resp = self._responses.get(timeout=5)
        if isinstance(resp, Exception):
            # the call is over: later reads end
            self._responses.put(StopIteration())
            raise resp
        return resp

    def kinds(self):
        return [r.WhichOneof('msg') for r in self.requests]


class FakeWriteStub(FakeStub):
    """FakeStub also answering StorageWriteImage (with FakeWriteCall)."""

    def __init__(self, **kwargs):
        super().__init__()
        self.write_kwargs = kwargs
        self.write_calls = []

    def StorageWriteImage(self, requests, metadata=None, timeout=None):
        self.calls.append(('StorageWriteImage', None, dict(metadata or ()),
                           timeout))
        c = FakeWriteCall(requests, metadata, **self.write_kwargs)
        self.write_calls.append(c)
        return c


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.01)


def upload(stub, **kwargs):
    from mtda.client import _ImageUpload
    u = _ImageUpload(stub, SESSION, **kwargs)
    u.POLL_SECONDS = 0.01
    return u


def test_upload_opens_first():
    stub = FakeWriteStub()
    bmap = {'ImageSize': 8, 'BlockMap': []}
    u = upload(stub, size=8, name='data', compression=CONSTS.IMAGE.GZ,
               bmap=bmap)
    call = stub.write_calls[0]
    assert call.metadata == {'mtda-session': SESSION}
    # no timeout: the call lasts as long as the write
    assert stub.last[3] is None
    wait_for(lambda: call.requests)
    first = call.requests[0].open
    assert (first.name, first.size, first.compression, first.has_bmap) == \
        ('data', 8, CONSTS.IMAGE.GZ.value, True)
    assert json.loads(first.bmap_json) == bmap
    u.send(b'ab')
    u.send(bytearray(b'cd'))
    u.send(memoryview(b'ef'))
    u.send(b'')  # ignored
    assert u.finish() == 42
    assert u.finished
    assert call.kinds() == ['open', 'data', 'data', 'data', 'end']
    assert [r.data for r in call.requests[1:4]] == [b'ab', b'cd', b'ef']
    # the request stream is kept open until finished was received
    assert call.stream_closed.wait(5)
    assert not call.cancelled
    # finish() again returns the same result
    assert u.finish() == 42
    with pytest.raises(ValueError, match='already ended'):
        u.send(b'x')


def test_upload_defaults():
    stub = FakeWriteStub()
    u = upload(stub)
    call = stub.write_calls[0]
    u.finish()
    first = call.requests[0].open
    assert (first.name, first.size, first.compression, first.has_bmap,
            first.bmap_json) == ('', 0, CONSTS.IMAGE.RAW.value, False, '')


def test_upload_open_error():
    # e.g. the storage is already opened or the target locked: the error
    # of the call is raised as is (mapped by the CLI and www)
    error = WriteCallError('shared storage already opened')
    stub = FakeWriteStub(open_error=error)
    with pytest.raises(WriteCallError) as e:
        upload(stub)
    assert e.value is error
    call = stub.write_calls[0]
    assert call.stream_closed.wait(5)
    assert call.kinds() == ['open']


def test_upload_back_pressure():
    stub = FakeWriteStub()
    u = upload(stub)
    call = stub.write_calls[0]
    wait_for(lambda: call.requests)
    call.go.clear()
    sent = threading.Event()

    def sender():
        for _ in range(u._queue.maxsize + 3):
            u.send(b'x')
        sent.set()
    thread = threading.Thread(target=sender, daemon=True)
    thread.start()
    # blocked while the agent does not read
    assert not sent.wait(0.3)
    call.go.set()
    assert sent.wait(5)
    assert u.finish() == 42


def test_upload_call_ended():
    # the agent ended the call (e.g. the target got locked by another
    # key): send() raises instead of blocking on the full queue
    stub = FakeWriteStub()
    u = upload(stub)
    call = stub.write_calls[0]
    call.go.clear()
    call.fail('target locked by alice')
    with pytest.raises(ConnectionError, match='target locked by alice'):
        for _ in range(u._queue.maxsize + 3):
            u.send(b'x')
    with pytest.raises(WriteCallError, match='target locked by alice'):
        u.finish()
    call.go.set()


def test_upload_write_failed():
    stub = FakeWriteStub(result=(False, 'write or decompression error!', 3))
    u = upload(stub)
    u.send(b'x')
    with pytest.raises(IOError, match='decompression error'):
        u.finish()
    stub = FakeWriteStub(result=(False, '', 0))
    with pytest.raises(IOError, match='image write failed'):
        upload(stub).finish()


def test_upload_failed_before_end():
    # the write failed before the image was sent: send() raises with the
    # reason, finish() reports it
    stub = FakeWriteStub()
    u = upload(stub)
    stub.write_calls[0].finish(False, 'no space left')
    wait_for(lambda: u._done.is_set())
    with pytest.raises(ConnectionError, match='no space left'):
        u.send(b'x')
    with pytest.raises(IOError, match='no space left'):
        u.finish()


def test_upload_cancel():
    stub = FakeWriteStub()
    u = upload(stub)
    call = stub.write_calls[0]
    u.send(b'x')
    u.cancel()
    u.cancel()
    assert call.cancelled
    assert call.stream_closed.wait(5)
    with pytest.raises(ConnectionError, match='cancelled'):
        u.send(b'x')
    with pytest.raises(ConnectionError, match='cancelled'):
        u.finish()


def test_upload_cancel_unblocks_send():
    stub = FakeWriteStub()
    u = upload(stub)
    call = stub.write_calls[0]
    wait_for(lambda: call.requests)
    call.go.clear()
    errors = []

    def sender():
        try:
            while True:
                u.send(b'x')
        except ConnectionError as e:
            errors.append(e)
    thread = threading.Thread(target=sender, daemon=True)
    thread.start()
    time.sleep(0.1)
    u.cancel()
    thread.join(5)
    assert not thread.is_alive()
    assert errors
    call.go.set()


def test_upload_cancel_after_finish():
    stub = FakeWriteStub()
    u = upload(stub)
    u.finish()
    u.cancel()
    assert not stub.write_calls[0].cancelled


@pytest.mark.parametrize('error', [RuntimeError, KeyboardInterrupt])
def test_upload_context_cancels_on_error(error):
    stub = FakeWriteStub()
    with pytest.raises(error):
        with upload(stub) as u:
            u.send(b'x')
            raise error()
    assert stub.write_calls[0].cancelled


def test_upload_context_cancels_without_finish():
    stub = FakeWriteStub()
    with upload(stub) as u:
        u.send(b'x')
    assert stub.write_calls[0].cancelled
    stub = FakeWriteStub()
    with upload(stub) as u:
        u.finish()
    assert not stub.write_calls[0].cancelled


def test_client_storage_write(write_config):
    stub = FakeWriteStub()
    c = Client('192.0.2.1', session=SESSION, config_files=write_config(''))
    c._impl._stub = stub
    try:
        u = c.storage_write(4, name='data', session='other')
        assert stub.write_calls[0].metadata == {'mtda-session': 'other'}
        u.finish()
        u = c.storage_write()
        assert stub.write_calls[1].metadata == {'mtda-session': SESSION}
        u.finish()
    finally:
        c.stop()


BMAP = '''<?xml version="1.0" ?>
<bmap version="2.0">
    <ImageSize> 8192 </ImageSize>
    <BlockSize> 4096 </BlockSize>
    <BlocksCount> 2 </BlocksCount>
    <MappedBlocksCount> 1 </MappedBlocksCount>
    <ChecksumType> sha256 </ChecksumType>
    <BmapFileChecksum> 0 </BmapFileChecksum>
    <BlockMap>
        <Range chksum="abc"> 0 </Range>
    </BlockMap>
</bmap>
'''


@pytest.mark.parametrize('bmap_name', [None, 'image.wic.bmap',
                                       'image.bmap'])
def test_storage_write_image(write_config, tmp_path, bmap_name):
    # one call: compression and bmap in open, no other storage RPC
    import zstandard as zstd
    image = tmp_path / 'image.wic'
    data = b'0123456789' * 1000
    image.write_bytes(data)
    if bmap_name:
        (tmp_path / bmap_name).write_text(BMAP)
    stub = FakeWriteStub()
    c = Client('192.0.2.1', session=SESSION, config_files=write_config(''))
    c._impl._stub = stub
    try:
        assert c.storage_write_image(str(image), name='data') is None
    finally:
        c.stop()
    assert [name for name, *_ in stub.calls] == ['StorageWriteImage']
    call = stub.write_calls[0]
    first = call.requests[0].open
    assert (first.name, first.size, first.compression) == \
        ('data', len(data), CONSTS.IMAGE.ZST.value)
    assert first.has_bmap is bool(bmap_name)
    if bmap_name:
        bmap = json.loads(first.bmap_json)
        assert bmap['ImageSize'] == 8192
        assert bmap['BlockMap'] == [{'first': 0, 'last': 0,
                                     'chksum': 'abc'}]
    assert call.kinds()[-1] == 'end'
    assert not call.cancelled
    sent = b''.join(r.data for r in call.requests[1:-1])
    assert zstd.ZstdDecompressor().decompressobj().decompress(sent) == data


def test_storage_write_image_failed(write_config, tmp_path):
    image = tmp_path / 'image.wic.gz'
    image.write_bytes(b'not gzip')
    stub = FakeWriteStub(result=(False, 'write or decompression error!', 0))
    c = Client('192.0.2.1', session=SESSION, config_files=write_config(''))
    c._impl._stub = stub
    try:
        with pytest.raises(IOError, match='decompression error'):
            c.storage_write_image(str(image))
    finally:
        c.stop()
    call = stub.write_calls[0]
    assert call.requests[0].open.compression == CONSTS.IMAGE.GZ.value
    assert call.requests[1].data == b'not gzip'


def test_storage_write_image_missing(write_config, tmp_path):
    # the image is missing: the storage is not opened
    stub = FakeWriteStub()
    c = Client('192.0.2.1', session=SESSION, config_files=write_config(''))
    c._impl._stub = stub
    try:
        with pytest.raises(OSError):
            c.storage_write_image(str(tmp_path / 'image.wic.zst'))
    finally:
        c.stop()
    assert stub.write_calls == []


@pytest.mark.parametrize('error', [OSError, KeyboardInterrupt])
def test_storage_write_image_copy_fails(write_config, tmp_path, monkeypatch,
                                        error):
    # reading the image fails (or Ctrl-C): the write is aborted
    from mtda.client import ImageLocal

    def copy(self, upload):
        upload.send(b'x')
        raise error('read error')
    monkeypatch.setattr(ImageLocal, 'copy', copy)
    image = tmp_path / 'image.wic.zst'
    image.write_bytes(b'x')
    stub = FakeWriteStub()
    c = Client('192.0.2.1', session=SESSION, config_files=write_config(''))
    c._impl._stub = stub
    try:
        with pytest.raises(error):
            c.storage_write_image(str(image))
    finally:
        c.stop()
    call = stub.write_calls[0]
    assert call.cancelled
    assert 'end' not in call.kinds()
