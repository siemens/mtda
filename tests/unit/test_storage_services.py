# ---------------------------------------------------------------------------
# Unit tests for the agent storage services
# ---------------------------------------------------------------------------
#
# This software is a part of MTDA.
# Copyright (C) 2026 Siemens AG
#
# ---------------------------------------------------------------------------
# SPDX-License-Identifier: MIT
# ---------------------------------------------------------------------------

import configparser
import threading

import pytest
from conftest import (FakeContext, Function, _fake_gadget,
                      attach_console, attach_gadget, attach_network,
                      fake_backend, make_storage_server,
                      run_with_timeout)

import mtda.constants as CONSTS
from mtda.session_id import Session

OWNER = Session('alice')
OTHER = Session('bob')


def refused(s, name=None):
    """Whether the operations on the name storage of s are refused (the
    storage cannot be used while the target is on)."""
    try:
        s._storage_service(name)._check_power()
    except RuntimeError:
        return True
    return False


def writable(service, monkeypatch):
    """Let the storage of service be opened and written."""
    monkeypatch.setattr(service.driver, 'open', lambda: True, raising=False)
    monkeypatch.setattr(service.driver, 'write', len, raising=False)


@pytest.fixture
def storage_server(make_server):
    """A started server with fake power and shared storage drivers."""
    s = make_storage_server(make_server)
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def test_storage_refused_while_target_on(storage_server):
    s = storage_server
    assert refused(s) is False
    assert run_with_timeout(s.target_on) is True
    assert refused(s) is True
    with pytest.raises(RuntimeError, match='shared storage cannot be used '
                                           'while the target is on'):
        s.storage_to_host(session=OWNER)
    assert run_with_timeout(s.target_off) is True
    assert refused(s) is False


def test_storage_refused_when_power_off_fails(storage_server, monkeypatch):
    s = storage_server
    s.target_on()

    def off():
        s.machine.backend.state = CONSTS.POWER.UNSURE
        return False

    monkeypatch.setattr(s.machine.backend, 'off', off)
    assert s.target_off() is False
    assert refused(s) is True


def test_start_without_power_driver_refuses_and_keeps_storage(make_server):
    s = make_storage_server(make_server, power=False)
    assert s.start() is True
    try:
        # the power of the target is not known
        assert refused(s) is True
        assert s.storage_service.driver.calls == []
        assert s.storage_status()[0] == CONSTS.STORAGE.UNKNOWN
    finally:
        s.stop()


def test_storage_swap_refused_while_powering_on(storage_server,
                                                monkeypatch):
    """The storage cannot be used while the target is powered on: a swap
    is refused at once."""
    s = storage_server
    powering, release = threading.Event(), threading.Event()

    def on():
        powering.set()
        release.wait(5)
        s.machine.backend.state = CONSTS.POWER.ON
        return True

    monkeypatch.setattr(s.machine.backend, 'on', on)
    thread = threading.Thread(target=s.target_on, daemon=True)
    thread.start()
    try:
        assert powering.wait(5)
        # the driver still reports the target as off
        assert s.machine.backend.status() == CONSTS.POWER.OFF
        with pytest.raises(RuntimeError, match='while the target is '):
            s.storage_to_host(session=OWNER)
    finally:
        release.set()
        thread.join(5)
    assert s.storage_service.driver.calls == ['to_target']


def test_start_reads_storage_position(make_server):
    s = make_storage_server(make_server)
    s.storage_service.driver.mode = CONSTS.STORAGE.ON_HOST
    assert s.start() is True
    try:
        assert s.storage_service.driver.calls == []
        assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
    finally:
        s.stop()


def test_storage_closed_on_stop(make_server, monkeypatch):
    s = make_storage_server(make_server)
    writable(s.storage_service, monkeypatch)
    assert s.start() is True
    try:
        s.storage_open(4, session=OWNER)
        assert s.storage_service._write is not None
    finally:
        s.stop()
    assert s.storage_service._write is None


def test_storage_attached_on_power_on(storage_server):
    s = storage_server
    assert s.storage_to_host() is True
    assert s.target_on() is True
    assert s.storage_service.driver.calls == ['to_host', 'to_target']
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    assert s.target_on() is True
    assert s.storage_service.driver.calls == ['to_host', 'to_target']


def test_opened_storage_closed_on_power_on(storage_server, monkeypatch):
    s = storage_server
    writable(s.storage_service, monkeypatch)
    assert s.storage_to_host() is True
    s.storage_open(4, session=OWNER)
    assert run_with_timeout(lambda: s.target_on(session=OTHER)) is True
    assert s.storage_service._write is None
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET


def configure_storage(s, hotplug=None, follow=None):
    config = '[storage.default]\n'
    if hotplug is not None:
        config += f'hotplug = {hotplug}\n'
    if follow is not None:
        config += f'follow = {follow}\n'
    parser = configparser.ConfigParser()
    parser.read_string(config)
    s.storage_service.load_config(parser)


@pytest.mark.parametrize(
    'hotplug,capable,setting,expected_calls,expected_refused,expected_err', [
        (True, False, None, ['to_host', 'to_target'], False, None),
        (False, True, 'yes', ['to_host', 'to_target'], False, None),
        (False, True, None, ['to_host', 'to_target'], True, None),
        (False, False, 'yes', ['to_host', 'to_target'], True,
         'hotplug is not supported'),
        (True, False, 'no', ['to_host', 'to_target'], True, None),
    ],
    ids=['hotplug-driver', 'enabled-when-capable', 'capable-default-off',
         'rejected-not-capable', 'disabled-by-setting'],
)
def test_hotplug_storage_behavior(make_server, capsys, hotplug, capable,
                                  setting, expected_calls, expected_refused,
                                  expected_err):
    s = make_storage_server(make_server)
    s.storage_service.driver.hotplug = hotplug
    s.storage_service.driver.capable = capable
    if setting is not None:
        configure_storage(s, setting)
    err = capsys.readouterr().err
    if expected_err is not None:
        assert expected_err in err
    assert s.start() is True
    try:
        assert s.storage_to_host() is True
        assert s.target_on() is True
        assert s.storage_service.driver.calls == expected_calls
        assert refused(s) is expected_refused
    finally:
        s.stop()


@pytest.mark.parametrize('follow,hotplug,on,calls', [
    (None, 'no', CONSTS.STORAGE.ON_TARGET,
     ['to_host', 'to_target', 'force_to_host']),
    ('no', 'no', CONSTS.STORAGE.ON_HOST, ['to_host']),
    ('yes', 'yes', CONSTS.STORAGE.ON_TARGET,
     ['to_host', 'to_target', 'force_to_host']),
    ('no', 'yes', CONSTS.STORAGE.ON_HOST, ['to_host']),
], ids=['default', 'no-follow', 'follow-hotplug', 'no-follow-hotplug'])
def test_storage_follows_target(make_server, follow, hotplug, on, calls):
    """A storage following the target is attached to it at power on and
    switched back to the host at power off (forced: the target may not
    have released it), others are left where they
    are; only storages that cannot be hotplugged are locked while the
    target is on."""
    s = make_storage_server(make_server)
    s.storage_service.driver.capable = True
    configure_storage(s, hotplug=hotplug, follow=follow)
    assert run_with_timeout(s.start) is True
    try:
        assert s.storage_to_host() is True
        assert s.target_on() is True
        assert s.storage_status()[0] == on
        assert refused(s) is (hotplug == 'no')
        assert s.target_off() is True
        assert s.storage_status()[0] == CONSTS.STORAGE.ON_HOST
        assert s.storage_service.driver.calls == calls
    finally:
        s.stop()


def test_storage_not_following_left_on_target(make_server):
    s = make_storage_server(make_server)
    configure_storage(s, follow='no')
    assert run_with_timeout(s.start) is True
    try:
        assert s.storage_to_target() is True
        assert s.target_on() is True
        assert s.target_off() is True
        assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
        assert s.storage_service.driver.calls == ['to_target']
    finally:
        s.stop()


def test_storage_left_as_found_on_agent_start(make_server):
    """The power off of the start of the agent does not move a storage
    following the target."""
    s = make_storage_server(make_server)
    s.storage_service.driver.mode = CONSTS.STORAGE.ON_TARGET
    assert run_with_timeout(s.start) is True
    try:
        assert s.storage_service.driver.calls == []
        assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    finally:
        s.stop()


def test_storage_back_to_host_failure_fails_power_off(storage_server,
                                                      monkeypatch, capsys):
    s = storage_server
    assert s.target_on() is True
    monkeypatch.setattr(s.storage_service.driver, 'force_to_host',
                        lambda: False)
    assert s.target_off() is False
    assert s.target_status() == CONSTS.POWER.OFF
    assert s.storage_status()[0] == CONSTS.STORAGE.ON_TARGET
    assert 'shared storage could not be switched back to the host' in \
        capsys.readouterr().err


def test_storage_attached_before_gadget_install(storage_server):
    s = storage_server
    log = s.storage_service.driver.calls
    attach_network(s, Function(s.driver_ctx, log))
    _fake_gadget(attach_gadget(s), log)
    assert s.target_on() is True
    assert log == ['to_target', 'install', 'installed']


def test_power_start_without_storage_driver(make_server, capsys):
    s = make_server()
    fake_backend(s)
    assert s.start() is True
    assert 'cannot switch storage' not in capsys.readouterr().err
    s.stop()


def test_no_storage_configured(running_server):
    s = running_server
    assert s.storage_list() == []
    assert s.storage_status() == (CONSTS.STORAGE.UNKNOWN, False, 0)
    with pytest.raises(RuntimeError, match='no storage configured'):
        s.storage_to_host()


@pytest.fixture
def two_storages(make_server):
    """A started server with fake power and two shared storages: the
    default one ("default") and "data"."""
    s = make_storage_server(make_server, names=('default', 'data'))
    assert run_with_timeout(s.start) is True
    yield s
    s.stop()


def test_storage_list(two_storages):
    assert two_storages.storage_list() == [('default', 'fake', True),
                                           ('data', 'fake', False)]


def test_storage_list_details(two_storages):
    two_storages.storage_services['data'].driver.cow = True
    two_storages.storage_services['data']._hotplug = True
    two_storages.storage_services['data']._follow = False
    assert two_storages.storage_list(details=True) == [
        ('default', 'fake', True, False, False, True),
        ('data', 'fake', False, True, True, False)]


def test_storage_selected_by_name(two_storages):
    s = two_storages
    default = s.storage_services['default'].driver
    data = s.storage_services['data'].driver
    assert s.storage_to_host(name='data') is True
    assert data.calls == ['to_host']
    assert default.calls == []
    assert s.storage_status(name='data')[0] == CONSTS.STORAGE.ON_HOST
    assert s.storage_status()[0] != CONSTS.STORAGE.ON_HOST
    assert s.storage_to_host() is True
    assert default.calls == ['to_host']
    assert data.calls == ['to_host']


def test_unknown_storage(two_storages):
    with pytest.raises(RuntimeError, match="unknown storage 'nope'"):
        two_storages.storage_status(name='nope')


def test_no_default_storage_without_storage_section(make_server):
    s = make_storage_server(make_server, names=('data', 'other'))
    assert s.storage_list() == [('data', 'fake', False),
                                ('other', 'fake', False)]
    assert s.storage_service is None
    assert s.storage_service is None
    assert s.storage_status() == (CONSTS.STORAGE.UNKNOWN, False, 0)
    with pytest.raises(RuntimeError, match='no default storage, select one '
                                           'of: data, other'):
        s.storage_to_host()


def test_power_on_attaches_all_storages(two_storages):
    s = two_storages
    s.storage_to_host()
    s.storage_to_host(name='data')
    assert s.target_on() is True
    assert s.storage_services['default'].driver.calls == ['to_host', 'to_target']
    assert s.storage_services['data'].driver.calls == ['to_host', 'to_target']
    assert refused(s) is True
    assert refused(s, name='data') is True


def test_storage_failure_blocks_power_on(two_storages, monkeypatch, capsys):
    s = two_storages
    log = []
    monkeypatch.setattr(s.machine.backend, 'on', lambda: log.append('power.on'))
    monkeypatch.setattr(s.storage_services['data'].driver, 'to_target',
                        lambda: False)
    s.storage_to_host(name='data')
    assert s.target_on() is False
    assert log == []
    assert "cannot power on: shared storage 'data' could not be attached" \
        in capsys.readouterr().err
    assert s.storage_status(name='data')[0] == CONSTS.STORAGE.ON_HOST


def test_storage_services_follow_consoles(two_storages):
    s = two_storages
    attach_console(s, 'default')
    attach_console(s, 'debug')
    listeners = s.machine.power.listeners
    consoles = [listeners.index(service)
                for service in s.console_services.values()]
    storages = [listeners.index(service)
                for service in s.storage_services.values()]
    assert consoles == sorted(consoles)
    assert storages == sorted(storages)
    assert consoles[-1] < storages[0]
    assert storages[-1] < listeners.index(s.input_service)


def test_writer_events_name_their_storage(two_storages):
    s = two_storages
    s.storage_to_host()
    s.storage_to_host(name='data')
    events = []
    s.notify = lambda what, info: events.append(info)
    s.storage_services['data'].write_finished(True)
    s.storage_service.write_finished(False, 'bad')
    assert events == [f'data {CONSTS.STORAGE.INITIALIZED}',
                      f'default {CONSTS.STORAGE.CORRUPTED} bad']


def test_storage_resources_named_after_storage(monkeypatch):
    from types import SimpleNamespace
    from mtda.services.storage import StorageService
    from mtda.storage.mounts import base_dir, storage_mounts
    monkeypatch.setattr('os.geteuid', lambda: 0)
    assert base_dir('default') == '/media/mtda/storage'
    assert base_dir('data') == '/media/mtda/storage-data'
    assert storage_mounts('data').mountpoint(1) == \
        '/media/mtda/storage-data/p1'
    for name, sock in (('default', 'storage.sock'),
                       ('data', 'storage-data.sock')):
        service = SimpleNamespace(name=name)
        assert StorageService.socket_path.fget(service) == \
            f'/run/mtda/nbd/{sock}'


def test_servicer_storage_list(two_storages):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    two_storages.storage_services['data'].driver.cow = True
    two_storages.storage_services['data']._hotplug = True
    two_storages.storage_services['data']._follow = False
    r = MtdaServicer(two_storages).StorageList(mtda_pb2.Empty(),
                                               FakeContext())
    assert [(i.name, i.driver, i.default, i.cow, i.hotplug, i.follow)
            for i in r.storages] == [
        ('default', 'fake', True, False, False, True),
        ('data', 'fake', False, True, True, False)]


def test_servicer_routes_storage_by_name(two_storages):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    s = two_storages
    servicer = MtdaServicer(s)
    request = mtda_pb2.StorageRequest(name='data')
    assert servicer.StorageToHost(request, FakeContext()).value is True
    assert s.storage_services['data'].driver.calls == ['to_host']
    assert s.storage_services['default'].driver.calls == []
    r = servicer.StorageStatus(mtda_pb2.StorageRequest(), FakeContext())
    assert r.status == CONSTS.STORAGE.UNKNOWN
    r = servicer.StorageStatus(request, FakeContext())
    assert r.status == CONSTS.STORAGE.ON_HOST
    with pytest.raises(RuntimeError, match="unknown storage 'nope'"):
        servicer.StorageStatus(mtda_pb2.StorageRequest(name='nope'),
                               FakeContext())


def test_servicer_storage_write_named_by_first_chunk(two_storages,
                                                     monkeypatch):
    from mtda.grpc import mtda_pb2
    from mtda.grpc.servicer import MtdaServicer
    s = two_storages
    written = []
    monkeypatch.setattr(s, 'storage_write',
                        lambda data, session=None, name=None:
                        written.append((data, name)))
    chunks = [mtda_pb2.StorageChunkRequest(data=b'a', name='data'),
              mtda_pb2.StorageChunkRequest(data=b'b'),
              mtda_pb2.StorageChunkRequest(data=b'')]
    r = MtdaServicer(s).StorageWrite(iter(chunks), FakeContext())
    assert r.ok is True
    assert written == [(b'a', 'data'), (b'b', 'data'), (b'', 'data')]
