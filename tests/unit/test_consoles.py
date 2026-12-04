# ---------------------------------------------------------------------------
# Unit tests for named consoles
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import pytest
from conftest import FakeContext, attach_console, console_drivers

import mtda.constants as CONSTS
from mtda.subsystem import default_instance
from mtda.session_id import Session

OWNER = Session('alice')
OTHER = Session('bob')

TWO_CONSOLES = ('[console]\ndriver = serial\nport = /dev/ttyS0\n'
                '[console.debug]\ndriver = serial\nport = /dev/ttyS1\n'
                'time-until = login:\n')


def test_console_topic():
    assert CONSTS.console_topic('debug') == b'CON:debug'
    assert CONSTS.console_topic(b'x') == b'CON:x'


def test_consoles_created_in_config_order(make_server):
    s = make_server(TWO_CONSOLES)
    assert list(console_drivers(s)) == ['default', 'debug']
    assert list(s.console_services) == ['default', 'debug']
    assert s.services[:2] == (s.console_services['default'],
                              s.console_services['debug'])
    assert default_instance('console', s.console_services) == 'default'
    assert s.console_list() == [('default', 'serial', True),
                                ('debug', 'serial', False)]
    debug = s.console_services['debug']
    assert debug.driver is s.console_services['debug'].driver
    assert debug.topic == b'CON:debug'
    assert debug.section == 'console.debug'
    # settings read from the section of the console
    assert debug._time_until_str == 'login:'
    assert s.console_services['default']._time_until_str is None


def test_power_listener_order(make_server, fake_storages):
    # console services first, then the storage and power services, then
    # the other services (in the order of Server.services): only services
    # are listeners, they forward the hooks to their drivers
    s = make_server('[power.psu]\ndriver = shellcmd\n' + TWO_CONSOLES +
                    '[storage.data]\ndriver = fake\n'
                    '[storage]\ndriver = fake\n')
    assert s.machine.power.listeners == (
        s.console_services['default'], s.console_services['debug'],
        s.storage_services['data'], s.storage_services['default'],
        s.power_services['psu'], s.input_service, s.video_service,
        s.network_service)
    assert s.machine.power.listeners == s.services


def test_named_console_is_not_default(make_server):
    s = make_server('[console.x]\ndriver = serial\nport = /dev/ttyS0\n')
    assert default_instance('console', s.console_services) is None
    assert s.console_list() == [('x', 'serial', False)]
    with pytest.raises(RuntimeError, match='no default console, select one '
                                           'of: x'):
        s.console_lines()
    assert s.console_lines(name='x') == 0


def test_no_default_console(make_server):
    s = make_server('[console.a]\ndriver = serial\nport = /dev/ttyS0\n'
                    '[console.b]\ndriver = serial\nport = /dev/ttyS1\n')
    assert default_instance('console', s.console_services) is None
    assert [default for _, _, default in s.console_list()] == [False, False]
    with pytest.raises(RuntimeError, match='a, b'):
        s.console_lines()
    assert s.console_lines(name='b') == 0


def test_no_console_configured(make_server):
    s = make_server()
    assert s.console_list() == []
    with pytest.raises(RuntimeError, match='no console configured'):
        s.console_send('x')


def test_monitor_section_rejected(make_server):
    with pytest.raises(RuntimeError, match=r'unknown section \[monitor\]'):
        make_server('[monitor]\ndriver = serial\n')


@pytest.mark.parametrize('section', ['console.', 'console.a b',
                                     'console.a:b', 'console.console'])
def test_invalid_console_names_rejected(make_server, section):
    with pytest.raises(RuntimeError, match='invalid console section'):
        make_server(f'[{section}]\ndriver = serial\n')


def test_console_calls_routed_by_name(running_server):
    s = running_server
    default = s.console_services['default'].logger
    debug = attach_console(s, 'debug').logger
    assert s.console_send('a') == 1
    assert s.console_send('b', name='debug') == 1
    assert s.console_send('c', name='default') == 1
    assert default.written == [b'a', b'c']
    assert debug.written == [b'b']
    assert s.console_print('x', name='debug') == 'x'
    assert s.console_run('ls', name='debug') == 'ran ls'
    assert debug.printed == ['x']
    assert default.printed == []
    assert debug.ran == ['ls']
    assert default.ran == []
    assert [name for name, _, _ in s.console_list()] == ['default', 'debug']


def test_concurrent_logger_waits_match_own_pattern(running_server):
    import threading
    from mtda.console.logger import ConsoleLogger
    logger = ConsoleLogger(running_server, None)
    results = {}
    waiting = threading.Barrier(3)

    def wait(what):
        waiting.wait(5)
        results[what] = logger.wait(what, timeout=5)

    threads = [threading.Thread(target=wait, args=(what,))
               for what in ('login:', 'Password:')]
    for t in threads:
        t.start()
    waiting.wait(5)
    # a waiter that is not blocked yet checks its pattern on entry, so
    # each one matches whether it waits before or after the data came
    logger.process_rx(b'host login: ')
    threads[0].join(5)
    assert results == {'login:': True}
    logger.process_rx(b'\nPassword: ')
    threads[1].join(5)
    assert results == {'login:': True, 'Password:': True}
    assert not hasattr(logger, '_what')


def test_unknown_console(running_server):
    with pytest.raises(RuntimeError, match="unknown console 'nope'"):
        running_server.console_send('x', name='nope')


def test_console_service_has_no_lock_checks(running_server):
    s = running_server
    debug = attach_console(s, 'debug').logger
    s.target_lock(session=Session('alice', 'key-alice'))
    # Services no longer check target lock; enforcement is at the gRPC gate
    assert s.console_send('x', session=OTHER, name='debug') == 1
    assert debug.written == [b'x']


def test_every_console_follows_power(running_server):
    s = running_server
    calls = []
    for name in ('default', 'debug'):
        if name not in s.console_services:
            attach_console(s, name)
        logger = s.console_services[name].logger
        logger.pause = lambda n=name: calls.append(f'{n}.pause')
        logger.resume = lambda n=name: calls.append(f'{n}.resume')
    s.target_on()
    s.target_off()
    assert calls == ['default.resume', 'debug.resume',
                     'default.pause', 'debug.pause']


def test_subscribe_filters_topics(running_server):
    s = running_server
    everything = s.subscribe()
    debug = s.subscribe(topics=['CON:debug', b'EVT'])
    other = s.subscribe(topics=['CON:console'])
    s.publish(CONSTS.console_topic('debug'), b'out')
    s.notify('FOO', 'bar')
    assert everything.get(timeout=1) == ('CON:debug', b'out')
    assert everything.get(timeout=1) == ('EVT', b'FOO bar')
    assert debug.get(timeout=1) == ('CON:debug', b'out')
    assert debug.get(timeout=1) == ('EVT', b'FOO bar')
    assert other.empty()
    s.unsubscribe(debug)
    s.publish('CON:debug', b'more')
    assert debug.empty()
    assert everything.get(timeout=1) == ('CON:debug', b'more')


def test_empty_topic_filter_gets_everything(running_server):
    s = running_server
    q = s.subscribe(topics=[])
    s.publish('CON:x', b'data')
    assert q.get(timeout=1) == ('CON:x', b'data')


def test_toggle_timestamps_by_name(running_server):
    s = running_server
    calls = []
    debug = attach_console(s, 'debug').logger
    debug.toggle_timestamps = lambda: calls.append('debug') or True
    assert s.toggle_timestamps(name='debug') is True
    assert calls == ['debug']


def test_logger_publishes_on_console_topic(running_server):
    from mtda.console.logger import ConsoleLogger
    s = running_server
    q = s.subscribe(topics=['CON:debug'])
    logger = ConsoleLogger(s, None, topic=CONSTS.console_topic('debug'))
    logger.print('hello')
    assert q.get(timeout=1) == ('CON:debug', b'hello')


@pytest.fixture
def servicer(running_server):
    from mtda.grpc.servicer import MtdaServicer
    return MtdaServicer(running_server)


def test_servicer_console_list(make_server):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    s = make_server(TWO_CONSOLES)
    r = MtdaServicer(s).ConsoleList(mtda_pb2.Empty(), FakeContext())
    assert [(c.name, c.driver, c.default) for c in r.consoles] == [
        ('default', 'serial', True), ('debug', 'serial', False)]


def test_servicer_routes_by_name(running_server, servicer):
    from mtda.grpc import mtda_pb2
    s = running_server
    default = s.console_services['default'].logger
    debug = attach_console(s, 'debug').logger
    ctx = FakeContext()
    servicer.ConsoleSend(mtda_pb2.ConsoleSendRequest(data=b'a', raw=True),
                         ctx)
    servicer.ConsoleSend(mtda_pb2.ConsoleSendRequest(data=b'b', raw=True,
                                                     name='debug'), ctx)
    assert default.written == [b'a']
    assert debug.written == [b'b']
    r = servicer.ConsoleLines(mtda_pb2.ConsoleRequest(name='debug'), ctx)
    assert r.lines == 42
    with pytest.raises(RuntimeError, match="unknown console 'nope'"):
        servicer.ConsoleDump(mtda_pb2.ConsoleRequest(name='nope'), ctx)


@pytest.mark.parametrize('topics,expected', [([], None),
                                             (['CON:debug', 'EVT'],
                                              ['CON:debug', 'EVT'])])
def test_servicer_subscribe_topics(running_server, servicer, topics,
                                   expected):
    import queue
    from mtda.grpc import mtda_pb2
    s = running_server
    seen = []
    q = queue.SimpleQueue()
    q.put((b'CON:debug', b'out'))
    s.subscribe = lambda session, topics=None: seen.append(topics) or q
    stream = servicer.Subscribe(mtda_pb2.SubscribeRequest(topics=topics),
                                FakeContext())
    msg = next(stream)
    stream.close()
    assert seen == [expected]
    assert (msg.topic, msg.data) == ('CON:debug', b'out')


def test_servicer_subscribe_bytes_like_data(running_server, servicer):
    # the console loggers publish bytearrays (e.g. with timestamps or the
    # telnet driver) which the protobuf runtime rejects for bytes fields
    from mtda.grpc import mtda_pb2
    s = running_server
    subscribe = s.subscribe

    def subscribe_and_publish(session, topics=None):
        q = subscribe(session, topics)
        s.publish(CONSTS.console_topic('debug'), bytearray(b'array'))
        s.publish(CONSTS.console_topic('debug'), memoryview(b'view'))
        s.publish(CONSTS.console_topic('debug'), 'text')
        return q

    s.subscribe = subscribe_and_publish
    stream = servicer.Subscribe(mtda_pb2.SubscribeRequest(), FakeContext())
    data = [next(stream).data for _ in range(3)]
    stream.close()
    assert data == [b'array', b'view', b'text']
    assert all(type(d) is bytes for d in data)


def test_logger_timestamps_reach_subscriber(running_server, servicer):
    from mtda.console.logger import ConsoleLogger
    from mtda.grpc import mtda_pb2
    s = running_server
    logger = ConsoleLogger(s, None, topic=CONSTS.console_topic('debug'))
    logger.timestamps = True
    subscribe = s.subscribe

    def subscribe_and_log(session, topics=None):
        q = subscribe(session, topics)
        logger.process_rx(b'line\r\n')
        return q

    s.subscribe = subscribe_and_log
    stream = servicer.Subscribe(
        mtda_pb2.SubscribeRequest(topics=['CON:debug']), FakeContext())
    msg = next(stream)
    stream.close()
    assert msg.topic == 'CON:debug'
    assert msg.data.startswith(b'line\n\r[')


def test_servicer_video_snapshot_bytearray(running_server, servicer):
    from mtda.constants import VIDEO
    from mtda.grpc import mtda_pb2
    s = running_server
    image = bytearray(b'x' * (VIDEO.SNAPSHOT_CHUNK_SIZE + 1))
    s.video_snapshot = lambda session=None: (image, 'image/png')
    chunks = list(servicer.VideoSnapshot(mtda_pb2.Empty(), FakeContext()))
    assert b''.join(c.data for c in chunks) == bytes(image)
    assert chunks[0].content_type == 'image/png'
