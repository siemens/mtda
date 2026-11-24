# ---------------------------------------------------------------------------
# Unit tests for mtda-www web endpoints and handlers
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import asyncio
import importlib.util
import json
import os
import unittest.mock
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace

import grpc
import pytest

import mtda.constants as CONSTS

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


@pytest.fixture(scope='module')
def mtda_www():
    loader = SourceFileLoader('mtda_www', os.path.join(ROOT, 'mtda-www'))
    spec = importlib.util.spec_from_loader('mtda_www', loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class FakeClient:
    def __init__(self):
        self.calls = []

    def storage_toggle(self, session=None, name=None):
        self.calls.append(('storage_toggle', session, name))
        return 'TARGET'

    def storage_to_host(self, session=None, name=None):
        self.calls.append(('storage_to_host', session, name))

    def storage_to_target(self, session=None, name=None):
        self.calls.append(('storage_to_target', session, name))

    def storage_open(self, size=0, session=None, name=None):
        self.calls.append(('storage_open', size, session, name))
        return unittest.mock.MagicMock()

    def storage_compression(self, compr, session=None, name=None):
        self.calls.append(('storage_compression', compr, session, name))

    def storage_close(self, session=None, name=None):
        self.calls.append(('storage_close', session, name))

    def storage_commit(self, session=None, name=None):
        self.calls.append(('storage_commit', session, name))

    def storage_rollback(self, session=None, name=None):
        self.calls.append(('storage_rollback', session, name))

    def storage_list(self, session=None, **kwargs):
        return [('primary', 'usbf', True), ('usb', 'usbf', False)]

    def storage_status(self, name=None, session=None, **kwargs):
        if name == 'usb':
            return 'HOST', False, 0
        return 'TARGET', False, 0

    def target_status(self, session=None, **kwargs):
        return 'ON'

    def agent_version(self, session=None, **kwargs):
        return '0.49'

    def console_list(self, session=None, **kwargs):
        return [('primary', 'usbf', True)]

    def console_dump(self, name=None, session=None, **kwargs):
        return ''

    def console_lines(self, count=10, name=None, session=None, **kwargs):
        return ''

    def video_format(self, session=None, **kwargs):
        return 'MJPG'

    def target_lock(self, duration=None, session=None, reason=None,
                    force=False):
        call = ('target_lock', session, duration)
        if reason:
            call += (reason,)
        if force:
            call += ('force',)
        self.calls.append(call)
        return True

    def target_unlock(self, session=None):
        self.calls.append(('target_unlock', session))
        return True

    # lock of the target: owner, and whether it is held by the key of the
    # session asking
    owner = 'alice@laptop'
    mine = False

    def target_owner(self, details=False, session=None):
        if not details:
            return self.owner
        if self.owner is None:
            return None, 0, None, False
        return self.owner, 60, None, self.mine

    def keyboard_press(self, key, ctrl=False, shift=False, alt=False,
                       meta=False, session=None):
        self.calls.append(('keyboard_press', key, ctrl, shift, alt, meta, session))


async def fake_blocking_call(func, *args, **kwargs):
    return func(*args, **kwargs)


@pytest.fixture
def www_client(mtda_www, monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(mtda_www, 'get_shared_client', lambda: client)
    return client


@pytest.fixture
def make_handler(www_client):
    def _make(handler_cls, args=None, **settings):
        handler = handler_cls.__new__(handler_cls)
        app_settings = {'mtda': www_client}
        app_settings.update(settings)
        handler.application = SimpleNamespace(settings=app_settings)
        arg_map = args or {}
        handler.get_argument = lambda arg, default=None: arg_map.get(
            arg, default)
        handler.blocking_call = fake_blocking_call
        return handler

    return _make


@pytest.fixture
def call_handler(make_handler):
    def _call(handler_cls, args=None, **settings):
        handler = make_handler(handler_cls, args=args, **settings)
        return asyncio.run(handler._handle_remote_request())

    return _call


def test_storage_toggle_handler(mtda_www, www_client, call_handler):
    code, resp = call_handler(mtda_www.StorageToggleHandler, {
        'session': 'sess-123',
        'name': 'usb',
    })
    assert code == 200
    assert resp == {'status': 'TARGET'}
    assert ('storage_toggle', 'sess-123', 'usb') in www_client.calls


def test_storage_toggle_handler_default_name(mtda_www, www_client,
                                             call_handler):
    code, resp = call_handler(mtda_www.StorageToggleHandler, {
        'session': 'sess-123',
    })
    assert code == 200
    assert resp == {'status': 'TARGET'}
    assert ('storage_toggle', 'sess-123', None) in www_client.calls


def test_storage_open_and_close_handler(mtda_www, www_client, call_handler):
    sockets = {}
    code, _ = call_handler(mtda_www.StorageOpenHandler, {
        'session': 'sess-123',
        'file': 'image.raw',
        'size': '1024',
        'name': 'usb',
    }, sockets=sockets)
    assert code == 204
    # both calls are made for the session of the browser (the target may
    # be locked by its key)
    assert ('storage_compression', CONSTS.IMAGE.RAW.value, 'sess-123',
            'usb') in www_client.calls
    assert ('storage_open', 1024, 'sess-123', 'usb') in www_client.calls
    assert 'sess-123' in sockets

    # Close handler
    code, _ = call_handler(mtda_www.StorageCloseHandler, {
        'session': 'sess-123',
        'name': 'usb',
    }, sockets=sockets)
    assert code == 204
    assert ('storage_close', 'sess-123', 'usb') in www_client.calls
    assert 'sess-123' not in sockets


def test_storage_open_handler_conflict(mtda_www, www_client, make_handler):
    """A refused open is reported as 409 with the agent's error, which the
    web UI shows before resetting its upload dialog."""
    details = 'shared storage in use (written by x#y)'

    def storage_open(size=0, session=None, name=None):
        raise _RpcError(grpc.StatusCode.FAILED_PRECONDITION, details)

    www_client.storage_open = storage_open
    sockets = {}
    handler = make_handler(mtda_www.StorageOpenHandler, {
        'session': 'sess-123',
        'file': 'image.raw',
        'size': '1024',
    }, sockets=sockets)
    result = {}
    handler.set_status = lambda s: result.setdefault('status', s)
    handler.set_header = lambda k, v: None
    handler.write = lambda r: result.setdefault('write', r)
    handler.finish = lambda: None
    asyncio.run(handler.get())

    assert result['status'] == 409
    assert json.loads(result['write']) == {'result': {'error': details}}
    assert 'sess-123' not in sockets


def test_storage_open_handler_locked(mtda_www, www_client, make_handler):
    """A call refused because of the target lock is reported as 403 with
    the lock (its remaining seconds, the browser tells when it ends in its
    own time zone)."""
    details = 'target is locked by bob@pc (2 minutes remaining)'
    trailing = ((CONSTS.SESSION.LOCK_OWNER, 'bob@pc'.encode()),
                (CONSTS.SESSION.LOCK_REMAINING, '90'),
                (CONSTS.SESSION.LOCK_REASON, 'flashing'.encode()))

    def storage_compression(compr, session=None, name=None):
        raise _RpcError(grpc.StatusCode.PERMISSION_DENIED, details, trailing)

    www_client.storage_compression = storage_compression
    handler = make_handler(mtda_www.StorageOpenHandler, {
        'session': 'sess-123',
        'file': 'image.raw',
    }, sockets={})
    result = {}
    handler.set_status = lambda s: result.setdefault('status', s)
    handler.set_header = lambda k, v: None
    handler.write = lambda r: result.setdefault('write', r)
    handler.finish = lambda: None
    asyncio.run(handler.get())

    assert result['status'] == 403
    assert json.loads(result['write']) == {'result': {
        'error': details,
        'lock': {'owner': 'bob@pc', 'remaining': 90, 'reason': 'flashing'}}}


# ---------------------------------------------------------------------------
# /storage-write
# ---------------------------------------------------------------------------


class _DataSocket:
    """Data socket returned by storage_open (records what it is sent)."""

    def __init__(self, name):
        self.name = name
        self.sent = []

    def send(self, data, flags=0):
        self.sent.append(data)


@pytest.fixture
def write_handler(mtda_www, www_client, make_handler):
    """Make /storage-write handlers: storage_open returns a _DataSocket
    per call (www_client.data_sockets), messages sent to the browser are
    recorded (handler.sent, handler.closed)."""
    www_client.data_sockets = []

    def storage_open(size=0, session=None, name=None):
        www_client.calls.append(('storage_open', size, session, name))
        sock = _DataSocket(name)
        www_client.data_sockets.append(sock)
        return sock

    www_client.storage_open = storage_open

    def _make(args):
        handler = make_handler(mtda_www.StorageWriteHandler, args)
        handler.sent = []
        handler.closed = 0
        handler.write_message = handler.sent.append

        def close(*args):
            handler.closed += 1
        handler.close = close
        handler.set_nodelay = lambda value: None
        return handler

    return _make


def _closes(client):
    return [c for c in client.calls if c[0] == 'storage_close']


def test_storage_write_open(mtda_www, www_client, write_handler):
    ws = write_handler({'session': 'sess-123', 'name': 'usb',
                        'file': 'image.raw', 'size': '1024'})
    asyncio.run(ws.open())
    assert www_client.calls == [
        ('storage_compression', CONSTS.IMAGE.RAW.value, 'sess-123', 'usb'),
        ('storage_open', 1024, 'sess-123', 'usb')]
    assert ws.sent == [{'opened': True}]
    assert ws.closed == 0
    assert ws._data is www_client.data_sockets[0]


def test_storage_write_open_conflict(mtda_www, www_client, write_handler):
    details = 'shared storage in use (written by x#y)'

    def storage_open(size=0, session=None, name=None):
        raise _RpcError(grpc.StatusCode.FAILED_PRECONDITION, details)

    ws = write_handler({'session': 'sess-123', 'file': 'image.raw'})
    www_client.storage_open = storage_open
    asyncio.run(ws.open())
    assert ws.sent == [{'error': details}]
    assert ws.closed == 1
    # nothing opened: nothing to release
    asyncio.run(ws._release())
    assert _closes(www_client) == []


def test_storage_write_open_locked(mtda_www, www_client, write_handler):
    details = 'target is locked by bob@pc (2 minutes remaining)'
    trailing = ((CONSTS.SESSION.LOCK_OWNER, 'bob@pc'.encode()),
                (CONSTS.SESSION.LOCK_REMAINING, '90'))

    def storage_compression(compr, session=None, name=None):
        raise _RpcError(grpc.StatusCode.PERMISSION_DENIED, details, trailing)

    www_client.storage_compression = storage_compression
    ws = write_handler({'session': 'sess-123', 'file': 'image.raw'})
    asyncio.run(ws.open())
    assert ws.sent == [{'error': details,
                        'lock': {'owner': 'bob@pc', 'remaining': 90,
                                 'reason': None}}]
    assert ws.closed == 1
    assert not any(c[0] == 'storage_open' for c in www_client.calls)


def test_storage_write_open_without_session(mtda_www, www_client,
                                            write_handler):
    ws = write_handler({'file': 'image.raw'})
    asyncio.run(ws.open())
    assert ws.sent == [{'error': 'missing session'}]
    assert ws.closed == 1
    assert www_client.calls == []


def test_storage_write_data(mtda_www, www_client, write_handler):
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()
        for chunk in (b'one', b'two', b'three', b''):
            await ws.on_message(chunk)
        # ignored once ended
        await ws.on_message(b'late')
    asyncio.run(run())
    assert www_client.data_sockets[0].sent == [b'one', b'two', b'three', b'']
    assert ws._ended is True


def test_storage_write_close(mtda_www, www_client, write_handler):
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()
        await ws.on_message(b'data')
        await ws.on_message(b'')
        await ws.on_message(json.dumps({'close': True}))
        # on_close() after {"close": true}: released once
        await ws._release()
    asyncio.run(run())
    assert _closes(www_client) == [('storage_close', 'sess-123', 'usb')]
    assert ws.sent == [{'opened': True}, {'closed': True}]
    assert ws.closed == 1
    assert www_client.data_sockets[0].sent == [b'data', b'']


def test_storage_write_lost(mtda_www, www_client, write_handler):
    """Closed without the end of the data: the storage is released, then
    the stream of the data ended."""
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})
    data_socket = []

    def storage_close(session=None, name=None):
        # released before the end of the stream
        data_socket.append(list(www_client.data_sockets[0].sent))
        www_client.calls.append(('storage_close', session, name))

    www_client.storage_close = storage_close

    async def run():
        await ws.open()
        await ws.on_message(b'data')
        await ws._release()
        await ws._release()
    asyncio.run(run())
    assert _closes(www_client) == [('storage_close', 'sess-123', 'usb')]
    assert data_socket == [[b'data']]
    assert www_client.data_sockets[0].sent == [b'data', b'']


def test_storage_write_ignores_other_text(mtda_www, www_client,
                                          write_handler):
    ws = write_handler({'session': 'sess-123'})

    async def run():
        await ws.open()
        await ws.on_message('not json')
        await ws.on_message(json.dumps({'other': 1}))
    asyncio.run(run())
    assert ws.sent == [{'opened': True}]
    assert ws.closed == 0
    assert _closes(www_client) == []


def test_storage_write_send_error(mtda_www, www_client, write_handler):
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()

        def send(data, flags=0):
            raise RuntimeError('stream broken')
        ws._data.send = send
        await ws.on_message(b'data')
    asyncio.run(run())
    assert ws.sent == [{'opened': True}, {'error': 'stream broken'}]
    assert ws.closed == 1
    assert _closes(www_client) == [('storage_close', 'sess-123', 'usb')]


def test_storage_write_parallel(mtda_www, www_client, write_handler):
    """Two writes of a session to different storages have their own data
    socket."""
    usb = write_handler({'session': 'sess-123', 'name': 'usb'})
    sd = write_handler({'session': 'sess-123', 'name': 'sd'})

    async def run():
        await usb.open()
        await sd.open()
        await usb.on_message(b'u1')
        await sd.on_message(b's1')
        await usb.on_message(b'u2')
        await sd.on_message(b'')
        await usb.on_message(b'')
    asyncio.run(run())
    usb_data, sd_data = www_client.data_sockets
    assert (usb_data.name, sd_data.name) == ('usb', 'sd')
    assert usb_data.sent == [b'u1', b'u2', b'']
    assert sd_data.sent == [b's1', b'']


def test_storage_write_route(mtda_www):
    with open(os.path.join(ROOT, 'mtda-www')) as f:
        source = f.read()
    assert '(r"/storage-write", StorageWriteHandler)' in source


def test_rpc_error_response(mtda_www):
    error = _RpcError(grpc.StatusCode.UNAVAILABLE, 'down')
    assert mtda_www.rpc_error_response(error) == (
        504, {'error': 'Remote service timed out.'})
    error = _RpcError(grpc.StatusCode.INVALID_ARGUMENT, 'bad')
    assert mtda_www.rpc_error_response(error) == (400, {'error': 'bad'})


def test_storage_to_host_and_target_handler(mtda_www, www_client,
                                            call_handler):
    args = {'session': 'sess-123', 'name': 'usb'}
    code, _ = call_handler(mtda_www.StorageToHostHandler, args)
    assert code == 204
    assert ('storage_to_host', 'sess-123', 'usb') in www_client.calls

    code, _ = call_handler(mtda_www.StorageToTargetHandler, args)
    assert code == 204
    assert ('storage_to_target', 'sess-123', 'usb') in www_client.calls


def test_main_handler_headers(mtda_www, make_handler):
    handler = make_handler(mtda_www.MainHandler)
    headers = {}
    handler.set_header = lambda k, v: headers.__setitem__(k, v)
    handler.set_default_headers()
    assert headers['Cache-Control'] == 'no-cache, no-store, must-revalidate'


def test_websocket_initializes_storage_list(mtda_www, make_handler):
    ws = make_handler(mtda_www.WebSocketHandler)
    ws.session_id = 'sid-test'
    ws._pending = []

    sent = []
    ws._write = sent.append

    asyncio.run(ws._initialize())

    storage_list_msg = next((m for m in sent if 'storage-list' in m), None)
    assert storage_list_msg is not None
    storages = storage_list_msg['storage-list']['storages']
    assert len(storages) == 2
    assert storages[0]['name'] == 'primary'
    assert storages[0]['default'] is True
    assert storages[0]['status'] == 'TARGET'
    assert storages[1]['name'] == 'usb'
    assert storages[1]['default'] is False
    assert storages[1]['status'] == 'HOST'

    default_msg = next((m for m in sent if 'storage-default' in m), None)
    assert default_msg == {'storage-default': {'name': 'primary'}}

    # the power of the target, as published by TARGET events
    assert {'TARGET': {'event': 'ON'}} in sent
    assert not any('POWER' in m for m in sent)

    lock_msg = next((m for m in sent if 'target-lock' in m), None)
    assert lock_msg == {'target-lock': {'locked': True,
                                        'owner': 'alice@laptop',
                                        'mine': False,
                                        'remaining': 60}}


def test_websocket_session_key_change(mtda_www, make_handler, monkeypatch):
    """A new key from the browser makes a new session "web@<ip>#<key>"."""
    ws = make_handler(mtda_www.WebSocketHandler)
    ws.request = SimpleNamespace(remote_ip='10.0.0.7')
    ws._default_key = CONSTS.SESSION.DEFAULT_KEY
    ws._subscribe_task = None
    ws.session_id = 'web@10.0.0.7#default'
    sent = []
    ws._write = sent.append
    monkeypatch.setattr(mtda_www.asyncio, 'create_task',
                        lambda coro: coro.close())

    ws.on_message('{"session-key": "s3cret"}')
    assert ws.session_id == 'web@10.0.0.7#s3cret'
    assert ws.credentials.name == 'web@10.0.0.7'
    assert 's3cret' not in repr(ws.credentials)
    assert sent == [{'session': {'id': 'web@10.0.0.7#s3cret',
                                 'default_key': CONSTS.SESSION.DEFAULT_KEY}}]

    ws.on_message('{"session-key": ""}')
    assert ws.session_id == f'web@10.0.0.7#{CONSTS.SESSION.DEFAULT_KEY}'


def test_websocket_initialize_locked_out(mtda_www, www_client, make_handler):
    """A browser whose key is locked out gets the lock, not an error."""
    def agent_version(**kwargs):
        raise _RpcError(grpc.StatusCode.PERMISSION_DENIED,
                        'target is locked by alice@laptop')

    www_client.agent_version = agent_version
    ws = make_handler(mtda_www.WebSocketHandler)
    ws.session_id = 'web@127.0.0.1#other'
    ws._pending = []
    sent = []
    ws._write = sent.append

    asyncio.run(ws._initialize())

    assert sent == [{'target-lock': {'locked': True,
                                     'owner': 'alice@laptop',
                                     'mine': False,
                                     'remaining': 60}}]


class _FakeChannel:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _DeniedStream:
    def __aiter__(self):
        return self

    async def __anext__(self):
        raise grpc.aio.AioRpcError(grpc.StatusCode.PERMISSION_DENIED,
                                   grpc.aio.Metadata(), grpc.aio.Metadata(),
                                   details='target is locked by alice@laptop')


def test_websocket_subscribe_locked_out(mtda_www, www_client, make_handler,
                                        monkeypatch):
    """A refused subscription reports the lock to the browser (no
    "target-lock-blocked", kept for input) and is retried less often."""
    www_client._config = SimpleNamespace(remote='localhost', ctrlport=5556)
    monkeypatch.setattr(mtda_www.mtda.tls, 'build_aio_channel',
                        lambda target, agent: _FakeChannel())
    stub = SimpleNamespace(Subscribe=lambda request, metadata: _DeniedStream())
    monkeypatch.setattr(mtda_www.mtda_pb2_grpc, 'MtdaServiceStub',
                        lambda channel: stub)

    ws = make_handler(mtda_www.WebSocketHandler)
    ws.session_id = 'web@127.0.0.1#other'
    ws._closed = False
    ws._pending = None
    sent = []
    ws._write = sent.append

    delays = []

    async def sleep(delay):
        delays.append(delay)
        ws._closed = True

    monkeypatch.setattr(mtda_www.asyncio, 'sleep', sleep)
    asyncio.run(ws._subscribe_reader())

    lock = {'target-lock': {'locked': True, 'owner': 'alice@laptop',
                            'mine': False, 'remaining': 60}}
    assert sent == [lock]
    assert delays == [mtda_www.SUBSCRIBE_LOCKED_RETRY]


def test_target_lock_and_unlock_handlers(mtda_www, www_client, call_handler):
    code, resp = call_handler(mtda_www.TargetLockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 200
    assert resp == {'locked': True}
    assert ('target_lock', 'web@127.0.0.1#abc', None) in www_client.calls

    # Lock with duration=0 (defaults to None, letting agent resolve default) and reason
    www_client.calls.clear()
    code, resp = call_handler(mtda_www.TargetLockHandler, {
        'session': 'web@127.0.0.1#abc',
        'duration': '0',
        'reason': 'kernel test',
    })
    assert code == 200
    assert resp == {'locked': True}
    assert ('target_lock', 'web@127.0.0.1#abc', None, 'kernel test') in \
        www_client.calls

    # Lock with explicit duration and reason
    www_client.calls.clear()
    code, resp = call_handler(mtda_www.TargetLockHandler, {
        'session': 'web@127.0.0.1#abc',
        'duration': '45',
        'reason': 'kernel test',
    })
    assert code == 200
    assert resp == {'locked': True}
    assert ('target_lock', 'web@127.0.0.1#abc', 45, 'kernel test') in \
        www_client.calls

    code, resp = call_handler(mtda_www.TargetUnlockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 200
    assert resp == {'unlocked': True}
    assert ('target_unlock', 'web@127.0.0.1#abc') in www_client.calls

    # Idempotent unlock when already unlocked
    www_client.target_unlock = lambda session=None: False
    www_client.owner = None
    code, resp = call_handler(mtda_www.TargetUnlockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 200
    assert resp == {'unlocked': True}

    # Unlock refused when locked by another owner
    www_client.target_unlock = lambda session=None: False
    www_client.owner = 'bob@workstation'
    code, resp = call_handler(mtda_www.TargetUnlockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 409
    assert resp == {'error': 'Target is locked by bob@workstation'}


class _RpcError(grpc.RpcError):
    """Refusal of the agent as raised by the client."""

    def __init__(self, code, details, trailing=()):
        super().__init__(details)
        self._code = code
        self._details = details
        self._trailing = trailing

    def code(self):
        return self._code

    def details(self):
        return self._details

    def trailing_metadata(self):
        return self._trailing


def test_target_lock_handler_force(mtda_www, www_client, call_handler):
    for value in ('1', 'true'):
        www_client.calls.clear()
        code, resp = call_handler(mtda_www.TargetLockHandler, {
            'session': 'web@127.0.0.1#abc',
            'force': value,
        })
        assert code == 200
        assert www_client.calls == [('target_lock', 'web@127.0.0.1#abc', None,
                                     'force')]
    www_client.calls.clear()
    call_handler(mtda_www.TargetLockHandler, {
        'session': 'web@127.0.0.1#abc', 'force': '0'})
    assert www_client.calls == [('target_lock', 'web@127.0.0.1#abc', None)]


def test_target_lock_handler_in_use(mtda_www, www_client, call_handler):
    """A lock refused because other sessions use the target is reported
    with in_use set (the UI then offers to lock with force)."""
    details = 'target in use by bob@pc2 (active 40s ago); force the lock ' \
              'to take it over'

    def target_lock(**kwargs):
        raise _RpcError(grpc.StatusCode.FAILED_PRECONDITION, details)

    www_client.target_lock = target_lock
    code, resp = call_handler(mtda_www.TargetLockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 409
    assert resp == {'error': details, 'in_use': True}

    # other refusals are left to RemoteCallHandler.get()
    def target_lock(**kwargs):
        raise _RpcError(grpc.StatusCode.PERMISSION_DENIED, 'no key')

    www_client.target_lock = target_lock
    with pytest.raises(grpc.RpcError):
        call_handler(mtda_www.TargetLockHandler, {
            'session': 'web@127.0.0.1#anonymous',
        })


@pytest.mark.parametrize('code,status', [
    ('PERMISSION_DENIED', 403),
    ('INVALID_ARGUMENT', 400),
    ('FAILED_PRECONDITION', 409),
    ('UNAVAILABLE', 504),
])
def test_remote_call_handler_status(mtda_www, make_handler, code, status):
    handler = make_handler(mtda_www.TargetLockHandler, {})
    result = {}

    async def refused():
        raise _RpcError(getattr(grpc.StatusCode, code), 'refused')

    handler._handle_remote_request = refused
    handler.set_status = lambda s: result.setdefault('status', s)
    handler.result_as_json = lambda r: result.setdefault('json', r)
    handler.write = lambda r: result.setdefault('write', r)
    handler.finish = lambda: None
    asyncio.run(handler.get())
    assert result['status'] == status


def test_keyboard_input_handler_locked_by_foreign_session(mtda_www, www_client,
                                                          call_handler):
    code, resp = call_handler(mtda_www.KeyboardInputHandler, {
        'input': 'a',
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 409
    assert resp == {'error': 'Target is locked by alice@laptop'}
    assert not any(c[0] == 'keyboard_press' for c in www_client.calls)


def test_keyboard_input_handler_unlocked(mtda_www, www_client, call_handler):
    www_client.owner = None
    code, resp = call_handler(mtda_www.KeyboardInputHandler, {
        'input': 'a',
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 204
    assert resp is None
    assert ('keyboard_press', 'a', False, False, False, False,
            'web@127.0.0.1#abc') in www_client.calls


def test_keyboard_input_handler_locked_by_current_session(mtda_www, www_client,
                                                          call_handler):
    # held by the key of the session, whatever the name of the owner
    www_client.mine = True
    code, resp = call_handler(mtda_www.KeyboardInputHandler, {
        'input': 'a',
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 204
    assert resp is None
    assert ('keyboard_press', 'a', False, False, False, False,
            'web@127.0.0.1#abc') in www_client.calls


def test_lock_info(mtda_www, www_client):
    """Whether the browser holds the lock is told by the agent (mine)."""
    sessions = []
    target_owner = www_client.target_owner

    def record(details=False, session=None):
        sessions.append(session)
        return target_owner(details=details, session=session)

    www_client.target_owner = record
    www_client.mine = True
    assert mtda_www.lock_info(www_client, 'web@10.0.0.1#k') == {
        'locked': True, 'owner': 'alice@laptop', 'mine': True,
        'remaining': 60}
    assert sessions == ['web@10.0.0.1#k']
    www_client.owner = None
    assert mtda_www.lock_info(www_client, 'web@10.0.0.1#k') == {
        'locked': False, 'owner': None, 'mine': False}


def test_foreign_owner(mtda_www, www_client):
    assert mtda_www.foreign_owner(www_client, 'web@10.0.0.1#k') == \
        'alice@laptop'
    www_client.mine = True
    assert mtda_www.foreign_owner(www_client, 'web@10.0.0.1#k') is None
    www_client.owner = None
    assert mtda_www.foreign_owner(www_client, 'web@10.0.0.1#k') is None


# ---------------------------------------------------------------------------
# Settings: command line > [www] of the configuration > defaults
# ---------------------------------------------------------------------------


def _www_settings(mtda_www, argv, config_text, tmp_path, monkeypatch):
    config = tmp_path / 'config'
    config.write_text(config_text)
    monkeypatch.setenv('MTDA_CONFIG', str(config))
    srv = mtda_www.Service.__new__(mtda_www.Service)
    srv.parse_args(argv)
    return srv


def test_www_settings_from_config(mtda_www, tmp_path, monkeypatch):
    srv = _www_settings(mtda_www, [],
                        '[www]\nhost = 0.0.0.0\nport = 9080\nworkers = 3\n',
                        tmp_path, monkeypatch)
    assert (srv._host, srv._port, srv._workers) == ('0.0.0.0', 9080, 3)


def test_www_settings_command_line_overrides_config(mtda_www, tmp_path,
                                                    monkeypatch):
    srv = _www_settings(mtda_www,
                        ['--host', '10.0.0.1', '--port', '8000',
                         '--workers', '2'],
                        '[www]\nhost = 0.0.0.0\nport = 9080\nworkers = 3\n',
                        tmp_path, monkeypatch)
    assert (srv._host, srv._port, srv._workers) == ('10.0.0.1', 8000, 2)


def test_www_settings_partial_override(mtda_www, tmp_path, monkeypatch):
    srv = _www_settings(mtda_www, ['--port', '8000'],
                        '[www]\nhost = 0.0.0.0\nport = 9080\n',
                        tmp_path, monkeypatch)
    assert (srv._host, srv._port, srv._workers) == \
        ('0.0.0.0', 8000, CONSTS.DEFAULTS.WWW_WORKERS)


def test_www_settings_defaults(mtda_www, tmp_path, monkeypatch):
    srv = _www_settings(mtda_www, [], '', tmp_path, monkeypatch)
    assert (srv._host, srv._port, srv._workers) == \
        (CONSTS.DEFAULTS.WWW_HOST, CONSTS.DEFAULTS.WWW_PORT,
         CONSTS.DEFAULTS.WWW_WORKERS)


def test_www_settings_debug(mtda_www):
    import configparser

    def settings(argv, text):
        parser = configparser.ConfigParser()
        parser.read_string(text)
        args = mtda_www.Service.arg_parser().parse_args(argv)
        return mtda_www.www_settings(args, parser)

    assert settings([], '').debug is False
    assert settings([], '[main]\ndebug = 0\n').debug is False
    assert settings([], '[main]\ndebug = 2\n').debug is True
    assert settings(['--debug'], '').debug is True
