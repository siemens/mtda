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
import threading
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

    def storage_commit(self, session=None, name=None):
        self.calls.append(('storage_commit', session, name))

    def storage_rollback(self, session=None, name=None):
        self.calls.append(('storage_rollback', session, name))

    def storage_list(self, session=None, details=False, **kwargs):
        if details:
            return [('default', 'usbf', True, True, False, True),
                    ('usb', 'usbf', False, False, True, False)]
        return [('default', 'usbf', True), ('usb', 'usbf', False)]

    def storage_status(self, name=None, session=None, **kwargs):
        if name == 'usb':
            return 'HOST', True, 1024
        return 'TARGET', False, 0

    def target_status(self, session=None, **kwargs):
        return 'ON'

    def agent_version(self, session=None, **kwargs):
        return '0.49'

    def console_list(self, session=None, **kwargs):
        return [('default', 'usbf', True)]

    def console_dump(self, name=None, session=None, **kwargs):
        return ''

    def console_lines(self, count=10, name=None, session=None, **kwargs):
        return ''

    def video_format(self, session=None, **kwargs):
        return 'MJPG'

    def target_lock(self, duration=None, session=None, reason=None):
        call = ('target_lock', session, duration)
        if reason:
            call += (reason,)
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


# ---------------------------------------------------------------------------
# /storage-write
# ---------------------------------------------------------------------------


class _Upload:
    """Upload returned by storage_write (records what it is sent). As the
    call of the client, cancel() is a no-op once the call ended (finish()
    returned or raised): aborted tells whether a cancel() aborted the
    write."""

    def __init__(self, name):
        self.name = name
        self.sent = []
        self.finishes = 0
        self.cancels = 0
        self.aborted = False
        self.ended = False
        self.finish_error = None

    def send(self, data):
        self.sent.append(data)

    def finish(self):
        self.finishes += 1
        self.ended = True
        if self.finish_error is not None:
            raise self.finish_error
        return sum(len(d) for d in self.sent)

    def cancel(self):
        self.cancels += 1
        if not self.ended:
            self.aborted = True


@pytest.fixture
def write_handler(mtda_www, www_client, make_handler, monkeypatch):
    """Make /storage-write handlers: storage_write returns an _Upload per
    call (www_client.uploads), messages sent to the browser are recorded
    (handler.sent, handler.closed)."""
    www_client.uploads = []
    www_client.bmaps = []
    monkeypatch.setattr(mtda_www, '_pending_bmaps', {})

    def storage_write(size=0, name=None, compression=None, bmap=None,
                      session=None):
        www_client.calls.append(('storage_write', size, compression,
                                 session, name))
        www_client.bmaps.append(bmap)
        upload = _Upload(name)
        www_client.uploads.append(upload)
        return upload

    www_client.storage_write = storage_write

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


def test_storage_write_open(mtda_www, www_client, write_handler):
    ws = write_handler({'session': 'sess-123', 'name': 'usb',
                        'file': 'image.wic.zst', 'size': '1024'})
    asyncio.run(ws.open())
    assert www_client.calls == [
        ('storage_write', 1024, CONSTS.IMAGE.ZST.value, 'sess-123', 'usb')]
    assert ws.sent == [{'opened': True}]
    assert ws.closed == 0
    assert ws._upload is www_client.uploads[0]


def test_storage_write_open_without_file(mtda_www, www_client,
                                         write_handler):
    """No file: raw data (the compression is not given)."""
    ws = write_handler({'session': 'sess-123'})
    asyncio.run(ws.open())
    assert www_client.calls == [('storage_write', 0, None, 'sess-123', None)]
    assert ws.sent == [{'opened': True}]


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


def _set_bmap(mtda_www, make_handler, args):
    handler = make_handler(mtda_www.StorageBmapHandler, args)
    handler.request = SimpleNamespace(files={'filename': [
        {'body': BMAP.encode(), 'filename': 'image.wic.bmap'}]})
    return asyncio.run(handler._handle_remote_request())


def test_storage_write_bmap(mtda_www, www_client, make_handler,
                            write_handler):
    """The bmap set with /storage-set-bmap is written along the next
    image of the session to that storage (in its Open), once."""
    assert _set_bmap(mtda_www, make_handler,
                     {'session': 'sess-123', 'name': 'usb'}) == (204, None)
    # no agent call: kept for the write
    assert www_client.calls == []
    # another session, another storage: not theirs
    for args in ({'session': 'other', 'name': 'usb'},
                 {'session': 'sess-123'}):
        asyncio.run(write_handler(dict(args, file='image.wic')).open())
    ws = write_handler({'session': 'sess-123', 'name': 'usb',
                        'file': 'image.wic'})
    asyncio.run(ws.open())
    asyncio.run(write_handler({'session': 'sess-123', 'name': 'usb',
                               'file': 'image.wic'}).open())
    bmaps = www_client.bmaps
    assert bmaps[0] is None and bmaps[1] is None and bmaps[3] is None
    assert bmaps[2]['ImageSize'] == 8192
    assert bmaps[2]['BlockMap'] == [{'first': 0, 'last': 0,
                                     'chksum': 'abc'}]
    assert mtda_www._pending_bmaps == {}


def test_storage_write_bmap_default_storage(mtda_www, www_client,
                                            make_handler, write_handler):
    _set_bmap(mtda_www, make_handler, {'session': 'sess-123'})
    asyncio.run(write_handler({'session': 'sess-123', 'name': '',
                               'file': 'image.wic'}).open())
    assert www_client.bmaps[0]['ImageSize'] == 8192


def test_storage_write_bmap_pending_bounded(mtda_www, make_handler,
                                            write_handler):
    for i in range(mtda_www._PENDING_BMAPS_MAX + 5):
        _set_bmap(mtda_www, make_handler, {'session': f's{i}'})
    pending = mtda_www._pending_bmaps
    assert len(pending) == mtda_www._PENDING_BMAPS_MAX
    # the oldest ones were dropped
    assert ('s0', None) not in pending
    assert (f's{mtda_www._PENDING_BMAPS_MAX + 4}', None) in pending


def test_storage_write_open_conflict(mtda_www, www_client, write_handler):
    details = 'shared storage in use (written by x#y)'

    def storage_write(size=0, name=None, compression=None, bmap=None,
                      session=None):
        raise _RpcError(grpc.StatusCode.FAILED_PRECONDITION, details)

    ws = write_handler({'session': 'sess-123', 'file': 'image.raw'})
    www_client.storage_write = storage_write
    asyncio.run(ws.open())
    assert ws.sent == [{'error': details}]
    assert ws.closed == 1
    assert ws._upload is None
    # nothing opened: nothing to release
    asyncio.run(ws._release())


def test_storage_write_open_locked(mtda_www, www_client, write_handler):
    details = 'target is locked by bob@pc (2 minutes remaining)'
    trailing = ((CONSTS.SESSION.LOCK_OWNER, 'bob@pc'.encode()),
                (CONSTS.SESSION.LOCK_REMAINING, '90'))

    def storage_write(size=0, name=None, compression=None, bmap=None,
                      session=None):
        raise _RpcError(grpc.StatusCode.PERMISSION_DENIED, details, trailing)

    www_client.storage_write = storage_write
    ws = write_handler({'session': 'sess-123', 'file': 'image.raw'})
    asyncio.run(ws.open())
    assert ws.sent == [{'error': details,
                        'lock': {'owner': 'bob@pc', 'remaining': 90,
                                 'reason': None}}]
    assert ws.closed == 1


def test_storage_write_open_without_session(mtda_www, www_client,
                                            write_handler):
    ws = write_handler({'file': 'image.raw'})
    asyncio.run(ws.open())
    assert ws.sent == [{'error': 'missing session'}]
    assert ws.closed == 1
    assert www_client.calls == []


def test_storage_write_lost_while_opening(mtda_www, www_client,
                                          write_handler):
    """Socket closed while the storage was being opened: the write is
    cancelled once opened, {"opened"} is not sent."""
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        ws.on_close()  # schedules _release() (no upload yet: no-op)
        await ws.open()
    with unittest.mock.patch.object(mtda_www.tornado.ioloop.IOLoop,
                                    'current') as current:
        asyncio.run(run())
    current.return_value.add_callback.assert_called_once()
    assert ws.sent == []
    assert www_client.uploads[0].cancels == 1


def test_storage_write_data(mtda_www, www_client, write_handler):
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()
        for chunk in (b'one', b'two', b'three', b''):
            await ws.on_message(chunk)
        await ws._finishing
        # ignored once ended
        await ws.on_message(b'late')
        await ws.on_message(b'')
    asyncio.run(run())
    upload = www_client.uploads[0]
    assert upload.sent == [b'one', b'two', b'three']
    assert upload.finishes == 1
    assert not upload.aborted


def test_storage_write_close(mtda_www, www_client, write_handler):
    """{"close"} after the end of the image: the write completes, it is
    not cancelled."""
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})
    release = threading.Event()
    finish = _Upload.finish

    def slow_finish(upload):
        release.wait(5)
        return finish(upload)

    async def run():
        await ws.open()
        upload = www_client.uploads[0]
        upload.finish = lambda: slow_finish(upload)
        await ws.on_message(b'data')
        await ws.on_message(b'')
        close = asyncio.ensure_future(
            ws.on_message(json.dumps({'close': True})))
        await asyncio.sleep(0.05)
        # waiting for the end of the write
        assert not close.done()
        release.set()
        await close
        # on_close() after {"close": true}: released once
        await ws._release()
    asyncio.run(run())
    upload = www_client.uploads[0]
    assert ws.sent == [{'opened': True}, {'closed': True}]
    assert ws.closed == 1
    assert upload.sent == [b'data']
    assert upload.finishes == 1
    assert not upload.aborted


def test_storage_write_close_failed_write(mtda_www, www_client,
                                          write_handler):
    """{"close"} after the end of a failed write: closed all the same."""
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()
        www_client.uploads[0].finish_error = _RpcError(
            grpc.StatusCode.ABORTED, 'bad image')
        await ws.on_message(b'data')
        await ws.on_message(b'')
        await ws.on_message(json.dumps({'close': True}))
    asyncio.run(run())
    assert ws.sent == [{'opened': True}, {'closed': True}]
    assert ws.closed == 1
    assert not www_client.uploads[0].aborted


def test_storage_write_close_before_end(mtda_www, www_client,
                                        write_handler):
    """{"close"} before the end of the image (cancelled by the user): the
    write is aborted."""
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()
        await ws.on_message(b'data')
        await ws.on_message(json.dumps({'close': True}))
    asyncio.run(run())
    upload = www_client.uploads[0]
    assert ws.sent == [{'opened': True}, {'closed': True}]
    assert ws.closed == 1
    assert upload.finishes == 0
    assert upload.cancels == 1
    assert upload.aborted


def test_storage_write_lost(mtda_www, www_client, write_handler):
    """Closed without the end of the data: the write is cancelled (once),
    the image is not ended."""
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()
        await ws.on_message(b'data')
        await ws._release()
        await ws._release()
        # ignored once released
        await ws.on_message(b'more')
    asyncio.run(run())
    upload = www_client.uploads[0]
    assert upload.sent == [b'data']
    assert upload.cancels == 1
    assert upload.aborted
    assert upload.finishes == 0


def test_storage_write_lost_after_finished(mtda_www, www_client,
                                           write_handler):
    """Closed once the write completed: cancelling the ended call does not
    abort anything."""
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()
        await ws.on_message(b'data')
        await ws.on_message(b'')
        await ws._finishing
        await ws._release()
    asyncio.run(run())
    assert www_client.uploads[0].finishes == 1
    assert not www_client.uploads[0].aborted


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
    assert www_client.uploads[0].cancels == 0


@pytest.mark.parametrize('error, response', [
    # the write failed (or ended) on the agent: its reason
    (lambda: _RpcError(grpc.StatusCode.ABORTED, 'too many retries'),
     {'error': 'too many retries'}),
    (lambda: _RpcError(grpc.StatusCode.CANCELLED, 'Cancelled'),
     {'error': 'Cancelled'}),
    (lambda: ConnectionError('storage write ended'),
     {'error': 'storage write ended'}),
])
def test_storage_write_send_error(mtda_www, www_client, write_handler,
                                  error, response):
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()

        def send(data):
            raise error()
        ws._upload.send = send
        await ws.on_message(b'data')
    asyncio.run(run())
    assert ws.sent == [{'opened': True}, response]
    assert ws.closed == 1
    assert www_client.uploads[0].cancels == 1


def test_storage_write_logs_reason(mtda_www, www_client, write_handler,
                                   caplog):
    """A failed write is logged with the reason given by the agent."""
    ws = write_handler({'session': 'sess-123', 'name': 'usb'})

    async def run():
        await ws.open()
        www_client.uploads[0].finish_error = _RpcError(
            grpc.StatusCode.ABORTED, 'bad image')
        await ws.on_message(b'data')
        await ws.on_message(b'')
        try:
            await ws._finishing
        except grpc.RpcError:
            pass
    with caplog.at_level('WARNING'):
        asyncio.run(run())
    assert 'write to storage usb failed: bad image' in caplog.text


def test_error_text(mtda_www):
    assert mtda_www._error_text(
        _RpcError(grpc.StatusCode.ABORTED, 'no space left')) == \
        'no space left'
    assert mtda_www._error_text(_RpcError(grpc.StatusCode.ABORTED, '')) == \
        str(_RpcError(grpc.StatusCode.ABORTED, ''))
    assert mtda_www._error_text(ValueError('bad')) == 'bad'


def test_storage_write_parallel(mtda_www, www_client, write_handler):
    """Two writes of a session to different storages have their own
    upload."""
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
        await sd._finishing
        await usb._finishing
    asyncio.run(run())
    usb_up, sd_up = www_client.uploads
    assert (usb_up.name, sd_up.name) == ('usb', 'sd')
    assert usb_up.sent == [b'u1', b'u2']
    assert sd_up.sent == [b's1']
    assert usb_up.finishes == sd_up.finishes == 1


def test_storage_write_route(mtda_www):
    with open(os.path.join(ROOT, 'mtda-www')) as f:
        source = f.read()
    assert '(r"/storage-write", StorageWriteHandler)' in source


def test_rpc_error_response(mtda_www):
    error = _RpcError(grpc.StatusCode.UNAVAILABLE, 'down')
    assert mtda_www.rpc_error_response(error) == (
        504, {'error': 'Remote service timed out.'})
    error = _RpcError(grpc.StatusCode.DEADLINE_EXCEEDED, 'late')
    assert mtda_www.rpc_error_response(error) == (
        504, {'error': 'Remote service timed out.'})
    error = _RpcError(grpc.StatusCode.INVALID_ARGUMENT, 'bad')
    assert mtda_www.rpc_error_response(error) == (400, {'error': 'bad'})
    error = _RpcError(grpc.StatusCode.ABORTED, 'storage busy')
    assert mtda_www.rpc_error_response(error) == (
        409, {'error': 'storage busy'})
    # failures of the agent are reported, not taken for timeouts
    error = _RpcError(grpc.StatusCode.INTERNAL,
                      '/sbin/dmsetup not found on the agent')
    assert mtda_www.rpc_error_response(error) == (
        500, {'error': '/sbin/dmsetup not found on the agent'})
    error = _RpcError(grpc.StatusCode.INTERNAL, '')
    assert mtda_www.rpc_error_response(error) == (
        500, {'error': 'Internal error'})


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
    assert storages[0]['name'] == 'default'
    assert storages[0]['default'] is True
    assert storages[0]['status'] == 'TARGET'
    assert storages[0]['cow'] is True
    assert storages[0]['hotplug'] is False
    assert storages[0]['follow'] is True
    assert storages[0]['writing'] is False
    assert storages[1]['name'] == 'usb'
    assert storages[1]['default'] is False
    assert storages[1]['status'] == 'HOST'
    assert storages[1]['cow'] is False
    assert storages[1]['hotplug'] is True
    assert storages[1]['follow'] is False
    # a write started by another session (e.g. the CLI) is running
    assert storages[1]['writing'] is True

    default_msg = next((m for m in sent if 'storage-default' in m), None)
    assert default_msg == {'storage-default': {'name': 'default'}}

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


class _EventStream:
    """Subscription yielding the events given, then failing (lost) or
    closing the handler (last)."""

    def __init__(self, ws, events, last=False):
        self._ws = ws
        self._events = list(events)
        self._last = last

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._events:
            data = self._events.pop(0)
            return SimpleNamespace(topic=CONSTS.CHANNEL.EVENTS,
                                   data=data.encode('utf-8'))
        if self._last:
            self._ws._closed = True
            raise StopAsyncIteration
        raise grpc.aio.AioRpcError(grpc.StatusCode.UNAVAILABLE,
                                   grpc.aio.Metadata(), grpc.aio.Metadata(),
                                   details='keepalive watchdog timeout')


def test_websocket_resubscribe_resends_storages(mtda_www, www_client,
                                                make_handler, monkeypatch):
    """Events published while the subscription is lost (e.g. the end of
    a write) are missed: the state of the storages is sent again once
    subscribed again, before the events received from then on."""
    www_client._config = SimpleNamespace(remote='localhost', ctrlport=5556)
    www_client.owner = None
    monkeypatch.setattr(mtda_www.mtda.tls, 'build_aio_channel',
                        lambda target, agent: _FakeChannel())
    ws = make_handler(mtda_www.WebSocketHandler)
    ws.session_id = 'web@127.0.0.1#key'
    ws._closed = False
    ws._pending = None
    sent = []
    ws._write = sent.append
    streams = [_EventStream(ws, ['STORAGE usb ABORTING aborted']),
               _EventStream(ws, ['SYSTEM 1.0'], last=True)]
    stub = SimpleNamespace(
        Subscribe=lambda request, metadata: streams.pop(0))
    monkeypatch.setattr(mtda_www.mtda_pb2_grpc, 'MtdaServiceStub',
                        lambda channel: stub)

    async def sleep(delay):
        pass
    monkeypatch.setattr(mtda_www.asyncio, 'sleep', sleep)
    asyncio.run(ws._subscribe_reader())

    kinds = [next(iter(m)) for m in sent if 'target-lock' not in m]
    # not resent on the first subscription
    assert kinds[0] == 'STORAGE'
    assert sent[1] == {'STORAGE': {'event': 'usb ABORTING aborted'}}
    assert kinds[1:] == ['storage-list', 'STORAGE', 'STORAGE',
                         'storage-default', 'SYSTEM']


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


def test_target_lock_handler_refused(mtda_www, www_client, call_handler):
    """Refusals of the agent are left to RemoteCallHandler.get()."""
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
    ('ABORTED', 409),
    ('UNAVAILABLE', 504),
    ('INTERNAL', 500),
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
