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
import os
import unittest.mock
from importlib.machinery import SourceFileLoader
from types import SimpleNamespace

import pytest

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

    def storage_compression(self, compr, name=None):
        self.calls.append(('storage_compression', compr, name))

    def storage_close(self, session=None, name=None):
        self.calls.append(('storage_close', session, name))

    def storage_commit(self, session=None, name=None):
        self.calls.append(('storage_commit', session, name))

    def storage_rollback(self, session=None, name=None):
        self.calls.append(('storage_rollback', session, name))

    def storage_list(self):
        return [('primary', 'usbf', True), ('usb', 'usbf', False)]

    def storage_status(self, name=None):
        if name == 'usb':
            return 'HOST', False, 0
        return 'TARGET', False, 0

    def target_status(self):
        return 'ON'

    def agent_version(self):
        return '0.49'

    def console_list(self):
        return [('primary', 'usbf', True)]

    def console_dump(self, name=None):
        return ''

    def console_lines(self, count=10, name=None):
        return ''

    def video_format(self):
        return 'MJPG'

    def target_lock(self, duration=None, session=None, reason=None):
        if reason:
            self.calls.append(('target_lock', session, duration, reason))
        else:
            self.calls.append(('target_lock', session, duration))
        return True

    def target_unlock(self, session=None):
        self.calls.append(('target_unlock', session))
        return True

    def target_owner(self):
        return 'alice@laptop'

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
                                        'owner': 'alice@laptop'}}


def test_target_lock_and_unlock_handlers(mtda_www, www_client, call_handler):
    code, resp = call_handler(mtda_www.TargetLockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 200
    assert resp == {'locked': True}
    assert ('target_lock', 'web@127.0.0.1#abc', 30) in www_client.calls

    # Lock with duration=0 (defaults to 30) and reason
    www_client.calls.clear()
    code, resp = call_handler(mtda_www.TargetLockHandler, {
        'session': 'web@127.0.0.1#abc',
        'duration': '0',
        'reason': 'kernel test',
    })
    assert code == 200
    assert resp == {'locked': True}
    assert ('target_lock', 'web@127.0.0.1#abc', 30, 'kernel test') in \
        www_client.calls

    code, resp = call_handler(mtda_www.TargetUnlockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 200
    assert resp == {'unlocked': True}
    assert ('target_unlock', 'web@127.0.0.1#abc') in www_client.calls

    # Idempotent unlock when already unlocked
    www_client.target_unlock = lambda session=None: False
    www_client.target_owner = lambda: None
    code, resp = call_handler(mtda_www.TargetUnlockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 200
    assert resp == {'unlocked': True}

    # Unlock refused when locked by another owner
    www_client.target_unlock = lambda session=None: False
    www_client.target_owner = lambda: 'bob@workstation'
    code, resp = call_handler(mtda_www.TargetUnlockHandler, {
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 409
    assert resp == {'error': 'Target is locked by bob@workstation'}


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
    www_client.target_owner = lambda: None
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
    www_client.target_owner = lambda: 'web@127.0.0.1'
    code, resp = call_handler(mtda_www.KeyboardInputHandler, {
        'input': 'a',
        'session': 'web@127.0.0.1#abc',
    })
    assert code == 204
    assert resp is None
    assert ('keyboard_press', 'a', False, False, False, False,
            'web@127.0.0.1#abc') in www_client.calls
