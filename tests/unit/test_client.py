# ---------------------------------------------------------------------------
# Unit tests for the client-side behavior of mtda.client.Client
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import os
import subprocess
import sys

import pytest

from mtda.client import Client, prefix_key_code

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))


@pytest.fixture
def client(write_config):
    c = Client('192.0.2.1', session='unit', config_files=write_config(''))
    yield c
    c.stop()


class FakeOutput:
    instances = []

    def __init__(self, host, port, screen, agent=None, names=None,
                 active=None, session=None, target=None):
        self.host = host
        self.port = port
        self.screen = screen
        self.agent = agent
        self.names = names
        self.active = active
        self.session = session
        self.events = []
        FakeOutput.instances.append(self)

    def start(self):
        self.events.append('start')

    def stop(self):
        self.events.append('stop')

    def select(self, name):
        self.events.append(f'select {name}')


@pytest.fixture
def fake_outputs(monkeypatch):
    import mtda.console.remote as remote
    FakeOutput.instances = []
    monkeypatch.setattr(remote, 'RemoteConsole', FakeOutput)
    return FakeOutput.instances


def test_defaults_to_localhost(write_config):
    c = Client(session='unit', config_files=write_config(''))
    try:
        assert c.remote() == 'localhost'
        assert c.ctrlport() == 5556
    finally:
        c.stop()


def test_client_does_not_load_server_code():
    code = ('import sys, mtda.client\n'
            'bad = [m for m in ("mtda.server", '
            '"mtda.storage", "mtda.session") if m in sys.modules]\n'
            'assert not bad, bad\n')
    subprocess.run([sys.executable, '-c', code], check=True, cwd=ROOT,
                   timeout=10)


def test_private_names_not_forwarded(client):
    with pytest.raises(AttributeError):
        client._does_not_exist


def test_console_remote(client, fake_outputs):
    client.console_remote('192.0.2.1', 'screen')
    console = fake_outputs[-1]
    assert (console.host, console.port, console.screen) == \
        ('192.0.2.1', 5556, 'screen')
    assert console.agent is client.config
    assert (console.names, console.active) == (None, None)
    assert console.events == ['start']
    client.console_remote(None, None)
    assert console.events == ['start', 'stop']


def test_console_remote_names(client, fake_outputs):
    client.console_remote('192.0.2.1', 'screen', names=['console', 'debug'],
                          active='debug')
    console = fake_outputs[-1]
    assert (console.names, console.active) == (['console', 'debug'], 'debug')


def test_console_remote_replaces_stream(client, fake_outputs):
    client.console_remote('192.0.2.1', 'screen')
    client.console_remote('192.0.2.1', 'screen')
    assert [o.events for o in fake_outputs] == [['start', 'stop'],
                                                ['start']]


def test_console_select_is_local(client, fake_outputs):
    client._impl._stub = None  # any RPC would fail
    client.console_select('debug')  # nothing streamed yet
    client.console_remote('192.0.2.1', 'screen')
    client.console_select('debug')
    assert fake_outputs[-1].events == ['start', 'select debug']


def test_stop_stops_outputs(write_config, fake_outputs):
    c = Client('192.0.2.1', session='unit', config_files=write_config(''))
    c.console_remote('192.0.2.1', 'screen')
    c.stop()
    assert all(o.events[-1] == 'stop' for o in fake_outputs)


def test_console_getkey_requires_init(client, capsys):
    assert client.console_getkey() is None
    assert 'console_init' in capsys.readouterr().out


def test_prefix_key_code():
    assert prefix_key_code('ctrl-a') == '\x01'
    with pytest.raises(ValueError):
        prefix_key_code('ctrl-m')


def test_remote_console_ipv6_brackets():
    from mtda.console.remote import RemoteConsole

    rc = RemoteConsole('::1', 5556, None)
    assert rc.host == '[::1]'

    rc_bracketed = RemoteConsole('[::1]', 5556, None)
    assert rc_bracketed.host == '[::1]'

    rc_ipv6 = RemoteConsole('2001:db8::1', 5556, None)
    assert rc_ipv6.host == '[2001:db8::1]'

    rc_ipv4 = RemoteConsole('192.0.2.1', 5556, None)
    assert rc_ipv4.host == '192.0.2.1'
    assert rc_ipv6.target == '[2001:db8::1]:5556'


def test_remote_console_target():
    from mtda.console.remote import RemoteConsole

    rc = RemoteConsole('localhost', 5556, None, target='unix:/tmp/x.sock')
    assert rc.target == 'unix:/tmp/x.sock'


def _assert_closed(client):
    with pytest.raises(ValueError, match='closed channel'):
        client._impl._channel.unary_unary('/mtda.Mtda/AgentVersion')(
            b'', timeout=1)


def test_client_close(write_config):
    c = Client('192.0.2.1', session='unit', config_files=write_config(''))
    assert hasattr(c._impl, '_channel')
    c.close()
    _assert_closed(c)


def test_client_context_manager(write_config):
    with Client('192.0.2.1', session='unit',
                config_files=write_config('')) as c:
        assert c.remote() == '192.0.2.1'
    _assert_closed(c)


class FakeScreen:
    def __init__(self):
        self.printed = []
        self.events = []

    def print(self, data):
        self.printed.append(data)

    def on_event(self, event):
        self.events.append(event)


def test_remote_console_session():
    from mtda.console.remote import RemoteConsole
    rc = RemoteConsole('h', 1, None, session='test@host#secret')
    assert rc.session == 'test@host#secret'
    assert rc._metadata() == (('mtda-session', 'test@host#secret'),)

    rc_default = RemoteConsole('h', 1, None)
    assert '#' in rc_default.session
    assert rc_default._metadata() == (('mtda-session', rc_default.session),)


def test_remote_console_topics():
    from mtda.console.remote import RemoteConsole
    assert RemoteConsole('h', 1, None)._topics() == []
    assert RemoteConsole('h', 1, None, names=['a', 'b'])._topics() == [
        'CON:a', 'CON:b', 'EVT']
    assert RemoteConsole('h', 1, None, names=[])._topics() == ['EVT']


def test_remote_console_routes_by_name():
    from mtda.console.remote import RemoteConsole
    screen = FakeScreen()
    rc = RemoteConsole('h', 1, screen, active='console')
    rc.dispatch(b'CON:console', b'a')
    rc.dispatch(b'CON:debug', b'b')
    rc.dispatch(b'CON:debug', 'c')
    rc.dispatch(b'EVT', b'POWER power ON')
    rc.dispatch(b'OTHER', b'x')
    assert screen.printed == [b'a']
    assert screen.events == ['POWER power ON']
    rc.select('debug')
    assert screen.printed == [b'a', b'bc']
    rc.dispatch(b'CON:console', b'd')
    rc.dispatch(b'CON:debug', b'e')
    assert screen.printed == [b'a', b'bc', b'e']
    rc.select('console')
    assert screen.printed == [b'a', b'bc', b'e', b'd']
    rc.select('console')
    assert screen.printed == [b'a', b'bc', b'e', b'd']


def test_remote_console_names_filter():
    from mtda.console.remote import RemoteConsole
    screen = FakeScreen()
    rc = RemoteConsole('h', 1, screen, names=['debug'], active='debug')
    rc.dispatch(b'CON:console', b'a')
    rc.dispatch(b'CON:debug', b'b')
    assert screen.printed == [b'b']
    rc.select('console')
    assert screen.printed == [b'b']


def test_remote_console_buffer_bounded(monkeypatch):
    from mtda.console.remote import RemoteConsole
    monkeypatch.setattr(RemoteConsole, 'BUFFER_SIZE', 4)
    screen = FakeScreen()
    rc = RemoteConsole('h', 1, screen, active='console')
    rc.dispatch(b'CON:debug', b'abc')
    rc.dispatch(b'CON:debug', b'def')
    rc.select('debug')
    assert screen.printed == [b'cdef']


def test_remote_console_no_reconnect_when_stopped(monkeypatch):
    # the stream failing because the client stops (e.g. its SSH tunnel
    # closed) is not reported as a lost connection
    import grpc
    import mtda.tls
    from mtda.console.remote import RemoteConsole

    class FakeChannel:
        def close(self):
            pass

    class FailingStub:
        def __init__(self, channel):
            pass

        def Subscribe(self, request, metadata=None):
            rc.exiting = True
            raise grpc.RpcError()

    monkeypatch.setattr(mtda.tls, 'build_channel',
                        lambda target, agent: FakeChannel())
    monkeypatch.setattr('mtda.console.remote.mtda_pb2_grpc.MtdaServiceStub',
                        FailingStub)
    screen = FakeScreen()
    rc = RemoteConsole('h', 1, screen, names=[])
    rc.reader()
    assert screen.events == []


def test_remote_console_pause_keeps_active_output():
    from mtda.console.remote import RemoteConsole
    screen = FakeScreen()
    rc = RemoteConsole('h', 1, screen, active='console')
    rc.pause()
    rc.dispatch(b'CON:console', b'a')
    assert screen.printed == []
    rc.resume()
    assert screen.printed == [b'a']
